import asyncio

import aiosqlite
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel

from tests.fakes import FakeBackend
from vesper.agent.adapters import current_turn_var, tools_for_profile
from vesper.agent.langchain_backend import LangChainBackend
from vesper.api import build_app
from vesper.bus import EventBus
from vesper.config import Config
from vesper.db import Db
from vesper.eval.scripted import ScriptedModel
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import HandlerContext, Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.placeholders import register_placeholders
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.handlers.system.calc import register_calc_handlers
from vesper.handlers.system.time import register_time_handlers
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.protocol import PROTOCOL_VERSION, EventType, State
from vesper.state import StateMachine
from vesper.supervisor import Supervisor


async def test_to_langchain_routes_through_dispatcher_and_summary_fallback(tmp_path):
    db = Db(tmp_path / "vesper.db")
    conn = await aiosqlite.connect(tmp_path / "checkpoints.sqlite")
    try:
        await db.open()
        bus = EventBus()
        state = StateMachine(bus)
        prompts = Prompts(bus, state)
        reg = Registry()

        class EchoArgs(BaseModel):
            msg: str

        async def echo(ctx: HandlerContext, msg: str) -> Result:
            return Result(
                ok=True,
                summary=f"Spoken summary: {msg}",
                data={"raw": "verbose payload that should not be spoken"},
            )

        reg.register(
            Handler(
                id="demo.echo",
                risk="safe",
                read_only=True,
                args_model=EchoArgs,
                run=echo,
            )
        )
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), UndoLog(db))
        tools = tools_for_profile(reg, disp, "core")
        assert len(tools) == 1 and tools[0].name == "demo_echo"

        # Empty final AIMessage falls back to Result.summary (not raw JSON payload)
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        script = ScriptedModel(script=['tool:demo_echo:{"msg":"hi"}', "say:"])
        backend = LangChainBackend(Config(state_dir=tmp_path), tools, saver, llm=script)
        events = [ev async for ev in backend.run("t-1", "echo hi")]
        answers = [ev for ev in events if ev.type is EventType.ANSWER]
        assert len(answers) == 1
        assert answers[0].data["text"] == "Spoken summary: hi"
        assert current_turn_var.get() is None
    finally:
        await db.close()
        await conn.close()


async def test_placeholder_tools_via_dispatcher(tmp_path):
    db = Db(tmp_path / "vesper.db")
    try:
        await db.open()
        bus = EventBus()
        state = StateMachine(bus)
        prompts = Prompts(bus, state)
        reg = Registry()
        effects: list[str] = []
        register_time_handlers(reg)
        register_calc_handlers(reg)
        register_placeholders(reg, effects=effects)
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), UndoLog(db))
        tools = {t.name: t for t in tools_for_profile(reg, disp, "core")}
        assert {
            "get_time",
            "add",
            "search_files",
            "set_reminder",
            "get_date",
            "calc",
        } <= set(tools)

        tok = current_turn_var.set(Turn(id="t-1"))
        try:
            assert await tools["add"].ainvoke({"a": 17, "b": 23}) == "40"
            time_out = await tools["get_time"].ainvoke({})
            assert ":" in time_out
            rem = await tools["set_reminder"].ainvoke(
                {"when": "2026-12-06T09:00+05:30", "text": "stretch"}
            )
            assert "Reminder saved" in rem
            assert effects == ["reminder.create"]
        finally:
            current_turn_var.reset(tok)
    finally:
        await db.close()


def test_api_protocol_v2_and_prompt_commands(tmp_path):
    cfg = Config(state_dir=tmp_path, data_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    prompts = Prompts(bus, sm)
    app = build_app(
        cfg,
        bus,
        sm,
        Supervisor(cfg, bus, sm, FakeBackend()),
        "tok",
        lambda _a: None,
        prompts=prompts,
    )
    client = TestClient(app)

    # Confirm/deny commands over /ws resolve a pending prompt
    with client.websocket_connect("/ws?token=tok") as ws:
        snap = ws.receive_json()
        assert snap["v"] == PROTOCOL_VERSION == 2

        # Open a prompt on the test portal loop? Verify _handle directly via API command
        # and ensure valid v2 confirm/deny/select_candidate commands are accepted without error.
        ws.send_json(
            {"v": PROTOCOL_VERSION, "type": "confirm", "data": {"prompt_id": "stale"}}
        )
        ws.send_json(
            {"v": PROTOCOL_VERSION, "type": "deny", "data": {"prompt_id": "stale"}}
        )
        ws.send_json(
            {
                "v": PROTOCOL_VERSION,
                "type": "select_candidate",
                "data": {"prompt_id": "stale", "n": 1},
            }
        )
        # Ensure connection stays healthy and responds to a regular turn
        ws.send_json(
            {"v": PROTOCOL_VERSION, "type": "submit_text", "data": {"text": "hi"}}
        )
        seen = []
        for _ in range(10):
            ev = ws.receive_json()
            seen.append(ev["type"])
            if ev["type"] == "answer":
                break
        assert "answer" in seen and "error" not in seen


async def test_api_handle_routes_submit_text_to_pending_prompt(tmp_path):
    from vesper.api import _handle
    from vesper.protocol import Command, CommandType

    cfg = Config(state_dir=tmp_path, data_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    prompts = Prompts(bus, sm)
    sup = Supervisor(cfg, bus, sm, FakeBackend())

    sm.set(State.THINKING, "t-1")
    task = asyncio.create_task(
        prompts.open("confirm", "t-1", "Confirm?", expires_s=1.0)
    )
    await asyncio.sleep(0)
    assert sm.get() == State.AWAITING_REPLY.value

    _handle(
        Command(type=CommandType.SUBMIT_TEXT, data={"text": "yes"}),
        sm,
        sup,
        lambda _a: None,
        prompts=prompts,
    )
    assert await task is True
