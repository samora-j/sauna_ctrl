import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

import ST7789
from PIL import Image, ImageDraw, ImageFont

from ws_client import ws_client_task
from mqtt_bridge import MQTTBridge
from lms_client import LMSClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)

_FONT_PATH = Path(__file__).parent / "Inconsolata-Bold.ttf"

_BUTTON_PINS = {
    "key_u": "GPIO_KEY_UP_PIN",
    "key_d": "GPIO_KEY_DOWN_PIN",
    "key_l": "GPIO_KEY_LEFT_PIN",
    "key_r": "GPIO_KEY_RIGHT_PIN",
    "key_p": "GPIO_KEY_PRESS_PIN",
    "key1":  "GPIO_KEY1_PIN",
    "key2":  "GPIO_KEY2_PIN",
    "key3":  "GPIO_KEY3_PIN",
}

# LMS-controlled Squeezebox player for media transport.
_LMS_HOST = "lyrion.samora.lan"
_LMS_PORT = 9000
_SAUNA_PLAYER = "Sauna"

# Buttons still bridged to HA over MQTT (power toggle + a spare).
_MQTT_BUTTONS = {"key3", "key_p"}


def _media_actions(lms: LMSClient) -> dict:
    """Map GPIO buttons to LMS transport actions (driven directly on the Pi)."""
    return {
        "key1":  lms.play_pause,
        "key2":  lms.power_toggle,
        "key_d": lms.volume_up,
        "key_u": lms.volume_down,
        "key_l": lms.next_track,
        "key_r": lms.prev_track,
    }


@dataclass
class AppState:
    power_on: bool = False
    ws_connected: bool = False


class Display:
    """240x240 ST7789 panel.

    A flush is expensive: ShowImage rotates the whole frame, converts it to
    RGB565 via numpy and then materialises a 115 200-element Python list before
    writing it out over SPI in 4 KB chunks. On a single-core Pi Zero that takes
    long enough to matter, and because it is synchronous it blocks the asyncio
    event loop -- while it runs, nothing is read from the sbRIO WebSocket.

    update_temp/update_aroma used to be called for every inbound sensor frame,
    so the panel was fully redrawn twice per frame regardless of whether the
    displayed value had changed. That was the bulk of the bridge's CPU use and
    the reason the socket receive buffer kept overflowing. Each setter now
    renders its label first and returns without touching PIL or SPI when the
    text is unchanged, which is the common case: the values are shown to one
    decimal and move slowly.
    """

    def __init__(self, hw: ST7789.ST7789):
        self._hw = hw
        self._font = ImageFont.truetype(_FONT_PATH, 30)
        self._img = Image.new("RGB", (hw.width, hw.height), "BLACK")
        self._draw = ImageDraw.Draw(self._img)
        self._draw.text((5, 10),  "  Power:", fill="WHITE", font=self._font)
        self._draw.text((5, 80),  "   Temp:", fill="WHITE", font=self._font)
        self._draw.text((5, 150), "  Aroma:", fill="WHITE", font=self._font)
        self._shown: dict = {"power": None, "temp": None, "aroma": None}
        self._flush()

    def _set(self, field: str, label: str, box, origin):
        if self._shown[field] == label:
            return
        self._shown[field] = label
        self._draw.rectangle(box, fill="BLACK")
        self._draw.text(origin, label.rjust(5), fill="WHITE", font=self._font)
        self._flush()

    def update_power(self, on: bool):
        self._set("power", "ON" if on else "OFF", (130, 0, 240, 40), (130, 10))

    def update_temp(self, val: float):
        self._set("temp", f"{val:.1f}", (130, 80, 240, 120), (130, 80))

    def update_aroma(self, val: float):
        self._set("aroma", f"{val:.1f}", (130, 150, 240, 190), (130, 150))

    def _flush(self):
        self._hw.ShowImage(self._img.rotate(180))


async def _button_poll_task(hw: ST7789.ST7789, bridge: MQTTBridge, lms: LMSClient):
    media = _media_actions(lms)
    prev = {key: 0 for key in _BUTTON_PINS}
    while True:
        for key, pin_attr in _BUTTON_PINS.items():
            val = hw.digital_read(getattr(hw, pin_attr))
            if val != prev[key]:
                prev[key] = val
                if val == 1:
                    if key in media:
                        await media[key]()
                    elif key in _MQTT_BUTTONS:
                        await bridge.publish_button(key)
        await asyncio.sleep(0.05)


async def main():
    hw = ST7789.ST7789()
    hw.Init()
    hw.clear()
    hw.bl_DutyCycle(50)

    state = AppState()
    display = Display(hw)
    ws_to_sbrio: asyncio.Queue = asyncio.Queue()
    bridge = MQTTBridge(state, display, ws_to_sbrio)
    lms = LMSClient(_LMS_HOST, _LMS_PORT, _SAUNA_PLAYER)

    try:
        await asyncio.gather(
            ws_client_task(
                ws_to_sbrio, state,
                on_sensors=bridge.on_sensors,
                on_connect=bridge.on_ws_connect,
                on_disconnect=bridge.on_ws_disconnect,
            ),
            bridge.run(),
            _button_poll_task(hw, bridge, lms),
        )
    finally:
        hw.module_exit()


if __name__ == "__main__":
    asyncio.run(main())
