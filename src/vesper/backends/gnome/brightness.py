"""Screen brightness adapter via `brightnessctl` with GNOME Settings Daemon D-Bus fallback."""

import re
import shutil
from pathlib import Path

from ...handlers.proc import Runner, run_cmd

_PCT_RE = re.compile(r"\((\d+)%\)")
_GSD_POWER_DEST = "org.gnome.SettingsDaemon.Power"
_GSD_POWER_PATH = "/org/gnome/SettingsDaemon/Power"
_GSD_SCREEN_IFACE = "org.gnome.SettingsDaemon.Power.Screen"
_PROPS_IFACE = "org.freedesktop.DBus.Properties"


def has_system_backlight() -> bool:
    bl = Path("/sys/class/backlight")
    return bl.is_dir() and any(bl.iterdir())


class GnomeBrightness:
    def __init__(self, runner: Runner = run_cmd):
        self.runner = runner

    async def _dbus_get_percent(self) -> int | None:
        from dbus_fast import Message, MessageType
        from dbus_fast.aio import MessageBus

        bus = await MessageBus().connect()
        try:
            res = await bus.call(
                Message(
                    destination=_GSD_POWER_DEST,
                    path=_GSD_POWER_PATH,
                    interface=_PROPS_IFACE,
                    member="Get",
                    signature="ss",
                    body=[_GSD_SCREEN_IFACE, "Brightness"],
                )
            )
            if res.message_type == MessageType.ERROR or not res.body:
                return None
            val = getattr(res.body[0], "value", res.body[0])
            pct = int(val)
            return pct if pct >= 0 else None
        finally:
            bus.disconnect()

    async def _dbus_set_percent(self, percent: int) -> bool:
        from dbus_fast import Message, MessageType, Variant
        from dbus_fast.aio import MessageBus

        clamped = max(1, min(100, int(percent)))
        bus = await MessageBus().connect()
        try:
            res = await bus.call(
                Message(
                    destination=_GSD_POWER_DEST,
                    path=_GSD_POWER_PATH,
                    interface=_PROPS_IFACE,
                    member="Set",
                    signature="ssv",
                    body=[_GSD_SCREEN_IFACE, "Brightness", Variant("i", clamped)],
                )
            )
            return res.message_type != MessageType.ERROR
        finally:
            bus.disconnect()

    async def get_brightness(self) -> int:
        if self.runner is not run_cmd or shutil.which("brightnessctl"):
            rc, out, err = await self.runner("brightnessctl", "-m")
            if rc == 0:
                m = _PCT_RE.search(out) or re.search(r"(\d+)%", out)
                if m:
                    return int(m.group(1))
            if self.runner is not run_cmd:
                raise RuntimeError(err.strip() or f"brightnessctl failed (rc={rc})")
        pct = await self._dbus_get_percent()
        if pct is not None:
            return pct
        raise RuntimeError("Could not read screen brightness.")

    async def set_brightness(self, percent: int) -> None:
        clamped = max(1, min(100, int(percent)))
        if self.runner is not run_cmd or shutil.which("brightnessctl"):
            rc, _out, err = await self.runner("brightnessctl", "set", f"{clamped}%")
            if rc == 0:
                return
            if self.runner is not run_cmd:
                raise RuntimeError(err.strip() or f"brightnessctl failed (rc={rc})")
        if await self._dbus_set_percent(clamped):
            return
        raise RuntimeError("Could not set screen brightness.")

    async def adjust_brightness(self, delta: int) -> None:
        sign = "+" if delta >= 0 else "-"
        step = abs(int(delta))
        if self.runner is not run_cmd or shutil.which("brightnessctl"):
            rc, _out, err = await self.runner("brightnessctl", "set", f"{step}%{sign}")
            if rc == 0:
                return
            if self.runner is not run_cmd:
                raise RuntimeError(err.strip() or f"brightnessctl failed (rc={rc})")
        cur = await self.get_brightness()
        await self.set_brightness(cur + delta)
