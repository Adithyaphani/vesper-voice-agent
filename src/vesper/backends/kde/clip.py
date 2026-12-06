"""Wayland clipboard adapter (`wl-paste`/`wl-copy`) with KDE Klipper D-Bus fallback."""

import shutil

from ...handlers.proc import Runner, run_cmd

_KLIPPER_DEST = "org.kde.klipper"
_KLIPPER_PATH = "/klipper"
_KLIPPER_IFACE = "org.kde.klipper.klipper"


class WaylandClipboard:
    def __init__(self, runner: Runner = run_cmd):
        self.runner = runner

    async def _klipper_read(self) -> str:
        from dbus_fast import Message, MessageType
        from dbus_fast.aio import MessageBus

        bus = await MessageBus().connect()
        try:
            res = await bus.call(
                Message(
                    destination=_KLIPPER_DEST,
                    path=_KLIPPER_PATH,
                    interface=_KLIPPER_IFACE,
                    member="getClipboardContents",
                )
            )
            if res.message_type == MessageType.ERROR:
                raise RuntimeError("Klipper read failed")
            return str(res.body[0]) if res.body else ""
        finally:
            bus.disconnect()

    async def _klipper_copy(self, text: str) -> None:
        from dbus_fast import Message, MessageType
        from dbus_fast.aio import MessageBus

        bus = await MessageBus().connect()
        try:
            res = await bus.call(
                Message(
                    destination=_KLIPPER_DEST,
                    path=_KLIPPER_PATH,
                    interface=_KLIPPER_IFACE,
                    member="setClipboardContents",
                    signature="s",
                    body=[text],
                )
            )
            if res.message_type == MessageType.ERROR:
                raise RuntimeError("Klipper write failed")
        finally:
            bus.disconnect()

    async def read(self) -> str:
        if self.runner is not run_cmd or shutil.which("wl-paste"):
            try:
                rc, out, err = await self.runner(
                    "wl-paste", "--no-newline", timeout=2.0
                )
                if rc == 0:
                    return out
                if self.runner is not run_cmd:
                    raise RuntimeError(err.strip() or f"wl-paste failed (rc={rc})")
            except TimeoutError:
                if self.runner is not run_cmd:
                    raise
        return await self._klipper_read()

    async def copy_text(self, text: str) -> None:
        if self.runner is not run_cmd or shutil.which("wl-copy"):
            rc, _out, err = await self.runner(
                "wl-copy", stdin=text.encode("utf-8"), timeout=2.0
            )
            if rc == 0:
                return
            if self.runner is not run_cmd:
                raise RuntimeError(err.strip() or f"wl-copy failed (rc={rc})")
        await self._klipper_copy(text)
