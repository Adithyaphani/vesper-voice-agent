import asyncio
import json
from pathlib import Path
from typing import Any, ClassVar

import websockets
from textual.app import App, ComposeResult
from textual.widgets import Footer, Header, Input, RichLog, Static

from ..config import Config, load_config
from ..protocol import PROTOCOL_VERSION


class VesperTui(App):
    """Thin Textual TUI client over Vesper's local WebSocket event protocol."""

    TITLE = "Vesper"
    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [
        ("f2", "ptt", "Push-to-Talk"),
        ("escape", "cancel_turn", "Cancel"),
        ("ctrl+c", "quit", "Quit"),
    ]

    def __init__(self, cfg: Config | None = None, *, connect_on_mount: bool = True):
        super().__init__()
        self.cfg = cfg or load_config()
        self.connect_on_mount = connect_on_mount
        self.last_seq: int | None = None
        self.state_name = "IDLE"
        self.ws: Any = None
        self._warned_protocol = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("state: connecting...", id="state")
        yield RichLog(id="log", wrap=True, markup=False)
        yield Input(placeholder="Type a command, or say 'hey vesper'", id="input")
        yield Footer()

    async def on_mount(self) -> None:
        if self.connect_on_mount:
            self.run_worker(self._connect(), exclusive=True)

    def _read_token(self) -> str:
        return Path(self.cfg.api.token_file).read_text(encoding="utf-8").strip()

    def _ws_url(self) -> str:
        token = self._read_token()
        url = f"ws://{self.cfg.api.host}:{self.cfg.api.port}/ws?token={token}"
        if self.last_seq is not None:
            url += f"&since={self.last_seq}"
        return url

    async def _connect(self) -> None:
        while True:  # reconnect forever; the daemon may restart and rotate its token
            try:
                async with websockets.connect(self._ws_url()) as ws:
                    self.ws = ws
                    async for raw in ws:
                        self._show(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self.query_one("#state", Static).update("state: disconnected, retrying")
            self.ws = None
            await asyncio.sleep(1.5)

    def _show(self, ev: dict[str, Any]) -> None:
        self.last_seq = ev.get("seq", self.last_seq)
        t, d = ev["type"], ev["data"]
        log = self.query_one("#log", RichLog)
        ev_v = ev.get("v")
        if not self._warned_protocol and ev_v is not None and ev_v != PROTOCOL_VERSION:
            self._warned_protocol = True
            log.write(
                f"! protocol version mismatch (daemon={ev_v}, client={PROTOCOL_VERSION})"
            )
        if t == "state_changed":
            self.state_name = d["state"]
            self.query_one("#state", Static).update(f"state: {d['state']}")
        elif t == "wake_detected":
            log.write(f"[wake: {d.get('source', 'wake')}]")
        elif t == "transcript_final":
            log.write(f"you:    {d['text']}")
        elif t == "route_decision":
            log.write(
                f"  [route tier={d.get('tier')} intent={d.get('intent')} conf={d.get('confidence')}]"
            )
        elif t == "answer":
            log.write(f"vesper: {d['text']}")
        elif t == "ask_user":
            log.write(f"vesper asks: {d['question']}")
        elif t == "confirm_request":
            log.write(f"confirm ({d.get('risk', '')}): {d['text']} [yes/no]")
        elif t == "candidates":
            log.write(f"select: {d.get('text', '')}")
            for i, item in enumerate(d.get("items", []), 1):
                n = item.get("n", i)
                label = item.get("label", item.get("id", ""))
                detail = item.get("detail", "")
                log.write(f"  {n}. {label}" + (f" ({detail})" if detail else ""))
        elif t == "action_done":
            undo_note = (
                f" [undo #{d['undo_id']}]" if d.get("undo_id") is not None else ""
            )
            log.write(f"done:   {d['summary']}{undo_note}")
        elif t == "prompt_closed":
            log.write(f"prompt closed ({d.get('reason', 'done')})")
        elif t == "reminder_fired":
            late = " (late)" if d.get("late") else ""
            log.write(f"REMINDER{late}: {d['text']}")
        elif t == "tool_started":
            log.write(f"  -> {d['tool']} {d.get('args_summary', '')}")
        elif t == "tool_finished":
            log.write(
                f"  <- {d['tool']} ok={d.get('ok')} {d.get('result_summary', '')}"
            )
        elif t == "error":
            log.write(f"! {d['code']}: {d.get('message', '')}")
        elif t == "health" and d.get("component") == "stt":
            if d.get("status") == "degraded":
                log.write("status: Offline: basic commands only")
            elif d.get("status") == "ok":
                log.write("status: Speech service back online")

    async def _send_command(self, cmd_type: str, data: dict[str, Any]) -> None:
        if self.ws is not None:
            await self.ws.send(
                json.dumps({"v": PROTOCOL_VERSION, "type": cmd_type, "data": data})
            )

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if text:
            # The daemon decides whether this answers a pending question or starts a new turn.
            await self._send_command("submit_text", {"text": text})

    async def action_ptt(self) -> None:
        await self._send_command("push_to_talk", {"action": "toggle"})

    async def action_cancel_turn(self) -> None:
        await self._send_command("cancel_turn", {})


def main() -> None:
    VesperTui().run()


if __name__ == "__main__":
    main()
