import logging

import aiosqlite
import pytest
from fastapi.testclient import TestClient
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from tests.fakes import FakeBackend
from tests.test_langchain_backend import FakeModel, collect, say, tool_call
from vesper.agent.langchain_backend import LangChainBackend
from vesper.api import build_app
from vesper.bus import EventBus
from vesper.config import Config
from vesper.daemon.__main__ import recover_pending_threads
from vesper.db import Db
from vesper.eval.scripted import ScriptedModel
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Registry
from vesper.handlers.session import register_session_handlers
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.protocol import PROTOCOL_VERSION, EventType
from vesper.session_ids import SessionIds
from vesper.state import StateMachine
from vesper.supervisor import Supervisor


def test_session_ids_reuse_touch_and_idle_expiry():
    now = 100.0
    sids = SessionIds(clock=lambda: now, idle_s=600.0)
    assert sids.current is None

    first = sids.for_turn()
    assert first.startswith("s-")
    # Turn runs for 300 s and ends -> touch() resets the idle clock to turn end
    now = 400.0
    sids.touch()

    # 500 s after turn end (800 s after start) -> still within 600 s idle window
    now = 900.0
    assert sids.for_turn() == first
    sids.touch()

    # 601 s after turn end -> expires and mints a new id
    now = 1501.0
    second = sids.for_turn()
    assert second != first

    # Explicit new() always rotates
    third = sids.new("user_command")
    assert third not in (first, second)


async def test_session_new_handler_and_ws_command(tmp_path):
    db = Db(tmp_path / "vesper.db")
    try:
        await db.open()
        bus = EventBus()
        state = StateMachine(bus)
        sessions = SessionIds(idle_s=600.0)
        prompts = Prompts(bus, state)
        reg = Registry()
        register_session_handlers(reg, sessions)

        h = reg.get("session.new")
        assert h is not None and h.risk == "safe" and h.agent_visible is False

        disp = Dispatcher(reg, prompts, bus, AuditLog(db), UndoLog(db))
        s1 = sessions.for_turn()
        res = await disp.call("session.new", {}, Turn(id="t-1", session_id=s1))
        assert res.ok is True
        assert sessions.current is not None and sessions.current != s1

        # WebSocket `new_session` command rotates the session too
        s2 = sessions.current
        cfg = Config(state_dir=tmp_path, data_dir=tmp_path)
        sup = Supervisor(cfg, bus, state, FakeBackend(), sessions=sessions)
        app = build_app(
            cfg,
            bus,
            state,
            sup,
            "tok",
            lambda _a: None,
            on_new_session=lambda: sessions.new("user_command"),
        )
        with TestClient(app).websocket_connect("/ws?token=tok") as ws:
            ws.receive_json()  # snapshot
            ws.send_json({"v": PROTOCOL_VERSION, "type": "new_session", "data": {}})
        assert sessions.current != s2
    finally:
        await db.close()


