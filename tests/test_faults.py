"""Phase 1 Step 12: Automated fault-injection suite.

Every fault must leave the daemon in IDLE, emit an appropriate error event (where
applicable), and allow the next turn to succeed cleanly.
"""

import asyncio
import contextlib
import threading
import time

import aiosqlite
import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from tests.fakes import FakeBackend
from tests.test_langchain_backend import FakeModel, boom, get_time, say, tool_call
from tests.test_session import FakeCue, FakeMic, FakeStt
from vesper.agent.langchain_backend import LangChainBackend
from vesper.api import build_app
from vesper.audio.hub import FrameHub
from vesper.audio.wake import drain
from vesper.bus import EventBus
from vesper.config import Config
from vesper.daemon.__main__ import MicSupervisor, recover_pending_threads
from vesper.protocol import Event, EventType, State
from vesper.session import Session
from vesper.state import StateMachine
from vesper.stt.base import SttResult
from vesper.stt.breaker import CircuitBreaker
from vesper.stt.sarvam import SarvamStt
from vesper.supervisor import Supervisor


async def _finish(sup: Supervisor) -> None:
    assert sup._task is not None
    await asyncio.wait_for(sup._task, timeout=5.0)


@pytest.fixture
async def make_stack(tmp_path):
    """Build a real Supervisor + LangChainBackend + AsyncSqliteSaver stack with a scripted LLM."""
    conns: list[aiosqlite.Connection] = []

    async def _make(llm, db_name: str = "faults.sqlite", **timeout_overrides):
        cfg = Config(state_dir=tmp_path)
        for key, val in timeout_overrides.items():
            setattr(cfg.timeouts, key, val)
        conn = await aiosqlite.connect(tmp_path / db_name)
        conns.append(conn)
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        bus = EventBus()
        sm = StateMachine(bus)
        backend = LangChainBackend(cfg, [get_time, boom], saver, llm=llm)
        sup = Supervisor(cfg, bus, sm, backend)
        return cfg, bus, sm, backend, sup, conn

    yield _make
    for conn in conns:
        with contextlib.suppress(Exception):
            await conn.close()


# 1. llama-server dies mid-answer
async def test_fault_llama_server_dies_mid_stream(make_stack):
    class MidStreamCrash(FakeModel):
        crashed: bool = False

        async def _astream(self, messages, stop=None, run_manager=None, **kw):
            if not self.crashed:
                self.crashed = True
                yield ChatGenerationChunk(message=AIMessageChunk(content="Starting "))
                raise httpx.RemoteProtocolError("server killed mid-response")
            yield ChatGenerationChunk(message=AIMessageChunk(content="Recovered."))

    _cfg, bus, sm, _backend, sup, _conn = await make_stack(MidStreamCrash())
    assert sup.start_text_turn("tell me something")
    await _finish(sup)

    assert sm.get() == State.IDLE.value
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "model_unavailable"
        for e in bus._history
    )

    # Next turn works once server is back.
    assert sup.start_text_turn("hello again")
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert any(
        e.type is EventType.ANSWER and e.data["text"] == "Recovered."
        for e in bus._history
    )


