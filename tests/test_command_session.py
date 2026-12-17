"""Tests for Phase 2 Step 11: Command session mode, rest-state invariant, and flagged conversation mode."""

import asyncio
import contextlib
from collections.abc import AsyncIterator

import numpy as np
import pytest

from vesper.audio.cue import generate_tick_wav
from vesper.audio.hub import FrameHub
from vesper.audio.wake import RESULT_KEY, WakeStats, wake_consumer
from vesper.bus import EventBus
from vesper.config import Config, Features, SessionConfig
from vesper.protocol import Event, EventType, State
from vesper.session import Session
from vesper.state import StateMachine
from vesper.stt.base import SttResult
from vesper.supervisor import Supervisor


class _FakeCue:
    def __init__(self) -> None:
        self.plays = 0

    async def play(self) -> None:
        self.plays += 1


class _ScriptedStt:
    """Returns a sequence of SttResults (or raises an exception for fault testing)."""

    def __init__(self, script: list[SttResult | Exception], delay_s: float = 0.01):
        self._script = list(script)
        self._delay_s = delay_s
        self.calls = 0

    async def transcribe(
        self, frames, on_partial, preroll=None, *, no_speech_s=None, trace=None
    ) -> SttResult:
        self.calls += 1
        await asyncio.sleep(self._delay_s)
        if not self._script:
            return SttResult(None, "no_speech", source="local")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _ScriptedBackend:
    """Records utterances and optionally faults on a chosen utterance."""

    def __init__(self, *, fault_on: str | None = None):
        self.seen: list[str] = []
        self.sessions_seen: list[str | None] = []
        self._fault_on = fault_on

    async def run(
        self, turn_id: str, user_text: str, *, session_id=None, turn=None
    ) -> AsyncIterator[Event]:
        self.seen.append(user_text)
        self.sessions_seen.append(session_id)
        if self._fault_on and user_text == self._fault_on:
            raise RuntimeError("boom inside turn")
        yield Event(type=EventType.ANSWER, data={"text": f"ok: {user_text}"})


def _make_harness(
    tmp_path,
    stt_script: list[SttResult | Exception],
    *,
    command_session: bool = True,
    conversation: bool = False,
    command_idle_s: float = 0.2,
    command_max_s: float = 10.0,
    conversation_idle_s: float = 0.1,
    fault_on: str | None = None,
    stt_delay_s: float = 0.01,
):
    cfg = Config(
        state_dir=tmp_path / "state",
        data_dir=tmp_path / "data",
        features=Features(
            command_session=command_session,
            conversation=conversation,
        ),
        session=SessionConfig(
            command_idle_s=command_idle_s,
            command_max_s=command_max_s,
            conversation_idle_s=conversation_idle_s,
        ),
    )
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    bus = EventBus()
    state = StateMachine(bus)
    hub = FrameHub()
    wake_q = hub.subscribe("wake")
    backend = _ScriptedBackend(fault_on=fault_on)
    stt = _ScriptedStt(stt_script, delay_s=stt_delay_s)
    cue = _FakeCue()
    tick = _FakeCue()

    sup = Supervisor(cfg, bus, state, backend)
    sess = Session(cfg, bus, state, hub, None, stt, sup, cue, tick_cue=tick)
    sup._rest_state_fn = sess.rest_state
    sup._on_turn_done = sess.on_turn_done
    return cfg, bus, state, hub, wake_q, backend, stt, tick, sup, sess


def test_generate_tick_wav(tmp_path):
    p = generate_tick_wav(tmp_path / "tick.wav")
    assert p.exists() and p.stat().st_size > 100


async def test_session_command_three_commands_01_and_silence_ends_idle(tmp_path):
    """Guide §11: one trigger -> 'volume up', 'pause', 'open firefox' -> silence -> IDLE."""
    _cfg, bus, state, _hub, _wq, backend, _stt, tick, _sup, sess = _make_harness(
        tmp_path,
        [
            SttResult("volume up", "final", source="local"),
            SttResult("pause", "final", source="local"),
            SttResult("open firefox", "final", source="local"),
            SttResult(None, "no_speech", source="local"),
        ],
    )
    assert sess.start_command_session() is True
    assert sess._cmd_task is not None
    await asyncio.wait_for(sess._cmd_task, timeout=2.0)

    assert backend.seen == ["volume up", "pause", "open firefox"]
    assert state.get() == State.IDLE.value
    assert tick.plays >= 4  # initial tick + 3 post-command ticks
    states = [e.data["state"] for e in bus._history if e.type is EventType.STATE]
    assert "COMMAND_SESSION" in states
    assert states[-1] == "IDLE"


