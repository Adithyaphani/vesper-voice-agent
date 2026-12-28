"""GNOME screenshot adapter (`gnome-screenshot` CLI with GNOME Shell D-Bus fallback).

Layer:
    Backends / GNOME. Implements `Screenshot` using `gnome-screenshot` when
    installed, falling back to `org.gnome.Shell.Screenshot` over D-Bus.

Boundaries:
    - Assumes `dest` has already been validated by `resolve_allowed()` in
      `handlers/system/shot.py`.

Feature flags:
    - Active on GNOME when `features.system_handlers` is enabled.

Concurrency:
    - Async subprocess (`gnome-screenshot`) and `dbus_fast` session-bus calls
      on the daemon's `asyncio` event loop.

Invariants:
    - Suppresses flash and cursor capture on D-Bus (`flash=False`,
      `include_cursor=False`) so screenshots remain unobtrusive.

Failure modes:
    - Raises `RuntimeError` when neither `gnome-screenshot` nor
      `org.gnome.Shell.Screenshot` succeeds.

Side effects:
    - Creates parent directories and writes a PNG screenshot to `dest`.

References:
    - Phase 2 Guide v2.0.6 (§5.3).
"""

import shutil
from pathlib import Path

from ...handlers.proc import Runner, run_cmd

_SHELL_SCREENSHOT_DEST = "org.gnome.Shell.Screenshot"
_SHELL_SCREENSHOT_PATH = "/org/gnome/Shell/Screenshot"
_SHELL_SCREENSHOT_IFACE = "org.gnome.Shell.Screenshot"


class GnomeScreenshot:
    """`Screenshot` implementation invoking `gnome-screenshot` or `org.gnome.Shell.Screenshot`."""

    def __init__(self, runner: Runner = run_cmd):
        """Initialise the screenshot adapter with an optional subprocess `runner`."""
        self.runner = runner

    async def _dbus_take(self, mode: str, dest: Path) -> bool:
        """Capture a screenshot via `org.gnome.Shell.Screenshot` over session D-Bus."""
        from dbus_fast import Message, MessageType
        from dbus_fast.aio import MessageBus

        bus = await MessageBus().connect()
        try:
            if mode == "active":
                msg = Message(
                    destination=_SHELL_SCREENSHOT_DEST,
                    path=_SHELL_SCREENSHOT_PATH,
                    interface=_SHELL_SCREENSHOT_IFACE,
                    member="ScreenshotWindow",
                    signature="bbbs",
                    body=[True, False, False, str(dest)],
                )
            else:
                msg = Message(
                    destination=_SHELL_SCREENSHOT_DEST,
                    path=_SHELL_SCREENSHOT_PATH,
                    interface=_SHELL_SCREENSHOT_IFACE,
                    member="Screenshot",
                    signature="bbs",
                    body=[False, False, str(dest)],
                )
            res = await bus.call(msg)
            if res.message_type == MessageType.ERROR:
                return False
            return bool(res.body[0]) if res.body else True
        finally:
            bus.disconnect()

    async def take(self, mode: str, dest: Path) -> Path:
        """Capture an `"active"` (`-w`) or `"full"` screenshot to `dest` and return `dest`.

        Raises:
            RuntimeError: If screenshot capture fails across CLI and D-Bus paths.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.runner is not run_cmd or shutil.which("gnome-screenshot"):
            argv = (
                ["gnome-screenshot", "-w", "-f", str(dest)]
                if mode == "active"
                else ["gnome-screenshot", "-f", str(dest)]
            )
            rc, _out, err = await self.runner(*argv)
            if rc == 0:
                return dest
            if self.runner is not run_cmd:
                raise RuntimeError(err.strip() or f"gnome-screenshot failed (rc={rc})")
        if await self._dbus_take(mode, dest):
            return dest
        raise RuntimeError("Could not take GNOME screenshot.")