# 2. Network lost during STT session (breaker opens after 3 failures)
async def test_fault_network_lost_during_stt_opens_breaker(tmp_path, monkeypatch):
    cfg = Config(state_dir=tmp_path)
    cfg.timeouts.no_speech_s = 0.2
    monkeypatch.setenv("SARVAM_API_KEY", "test-key")
    breaker = CircuitBreaker(failures=3, cool_off_s=60.0)
    stt = SarvamStt(cfg, breaker=breaker)
    opens = 0

    class DroppingWs:
        async def __aenter__(self):
            nonlocal opens
            opens += 1
            return self

        async def __aexit__(self, *args):
            return False

        async def send_realtime_audio_input(self, _payload):
            raise ConnectionResetError("network dropped")

        async def send_realtime_ping(self, _payload):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(10)
            raise StopAsyncIteration

    stt._open = lambda: DroppingWs()  # type: ignore[method-assign]

    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    wake_q = hub.subscribe("wake")
    sup = Supervisor(
        cfg, bus, sm, FakeBackend("answer"), on_before_idle=lambda: drain(wake_q)
    )
    session = Session(cfg, bus, sm, hub, FakeMic(), stt, sup, FakeCue())

    # 3 failing voice sessions trip the breaker; 4th skips network open completely.
    for _ in range(4):
        session.on_wake(0.8)
        await asyncio.sleep(0.01)
        hub.publish([0] * 1280)
        assert session._task is not None
        await asyncio.wait_for(session._task, timeout=3.0)
        assert sm.get() == State.IDLE.value

    assert opens == 3
    assert not breaker.allow()
    assert (
        sum(
            1
            for e in bus._history
            if e.type is EventType.ERROR and e.data["code"] == "error"
        )
        == 4
    )

    # Typed turn still succeeds while STT breaker is open.
    assert sup.start_text_turn("still works")
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert any(e.type is EventType.ANSWER for e in bus._history)


# 3. Mic read fails (backoff retries, no tight loop)
async def test_fault_mic_read_fails_retries_with_backoff():
    loop = asyncio.get_running_loop()
    hub = FrameHub()
    bus = EventBus()
    timestamps: list[float] = []

    class BrokenMic:
        def __init__(self, loop, sink, on_failure, device_index=-1):
            self.on_failure = on_failure
            self.stop_event = threading.Event()

        def start(self):
            timestamps.append(time.monotonic())
            loop.call_soon(self.on_failure, OSError("device disconnected"))

        def is_alive(self):
            return False

        def preroll(self):
            return []

    mic_sup = MicSupervisor(
        loop, hub, bus, max_retries=2, retry_delay_s=0.05, mic_factory=BrokenMic
    )
    mic_sup.start()
    await asyncio.sleep(0.22)
    mic_sup.stop()

    assert len(timestamps) == 3  # initial + 2 retries, never a tight loop
    assert timestamps[1] - timestamps[0] >= 0.04
    assert timestamps[2] - timestamps[1] >= 0.04
    mic_errors = [
        e
        for e in bus._history
        if e.type is EventType.ERROR and e.data["code"] == "mic_failed"
    ]
    assert len(mic_errors) == 3
    assert mic_errors[-1].data["recoverable"] is False


# 4. Tool raises (converted to error ToolMessage; turn finishes cleanly)
async def test_fault_tool_raises_returns_error_result_and_finishes(make_stack):
    llm = FakeModel(
        script=[tool_call("boom"), say("The boom tool failed."), say("All good.")]
    )
    _cfg, bus, sm, _backend, sup, _conn = await make_stack(llm)

    assert sup.start_text_turn("run boom")
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert any(
        e.type is EventType.TOOL_FINISHED
        and e.data["tool"] == "boom"
        and e.data["ok"] is False
        for e in bus._history
    )
    assert any(
        e.type is EventType.ANSWER and e.data["text"] == "The boom tool failed."
        for e in bus._history
    )

    assert sup.start_text_turn("next")
    await _finish(sup)
    assert sm.get() == State.IDLE.value


# 5. ask_user unanswered (resumes with TIMEOUT_NOTE, not parked, next turn works)
async def test_fault_ask_user_unanswered_resumes_and_clears_thread(make_stack):
    llm = FakeModel(
        script=[
            tool_call("ask_user", {"question": "When?"}),
            say("I need a time to set that reminder."),
            say("Next turn ok."),
        ]
    )
    _cfg, bus, sm, backend, sup, _conn = await make_stack(llm, follow_up_s=0.05)

    assert sup.start_text_turn("set a reminder")
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert sup.turn_id is not None
    assert await backend.pending_question(sup.turn_id) is None
    assert await backend.pending_threads() == []
    assert any(e.type is EventType.ANSWER for e in bus._history)

    assert sup.start_text_turn("say ok")
    await _finish(sup)
    assert sm.get() == State.IDLE.value