async def test_session_command_idle_timeout_01_and_exit_phrase(tmp_path):
    """Immediate idle silence OR exit phrase ('that's all') returns cleanly to IDLE."""
    _cfg, _bus, state, _hub, _wq, backend, _stt, _tick, _sup, sess = _make_harness(
        tmp_path, [SttResult(None, "no_speech", source="local")]
    )
    sess.start_command_session()
    assert sess._cmd_task is not None
    await asyncio.wait_for(sess._cmd_task, timeout=2.0)
    assert backend.seen == []
    assert state.get() == State.IDLE.value

    # Exit phrase ("that's all") ends session without invoking backend
    _cfg2, _bus2, state2, _hub2, _wq2, backend2, _stt2, _t2, _sup2, sess2 = (
        _make_harness(
            tmp_path / "exit",
            [
                SttResult("volume up", "final", source="local"),
                SttResult("that's all", "final", source="local"),
                SttResult("pause", "final", source="local"),
            ],
        )
    )
    sess2.start_command_session()
    assert sess2._cmd_task is not None
    await asyncio.wait_for(sess2._cmd_task, timeout=2.0)
    assert backend2.seen == ["volume up"]
    assert state2.get() == State.IDLE.value


async def test_session_command_fault_returns_rest_01_and_session_fault_returns_idle(
    tmp_path,
):
    """A fault in a turn returns to COMMAND_SESSION; a fault in the session itself returns to IDLE."""
    # 1. Fault inside turn #1 -> returns to COMMAND_SESSION, turn #2 still runs!
    _cfg, bus, state, _hub, _wq, backend, _stt, _tick, _sup, sess = _make_harness(
        tmp_path,
        [
            SttResult("bad command", "final", source="local"),
            SttResult("pause", "final", source="local"),
            SttResult(None, "no_speech", source="local"),
        ],
        fault_on="bad command",
    )
    sess.start_command_session()
    assert sess._cmd_task is not None
    await asyncio.wait_for(sess._cmd_task, timeout=2.0)
    assert backend.seen == ["bad command", "pause"]
    assert any(
        e.type is EventType.ERROR and e.data.get("code") == "internal"
        for e in bus._history
    )
    assert state.get() == State.IDLE.value

    # 2. Fault inside the command session loop itself -> cleanly exits to IDLE
    _cfg2, bus2, state2, _hub2, _wq2, _be2, _stt2, _t2, _sup2, sess2 = _make_harness(
        tmp_path / "sfault",
        [RuntimeError("stt hardware crash")],
    )
    sess2.start_command_session()
    assert sess2._cmd_task is not None
    await asyncio.wait_for(sess2._cmd_task, timeout=2.0)
    assert state2.get() == State.IDLE.value
    assert sess2.rest_state() is State.IDLE
    assert any(
        e.type is EventType.ERROR and e.data.get("code") == "command_session_failed"
        for e in bus2._history
    )


async def test_session_command_wake_ignored_01(tmp_path):
    """During COMMAND_SESSION, wake_consumer discards frames and never fires on_wake."""
    cfg, _bus, state, _hub, wake_q, _backend, _stt, _tick, _sup, sess = _make_harness(
        tmp_path,
        [SttResult(None, "no_speech", source="local")],
        stt_delay_s=0.15,
    )

    class _AlwaysFireWakeModel:
        def predict(self, _buf):
            return {RESULT_KEY: 0.99}

    wakes: list[float] = []
    wake_task = asyncio.create_task(
        wake_consumer(
            wake_q,
            _AlwaysFireWakeModel(),
            state,
            cfg.wakeword,
            lambda score, _audio: wakes.append(score),
            WakeStats(),
        )
    )
    try:
        sess.start_command_session()
        await asyncio.sleep(0.02)
        assert state.get() != State.IDLE.value
        # Feed 30 frames (> 25-frame window) while in COMMAND_SESSION/LISTENING
        frame = np.zeros(1280, dtype=np.int16)
        for _ in range(30):
            wake_q.put_nowait(frame)
            await asyncio.sleep(0.002)
        assert wakes == []
        assert sess._cmd_task is not None
        await asyncio.wait_for(sess._cmd_task, timeout=2.0)
        assert wakes == []
        assert state.get() == State.IDLE.value
    finally:
        wake_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wake_task


async def test_command_session_ten_minute_cap_and_end_command(tmp_path):
    """Hard cap ends session cleanly, and end_command_session aborts immediately."""
    # Cap test with 0.05s cap
    _cfg, _bus, state, _hub, _wq, backend, _stt, _tick, _sup, sess = _make_harness(
        tmp_path / "cap",
        [
            SttResult("volume up", "final", source="local"),
            SttResult("pause", "final", source="local"),
            SttResult("mute", "final", source="local"),
        ],
        command_max_s=0.05,
        stt_delay_s=0.04,
    )
    sess.start_command_session()
    assert sess._cmd_task is not None
    await asyncio.wait_for(sess._cmd_task, timeout=2.0)
    assert len(backend.seen) < 3
    assert state.get() == State.IDLE.value

    # Explicit end_command_session cancels active listening immediately
    _cfg2, _bus2, state2, _hub2, _wq2, _be2, _stt2, _t2, _sup2, sess2 = _make_harness(
        tmp_path / "end",
        [SttResult("volume up", "final", source="local")],
        stt_delay_s=5.0,
    )
    sess2.start_command_session()
    await asyncio.sleep(0.03)
    sess2.end_command_session()
    assert sess2._cmd_task is not None
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(sess2._cmd_task, timeout=1.0)
    assert state2.get() == State.IDLE.value


