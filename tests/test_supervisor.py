import asyncio, pytest
from vesper.bus import EventBus
from vesper.config import Config
from vesper.state import StateMachine
from vesper.supervisor import Supervisor
from vesper.protocol import EventType
from .fakes import FakeBackend


def make(behaviour, tmp_path, **timeouts):
    cfg = Config(state_dir=tmp_path)
    for k, v in timeouts.items():
        setattr(cfg.timeouts, k, v)
    bus = EventBus()
    sm = StateMachine(bus)
    backend = FakeBackend(behaviour)
    return Supervisor(cfg, bus, sm, backend), bus, sm, backend


async def finish(sup: Supervisor):
    assert sup._task is not None
    await asyncio.wait_for(sup._task, 5)


async def test_normal_turn_ends_idle(tmp_path):
    sup, bus, sm, _ = make("answer", tmp_path)
    sup.start_text_turn("hi")
    await finish(sup)
    assert sm.get() == "IDLE"
    assert [e.type for e in bus._history if e.type is EventType.ANSWER]


async def test_backend_crash_ends_idle_with_error(tmp_path):
    sup, bus, sm, _ = make("raise", tmp_path)
    sup.start_text_turn("hi")
    await finish(sup)
    assert sm.get() == "IDLE"
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "internal" for e in bus._history
    )
    sup.backend.behaviour = "answer"  # the next turn must work
    assert sup.start_text_turn("again")
    await finish(sup)


async def test_turn_timeout(tmp_path):
    sup, bus, sm, _ = make("hang", tmp_path, turn_s=0.2)
    sup.start_text_turn("hi")
    await finish(sup)
    assert sm.get() == "IDLE"
    assert any(
        e.data.get("code") == "turn_timeout"
        for e in bus._history
        if e.type is EventType.ERROR
    )


async def test_unanswered_question_still_resumes(tmp_path):
    sup, bus, sm, backend = make("ask", tmp_path, follow_up_s=0.1)
    sup.start_text_turn("hi")
    await finish(sup)
    assert backend.resumed_with is None  # resumed with the timeout path
    assert sm.get() == "IDLE"


async def test_answered_question_resumes_with_reply(tmp_path):
    sup, bus, sm, backend = make("ask", tmp_path)
    sup.start_text_turn("hi")
    await asyncio.sleep(0.05)
    sup.reply("the second one")
    await finish(sup)
    assert backend.resumed_with == "the second one"


async def test_second_turn_refused_while_busy(tmp_path):
    sup, *_ = make("hang", tmp_path)
    assert sup.start_text_turn("a") and not sup.start_text_turn("b")
    sup.cancel()