# 6. Daemon restarts while a question is pending
async def test_fault_daemon_restarts_while_question_pending(make_stack):
    llm1 = FakeModel(script=[tool_call("ask_user", {"question": "When?"})])
    _cfg, _bus1, _sm1, backend1, _sup1, conn1 = await make_stack(
        llm1, db_name="restart.sqlite"
    )
    _ = [e async for e in backend1.run("t-pending", "set a reminder")]
    assert await backend1.pending_question("t-pending") == "When?"
    await conn1.close()  # simulate daemon killed mid-AWAITING_REPLY

    llm2 = FakeModel(script=[say("Stopped because no answer."), say("Back online.")])
    _cfg2, bus2, sm2, backend2, sup2, _conn2 = await make_stack(
        llm2, db_name="restart.sqlite"
    )
    recovered = await recover_pending_threads(backend2, bus2)
    assert recovered == ["t-pending"]
    assert await backend2.pending_threads() == []
    assert any(
        e.type is EventType.ERROR
        and e.turn_id == "t-pending"
        and e.data["code"] == "recovered_after_restart"
        for e in bus2._history
    )

    assert sup2.start_text_turn("hello")
    await _finish(sup2)
    assert sm2.get() == State.IDLE.value
    assert any(
        e.type is EventType.ANSWER and e.data["text"] == "Back online."
        for e in bus2._history
    )


# 7. False wake (nobody speaks -> times out, drains, returns to IDLE)
async def test_fault_false_wake_times_out_drains_and_recovers(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    wake_q = hub.subscribe("wake")
    sup = Supervisor(
        cfg, bus, sm, FakeBackend("answer"), on_before_idle=lambda: drain(wake_q)
    )
    stt = FakeStt(SttResult(None, "no_speech"))
    session = Session(cfg, bus, sm, hub, FakeMic(), stt, sup, FakeCue())

    hub.publish([1] * 1280)
    session.on_wake(0.65)
    assert session._task is not None
    await asyncio.wait_for(session._task, timeout=3.0)

    assert sm.get() == State.IDLE.value
    assert wake_q.empty()
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "no_speech"
        for e in bus._history
    )

    # Next turn works cleanly.
    stt.result = SttResult("what time is it", "final")
    session.on_wake(0.85)
    await asyncio.wait_for(session._task, timeout=3.0)
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert any(e.type is EventType.ANSWER for e in bus._history)


