"""Screen brightness adapter via `brightnessctl`, GNOME Power D-Bus, and sysfs/logind fallback.

Layer:
    Backends / GNOME. Implements `BrightnessControl` for laptops and systems
    with a kernel backlight under `/sys/class/backlight`.

Boundaries:
    - Clamps brightness to `[1, 100]` percent so the internal display is never
      blacked out completely.

Feature flags:
    - Populated in `build_gnome_backends()` only when `has_system_backlight()`
      is `True` (or `has_backlight=True`).

Concurrency:
    - Async CLI (`brightnessctl`) and `dbus_fast` session/system-bus calls on
      the daemon's `asyncio` event loop.

Invariants:
    - Tries `brightnessctl` first; falls back to GNOME Settings Daemon Power
      (`org.gnome.SettingsDaemon.Power.Screen`, GNOME <= 48), and finally to
      direct `/sys/class/backlight` reads paired with unprivileged
      `org.freedesktop.login1.Session.SetBrightness` writes (GNOME 49+).

Failure modes:
    - Raises `RuntimeError` if none of the three backlight paths succeeds.

Side effects:
    - Reads `/sys/class/backlight` and adjusts hardware backlight via
      `brightnessctl`, GNOME Power D-Bus, or `systemd-logind` D-Bus.

References:
    - Phase 2 Guide v2.0.6 (§5.3).
"""

import re
import shutil
from pathlib import Path

from ...handlers.proc import Runner, run_cmd

_PCT_RE = re.compile(r"\((\d+)%\)")
_GSD_POWER_DEST = "org.gnome.SettingsDaemon.Power"
_GSD_POWER_PATH = "/org/gnome/SettingsDaemon/Power"
_GSD_SCREEN_IFACE = "org.gnome.SettingsDaemon.Power.Screen"
_PROPS_IFACE = "org.freedesktop.DBus.Properties"
_LOGIND_DEST = "org.freedesktop.login1"
_LOGIND_SESSION_PATH = "/org/freedesktop/login1/session/auto"
_LOGIND_SESSION_IFACE = "org.freedesktop.login1.Session"


def has_system_backlight() -> bool:
    """Return `True` if `/sys/class/backlight` exists and contains at least one device."""
    bl = Path("/sys/class/backlight")
    return bl.is_dir() and any(bl.iterdir())


def _sysfs_backlight_device() -> tuple[str, int, int] | None:
    """Return `(device_name, brightness, max_brightness)` from `/sys/class/backlight`, or `None`."""
    bl = Path("/sys/class/backlight")
    if not bl.is_dir():
        return None
    for dev in sorted(bl.iterdir()):
        cur_p = dev / "brightness"
        max_p = dev / "max_brightness"
        if cur_p.is_file() and max_p.is_file():
            try:
                cur = int(cur_p.read_text(encoding="utf-8").strip())
                bmax = max(1, int(max_p.read_text(encoding="utf-8").strip()))
                return dev.name, cur, bmax
            except (OSError, ValueError):
                continue
    return None


class GnomeBrightness:
    """`BrightnessControl` using `brightnessctl`, GNOME Power D-Bus, and sysfs/logind fallback."""

    def __init__(self, runner: Runner = run_cmd):
        """Initialise the brightness adapter with an optional subprocess `runner`."""
        self.runner = runner

    async def _dbus_get_percent(self) -> int | None:
        """Read `Brightness` (`0`–`100`) from `org.gnome.SettingsDaemon.Power.Screen` (GNOME <= 48)."""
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
        """Write `Brightness` (`1`–`100`) to `org.gnome.SettingsDaemon.Power.Screen` (GNOME <= 48)."""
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

    async def _logind_set_percent(self, percent: int) -> bool:
        """Set raw hardware backlight via `org.freedesktop.login1.Session.SetBrightness` (GNOME 49+)."""
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus

        dev = _sysfs_backlight_device()
        if dev is None:
            return False
        name, _cur, bmax = dev
        target = max(1, round(bmax * max(1, min(100, int(percent))) / 100))
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        try:
            res = await bus.call(
                Message(
                    destination=_LOGIND_DEST,
                    path=_LOGIND_SESSION_PATH,
                    interface=_LOGIND_SESSION_IFACE,
                    member="SetBrightness",
                    signature="ssu",
                    body=["backlight", name, target],
                )
            )
            return res.message_type != MessageType.ERROR
        finally:
            bus.disconnect()

    async def get_brightness(self) -> int:
        """Return current backlight brightness percentage (`0`–`100`).

        Raises:
            RuntimeError: If brightness cannot be read via CLI, D-Bus, or sysfs.
        """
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
        dev = _sysfs_backlight_device()
        if dev is not None:
            _name, cur, bmax = dev
            return round(cur * 100 / bmax)
        raise RuntimeError("Could not read screen brightness.")

    async def set_brightness(self, percent: int) -> None:
        """Set backlight brightness percentage, clamped to `[1, 100]`.

        Raises:
            RuntimeError: If brightness cannot be updated via CLI, GNOME D-Bus, or logind.
        """
        clamped = max(1, min(100, int(percent)))
        if self.runner is not run_cmd or shutil.which("brightnessctl"):
            rc, _out, err = await self.runner("brightnessctl", "set", f"{clamped}%")
            if rc == 0:
                return
            if self.runner is not run_cmd:
                raise RuntimeError(err.strip() or f"brightnessctl failed (rc={rc})")
        if await self._dbus_set_percent(clamped):
            return
        if await self._logind_set_percent(clamped):
            return
        raise RuntimeError("Could not set screen brightness.")

    async def adjust_brightness(self, delta: int) -> None:
        """Adjust backlight brightness by `delta` percentage points.

        Raises:
            RuntimeError: If reading or updating the backlight fails.
        """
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
