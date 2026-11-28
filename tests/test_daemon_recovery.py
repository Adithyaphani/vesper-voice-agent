import asyncio
import threading

import aiosqlite
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from tests.fakes import FakeBackend
from tests.test_langchain_backend import FakeModel, say, tool_call
from vesper.agent.langchain_backend import LangChainBackend
from vesper.api import build_app, ensure_loopback
from vesper.audio.hub import FrameHub
from vesper.bus import EventBus
from vesper.config import Config
from vesper.daemon.__main__ import MicSupervisor, recover_pending_threads
from vesper.protocol import EventType
from vesper.state import StateMachine
from vesper.supervisor import Supervisor


def test_ensure_loopback_accepts_loopback_and_rejects_non_loopback():
    for host in ("127.0.0.1", "::1", "localhost"):
        ensure_loopback(host)
    for host in ("0.0.0.0", "192.168.1.10", "example.com"):
        with pytest.raises(ValueError, match="non-loopback"):
            ensure_loopback(host)


def test_build_app_refuses_non_loopback_host(tmp_path):
    cfg = Config(state_dir=tmp_path)
    cfg.api.host = "0.0.0.0"
    bus = EventBus()
    sm = StateMachine(bus)
    with pytest.raises(ValueError, match="non-loopback"):
        build_app(
            cfg, bus, sm, Supervisor(cfg, bus, sm, FakeBackend()), "tok", lambda c: None
        )


def test_cancel_turn_command_invokes_on_cancel(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    cancelled: list[str] = []
    client = TestClient(
        build_app(
            cfg,
            bus,
            sm,
            Supervisor(cfg, bus, sm, FakeBackend()),
            "tok",
            lambda c: None,
            on_cancel=lambda: cancelled.append("session"),
        )
    )
    with client.websocket_connect("/ws?token=tok") as ws:
        ws.receive_json()  # snapshot
        ws.send_json({"type": "cancel_turn", "data": {}})
        # Send another message or close cleanly to let the server process it
    assert cancelled == ["session"]


async def test_recover_pending_threads_resumes_and_emits_error(tmp_path):
    db = tmp_path / "checkpoints.sqlite"
    conn1 = await aiosqlite.connect(db)
    try:
        saver1 = AsyncSqliteSaver(conn1)
        await saver1.setup()
        backend1 = LangChainBackend(
            Config(state_dir=tmp_path),
            [],
            saver1,
            llm=FakeModel(script=[tool_call("ask_user", {"question": "When?"})]),
        )
        _ = [e async for e in backend1.run("parked-1", "set a reminder")]
        assert await backend1.pending_question("parked-1") == "When?"
    finally:
        await conn1.close()

    bus = EventBus()
    conn2 = await aiosqlite.connect(db)
    try:
        saver2 = AsyncSqliteSaver(conn2)
        await saver2.setup()
        backend2 = LangChainBackend(
            Config(state_dir=tmp_path),
            [],
            saver2,
            llm=FakeModel(script=[say("I still need a time.")]),
        )
        recovered = await recover_pending_threads(backend2, bus)
        assert recovered == ["parked-1"]
        assert await backend2.pending_threads() == []
        assert any(
            e.type is EventType.ERROR
            and e.turn_id == "parked-1"
            and e.data["code"] == "recovered_after_restart"
            for e in bus._history
        )
    finally:
        await conn2.close()


async def test_mic_supervisor_retries_then_emits_fatal_error():
    loop = asyncio.get_running_loop()
    hub = FrameHub()
    bus = EventBus()
    starts = 0

    class FailingMic:
        def __init__(self, loop, sink, on_failure, device_index=-1):
            self.on_failure = on_failure
            self.stop_event = threading.Event()

        def start(self):
            nonlocal starts
            starts += 1
            loop.call_soon(self.on_failure, RuntimeError("mic unplugged"))

        def is_alive(self):
            return False

        def preroll(self):
            return []

    mic_sup = MicSupervisor(
        loop,
        hub,
        bus,
        max_retries=2,
        retry_delay_s=0.01,
        mic_factory=FailingMic,
    )
    mic_sup.start()
    await asyncio.sleep(0.1)
    mic_sup.stop()

    assert starts == 3  # 1 initial + 2 retries
    mic_errors = [
        e
        for e in bus._history
        if e.type is EventType.ERROR and e.data["code"] == "mic_failed"
    ]
    assert len(mic_errors) == 3
    assert mic_errors[-1].data["recoverable"] is False
    assert any(
        e.type is EventType.HEALTH and e.data == {"component": "mic", "status": "error"}
        for e in bus._history
    )