async def test_flagged_conversation_mode_off_by_default_and_works_when_enabled(
    tmp_path,
):
    # Off by default: turn ends in IDLE and does not trigger follow-up listening
    _cfg, _bus, state, _hub, _wq, _backend, stt, _tick, sup, _sess = _make_harness(
        tmp_path / "off",
        [SttResult("follow up question", "final", source="cloud")],
        conversation=False,
    )
    sup.start_text_turn("hello")
    await sup.wait_current_turn()
    await asyncio.sleep(0.05)
    assert stt.calls == 0
    assert state.get() == State.IDLE.value

    # Enabled: listens for follow-up on the SAME session_id, then ends in IDLE on silence
    _cfg2, _bus2, state2, _hub2, _wq2, backend2, stt2, _t2, sup2, sess2 = _make_harness(
        tmp_path / "on",
        [
            SttResult("follow up question", "final", source="cloud"),
            SttResult(None, "no_speech", source="local"),
        ],
        conversation=True,
        conversation_idle_s=0.05,
    )
    sup2.start_text_turn("first question")
    await sup2.wait_current_turn()
    # Wait for conversation follow-up turn + final silence window to finish
    for _ in range(40):
        if (
            len(backend2.seen) >= 2
            and state2.get() == State.IDLE.value
            and not sup2.busy
        ):
            break
        await asyncio.sleep(0.02)
    assert backend2.seen == ["first question", "follow up question"]
    assert backend2.sessions_seen[0] == backend2.sessions_seen[1]
    assert stt2.calls >= 1
    assert state2.get() == State.IDLE.value
    assert sess2.rest_state() is State.IDLE


@pytest.mark.parametrize(
    "phrase",
    [
        "Exit.",
        "QUIT!",
        "Done.",
        "Finish.",
        "I'm Done.",
        "That's It!",
        "That's All.",
        "Stop Listening.",
        "Exit Command Mode.",
    ],
)
async def test_command_exit_phrases_end_active_session_only(tmp_path, phrase: str):
    """Every exit phrase with punctuation/mixed case ends an active command session without reaching the agent."""
    _cfg, bus, state, _hub, _wq, backend, _stt, _tick, _sup, sess = _make_harness(
        tmp_path,
        [SttResult(phrase, "final", source="cloud")],
    )
    events: list[Event] = []
    q, _ = bus.subscribe()

    sess.start_command_session()
    assert sess._cmd_task is not None
    await asyncio.wait_for(sess._cmd_task, timeout=2.0)

    while not q.empty():
        events.append(q.get_nowait())

    assert backend.seen == []
    assert state.get() == State.IDLE.value
    assert not sess.in_command_session
    assert any(
        e.type is EventType.ANSWER and "Ending command mode" in e.data.get("text", "")
        for e in events
    )


@pytest.mark.parametrize(
    "phrase",
    ["Exit.", "Quit.", "Done.", "Finish.", "I'm done.", "That's it."],
)
async def test_command_exit_phrases_do_not_fire_outside_session(phrase: str):
    """Outside a command session, exit phrases must NOT match session.command_end in Tier 1."""
    from vesper.handlers.ctx import Turn
    from vesper.handlers.registry import Registry
    from vesper.handlers.session import register_session_handlers
    from vesper.prompts import Prompts
    from vesper.router.intents import load_intents
    from vesper.router.slots import default_slot_registry
    from vesper.router.tier1 import Tier1Router
    from vesper.session_ids import SessionIds

    bus = EventBus()
    sm = StateMachine(bus)
    prompts = Prompts(bus, sm)
    reg = Registry()
    register_session_handlers(
        reg,
        SessionIds(),
        on_command_start=lambda: True,
        on_command_end=lambda: None,
    )
    sreg = default_slot_registry()
    intents = load_intents(
        None,
        reg,
        sreg,
        skip_files=frozenset(
            {
                "apps.yaml",
                "files.yaml",
                "info.yaml",
                "media.yaml",
                "net.yaml",
                "power.yaml",
                "reminders.yaml",
                "screen.yaml",
                "system.yaml",
                "volume.yaml",
                "web.yaml",
                "windows.yaml",
            }
        ),
    )

    in_session = {"active": False}
    router = Tier1Router(
        intents,
        sreg,
        prompts,
        bus,
        guards={"in_command_session": lambda: in_session["active"]},
    )

    dec_outside = await router.route(Turn(id="out", utterance=phrase))
    assert dec_outside.tier == 0 and dec_outside.intent is None

    in_session["active"] = True
    dec_inside = await router.route(Turn(id="in", utterance=phrase))
    assert dec_inside.tier == 1 and dec_inside.intent == "session.command_end"
