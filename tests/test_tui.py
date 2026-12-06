import json

from textual.widgets import Input, RichLog, Static

from vesper.clients.tui import VesperTui
from vesper.config import Config
from vesper.protocol import PROTOCOL_VERSION


class FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


async def test_tui_renders_state_and_events(tmp_path):
    cfg = Config(state_dir=tmp_path)
    app = VesperTui(cfg=cfg, connect_on_mount=False)
    async with app.run_test() as pilot:
        app._show({"seq": 1, "type": "state_changed", "data": {"state": "LISTENING"}})
        app._show({"seq": 2, "type": "wake_detected", "data": {"source": "wake"}})
        app._show(
            {"seq": 3, "type": "transcript_final", "data": {"text": "what time is it"}}
        )
        app._show(
            {
                "seq": 4,
                "type": "tool_started",
                "data": {"tool": "get_time", "args_summary": "{}"},
            }
        )
        app._show(
            {
                "seq": 5,
                "type": "tool_finished",
                "data": {"tool": "get_time", "ok": True, "result_summary": "10:00"},
            }
        )
        app._show({"seq": 6, "type": "answer", "data": {"text": "It is 10:00."}})
        app._show({"seq": 7, "type": "ask_user", "data": {"question": "Which one?"}})
        app._show(
            {
                "seq": 8,
                "type": "error",
                "data": {"code": "no_speech", "message": "quiet"},
            }
        )
        await pilot.pause()

        assert app.last_seq == 8
        assert app.state_name == "LISTENING"
        assert "LISTENING" in str(app.query_one("#state", Static).render())
        log_lines = [line.text for line in app.query_one("#log", RichLog).lines]
        joined = "\n".join(log_lines)
        assert "you:    what time is it" in joined
        assert "-> get_time" in joined
        assert "<- get_time ok=True 10:00" in joined
        assert "vesper: It is 10:00." in joined
        assert "vesper asks: Which one?" in joined
        assert "! no_speech: quiet" in joined


async def test_tui_submits_text_and_keybindings(tmp_path):
    cfg = Config(state_dir=tmp_path)
    app = VesperTui(cfg=cfg, connect_on_mount=False)
    fake_ws = FakeWs()
    async with app.run_test() as pilot:
        app.ws = fake_ws
        inp = app.query_one("#input", Input)
        inp.value = "hello vesper"
        await app.on_input_submitted(Input.Submitted(inp, "hello vesper"))
        assert inp.value == ""

        await app.action_ptt()
        await app.action_cancel_turn()
        await pilot.pause()

    assert fake_ws.sent == [
        {
            "v": PROTOCOL_VERSION,
            "type": "submit_text",
            "data": {"text": "hello vesper"},
        },
        {"v": PROTOCOL_VERSION, "type": "push_to_talk", "data": {"action": "toggle"}},
        {"v": PROTOCOL_VERSION, "type": "cancel_turn", "data": {}},
    ]


def test_tui_ws_url_rereads_rotated_token(tmp_path):
    tok_file = tmp_path / "token"
    tok_file.write_text("token-v1", encoding="utf-8")
    cfg = Config(state_dir=tmp_path)
    cfg.api.token_file = tok_file
    app = VesperTui(cfg=cfg, connect_on_mount=False)

    assert "token=token-v1" in app._ws_url()
    app.last_seq = 42
    tok_file.write_text("token-v2", encoding="utf-8")
    url = app._ws_url()
    assert "token=token-v2" in url and "&since=42" in url