# 8. Client disconnects mid-turn; reconnect with `since` replays missed events
def test_fault_client_disconnect_daemon_continues_and_since_resyncs(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    sup = Supervisor(cfg, bus, sm, FakeBackend("answer"))
    client = TestClient(build_app(cfg, bus, sm, sup, "tok", lambda _a: None))

    with client.websocket_connect("/ws?token=tok") as ws1:
        snap = ws1.receive_json()
        last_seq = snap["seq"]
        ws1.send_json({"type": "submit_text", "data": {"text": "hi"}})
        # Immediately disconnect before reading the answer.

    # Wait briefly for daemon turn to complete while no client is attached.
    for _ in range(50):
        if any(e.type is EventType.ANSWER for e in bus._history) and sm.get() == "IDLE":
            break
        time.sleep(0.02)

    assert sm.get() == "IDLE"
    with client.websocket_connect(f"/ws?token=tok&since={last_seq}") as ws2:
        _snap2 = ws2.receive_json()
        replayed = []
        for _ in range(4):
            ev = ws2.receive_json()
            replayed.append(ev["type"])
            if ev["type"] == "state_changed" and ev["data"]["state"] == "IDLE":
                break
        assert "answer" in replayed


# 9. Wake while busy (ignored; no second session)
async def test_fault_wake_while_busy_is_ignored(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    hub.subscribe("wake")
    sup = Supervisor(cfg, bus, sm, FakeBackend("answer"))
    stt = FakeStt(SttResult("hello", "final"), delay_s=0.05)
    session = Session(cfg, bus, sm, hub, FakeMic(), stt, sup, FakeCue())

    session.on_wake(0.8)
    first_task = session._task
    session.on_wake(0.9)  # ignored while LISTENING
    assert session._task is first_task
    assert first_task is not None
    await asyncio.wait_for(first_task, timeout=3.0)
    await _finish(sup)

    wake_events = [e for e in bus._history if e.type is EventType.WAKE]
    assert len(wake_events) == 1
    assert sm.get() == State.IDLE.value


# 10. Two triggers at once (PTT + wake -> only one session)
async def test_fault_simultaneous_ptt_and_wake_creates_one_session(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    hub.subscribe("wake")
    sup = Supervisor(cfg, bus, sm, FakeBackend("answer"))
    stt = FakeStt(SttResult("hi", "final"), delay_s=0.05)
    session = Session(cfg, bus, sm, hub, FakeMic(), stt, sup, FakeCue())

    session.on_wake(0.85)
    session.on_ptt("start")  # must be ignored since wake already claimed LISTENING
    assert session._task is not None
    await asyncio.wait_for(session._task, timeout=3.0)
    await _finish(sup)

    wake_events = [e for e in bus._history if e.type is EventType.WAKE]
    assert len(wake_events) == 1
    assert wake_events[0].data["source"] == "wake"
    assert sm.get() == State.IDLE.value


# 11. Slow client (never reads -> dropped by bus, daemon unaffected)
def test_fault_slow_client_is_dropped_without_blocking_daemon():
    bus = EventBus()
    slow_q, _ = bus.subscribe(maxsize=2)
    fast_q, _ = bus.subscribe(maxsize=10)

    for i in range(6):
        bus.emit(Event(type=EventType.TOKEN, data={"text": str(i)}))

    assert slow_q not in bus._subs
    assert fast_q in bus._subs
    assert fast_q.qsize() == 6


# 12. Garbage command over /ws (invalid JSON and unknown command type)
def test_fault_garbage_commands_rejected_daemon_unaffected(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    sup = Supervisor(cfg, bus, sm, FakeBackend("answer"))
    client = TestClient(build_app(cfg, bus, sm, sup, "tok", lambda _a: None))

    with client.websocket_connect("/ws?token=tok") as ws:
        ws.receive_json()  # snapshot
        ws.send_text("{not valid json")
        err1 = ws.receive_json()
        assert err1["type"] == "error" and err1["data"]["code"] == "invalid_command"

        ws.send_json({"type": "launch_missiles", "data": {}})
        err2 = ws.receive_json()
        assert err2["type"] == "error" and err2["data"]["code"] == "invalid_command"

        # Same connection still works for valid commands afterwards!
        ws.send_json({"type": "submit_text", "data": {"text": "still alive"}})
        seen_answer = False
        for _ in range(10):
            ev = ws.receive_json()
            if ev["type"] == "answer":
                seen_answer = True
                break
        assert seen_answer

    assert sm.get() == "IDLE"


# 13. Model returns raw plain-text tool call (no --jinja) -> no hang, ends IDLE
async def test_fault_model_returns_plain_text_tool_call_no_hang(make_stack):
    raw_call = '<tool_call>{"name": "get_time", "arguments": {}}</tool_call>'
    llm = FakeModel(script=[say(raw_call), say("Next turn works.")])
    _cfg, bus, sm, _backend, sup, _conn = await make_stack(llm)

    assert sup.start_text_turn("what time is it")
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert not any(e.type is EventType.TOOL_STARTED for e in bus._history)

    assert sup.start_text_turn("hello")
    await _finish(sup)
    assert sm.get() == State.IDLE.value
    assert any(
        e.type is EventType.ANSWER and e.data["text"] == "Next turn works."
        for e in bus._history
    )