async def test_supervisor_shares_memory_within_session_and_isolates_after_expiry(
    tmp_path,
):
    now = 0.0
    sessions = SessionIds(clock=lambda: now, idle_s=600.0)
    conn = await aiosqlite.connect(tmp_path / "checkpoints.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        llm = ScriptedModel(script=["say:Got it.", "say:Blue.", "say:Not sure."])
        cfg = Config(state_dir=tmp_path, data_dir=tmp_path)
        backend = LangChainBackend(cfg, [], saver, llm=llm, sessions=sessions)
        bus = EventBus()
        sm = StateMachine(bus)
        sup = Supervisor(cfg, bus, sm, backend, sessions=sessions)

        # Turn 1
        assert sup.start_text_turn("my favourite colour is blue")
        await sup._task
        s1 = sup.session_id

        # Turn 2 after 30 s -> same session, remembers Turn 1
        now = 30.0
        assert sup.start_text_turn("what is my favourite colour")
        await sup._task
        assert sup.session_id == s1
        assert "favourite colour is blue" in llm.last_input_text().lower()

        # Turn 3 after 11 minutes -> new session, does not see Turn 1
        now = 695.0
        assert sup.start_text_turn("what is my favourite colour")
        await sup._task
        assert sup.session_id != s1
        assert "favourite colour is blue" not in llm.last_input_text().lower()
    finally:
        await conn.close()


async def test_one_run_at_a_time_rejects_new_turn_on_pending_thread(tmp_path):
    conn = await aiosqlite.connect(tmp_path / "checkpoints.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        llm = FakeModel(script=[tool_call("ask_user", {"question": "When?"})])
        backend = LangChainBackend(Config(state_dir=tmp_path), [], saver, llm=llm)

        await collect(backend.run("t-1", "set a reminder", session_id="s-locked"))
        assert await backend.pending_question("s-locked") == "When?"

        with pytest.raises(RuntimeError, match="while a question is pending"):
            await collect(backend.run("t-2", "another request", session_id="s-locked"))
    finally:
        await conn.close()


async def test_model_call_limit_resets_per_run_on_shared_thread(tmp_path):
    """3 consecutive turns of 5 model calls each on one thread (15 total > run_limit=8)
    must all complete without tripping ModelCallLimitMiddleware(run_limit=8)."""

    @tool
    def ping(n: int) -> str:
        """Return pong."""
        return f"pong-{n}"

    # 4 tool calls + 1 final answer = 5 model calls per turn, x3 turns = 15 calls
    script = []
    for turn_i in range(3):
        for step_i in range(4):
            script.append(tool_call("ping", {"n": turn_i * 10 + step_i}))
        script.append(say(f"done-{turn_i}"))

    conn = await aiosqlite.connect(tmp_path / "checkpoints.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        llm = FakeModel(script=script)
        backend = LangChainBackend(Config(state_dir=tmp_path), [ping], saver, llm=llm)

        for turn_i in range(3):
            events = await collect(
                backend.run(f"t-{turn_i}", f"run {turn_i}", session_id="s-shared")
            )
            answers = [e.data["text"] for e in events if e.type is EventType.ANSWER]
            assert answers == [f"done-{turn_i}"]
        assert llm.calls == 15
    finally:
        await conn.close()


async def test_size_guard_rolls_session_and_logs(tmp_path, caplog):
    sessions = SessionIds(idle_s=600.0)
    conn = await aiosqlite.connect(tmp_path / "checkpoints.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        llm = ScriptedModel(script=["say:" + ("x" * 200), "say:fresh"])
        # Small token cap (40 tokens = 160 chars) to exercise the size guard deterministically
        backend = LangChainBackend(
            Config(state_dir=tmp_path),
            [],
            saver,
            llm=llm,
            sessions=sessions,
            max_session_tokens=40,
        )

        s1 = sessions.for_turn()
        t1 = Turn(id="t-1", session_id=s1, utterance="seed " + ("a" * 100))
        await collect(backend.run("t-1", t1.utterance, session_id=s1, turn=t1))
        assert await backend.estimate_tokens(s1) > 40

        t2 = Turn(id="t-2", session_id=s1, utterance="hello fresh")
        with caplog.at_level(logging.INFO, logger="vesper.agent.langchain_backend"):
            await collect(backend.run("t-2", t2.utterance, session_id=s1, turn=t2))

        assert t2.session_id != s1
        assert sessions.current == t2.session_id
        assert "seed " not in llm.last_input_text()
        assert any("session_rolled" in rec.message for rec in caplog.records)
    finally:
        await conn.close()


async def test_restart_recovery_returns_session_id_and_rotates_for_next_turn(tmp_path):
    db = tmp_path / "checkpoints.sqlite"
    conn1 = await aiosqlite.connect(db)
    try:
        saver1 = AsyncSqliteSaver(conn1)
        await saver1.setup()
        b1 = LangChainBackend(
            Config(state_dir=tmp_path),
            [],
            saver1,
            llm=FakeModel(script=[tool_call("ask_user", {"question": "When?"})]),
        )
        await collect(b1.run("turn-1", "set a reminder", session_id="s-parked"))
        assert await b1.pending_question("s-parked") == "When?"
    finally:
        await conn1.close()

    bus = EventBus()
    sessions = SessionIds(idle_s=600.0)
    conn2 = await aiosqlite.connect(db)
    try:
        saver2 = AsyncSqliteSaver(conn2)
        await saver2.setup()
        llm2 = ScriptedModel(script=["say:Stopped without a time.", "say:Fresh ok."])
        b2 = LangChainBackend(
            Config(state_dir=tmp_path), [], saver2, llm=llm2, sessions=sessions
        )
        recovered = await recover_pending_threads(b2, bus, sessions=sessions)
        assert recovered == ["s-parked"]
        assert await b2.pending_threads() == []
        assert sessions.current is not None and sessions.current != "s-parked"

        next_sid = sessions.for_turn()
        assert next_sid != "s-parked"
        await collect(b2.run("turn-2", "hello", session_id=next_sid))
        assert "set a reminder" not in llm2.last_input_text()
    finally:
        await conn2.close()
