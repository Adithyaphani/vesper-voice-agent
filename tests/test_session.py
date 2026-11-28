import asyncio
import base64
import struct
import wave

from tests.fakes import FakeBackend
from vesper.audio.cue import Cue, generate_cue_wav
from vesper.audio.hub import FrameHub
from vesper.audio.wake import drain
from vesper.bus import EventBus
from vesper.config import Config
from vesper.protocol import EventType
from vesper.session import Session
from vesper.state import StateMachine
from vesper.stt.base import SttResult
from vesper.stt.sarvam import b64
from vesper.supervisor import Supervisor


class FakeMic:
    def __init__(self, frames=None):
        self._frames = frames if frames is not None else [[1, 2, 3]]

    def preroll(self):
        return list(self._frames)


class FakeCue:
    def __init__(self, events: list[str] | None = None, hub: FrameHub | None = None):
        self.events = events if events is not None else []
        self.hub = hub

    async def play(self) -> None:
        self.events.append("cue_start")
        # Simulate chime audio arriving during cue playback.
        if self.hub is not None:
            self.hub.publish([99] * 1280)
        await asyncio.sleep(0)
        self.events.append("cue_end")


class FakeStt:
    def __init__(
        self,
        result: SttResult | None = None,
        *,
        partial: str | None = None,
        delay_s: float = 0.0,
        raise_exc: Exception | None = None,
        log: list[str] | None = None,
    ):
        self.result = result or SttResult("hello", "final")
        self.partial = partial
        self.delay_s = delay_s
        self.raise_exc = raise_exc
        self.log = log if log is not None else []
        self.seen_preroll = "unset"
        self.seen_queue_empty_at_start: bool | None = None

    async def transcribe(self, frames, on_partial, preroll=None) -> SttResult:
        self.log.append("stt_start")
        self.seen_preroll = preroll
        self.seen_queue_empty_at_start = frames.empty()
        if self.partial:
            on_partial(self.partial)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.result


def make_session(tmp_path, stt, backend_behaviour="answer", events_log=None):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    wake_q = hub.subscribe("wake")
    sup = Supervisor(
        cfg,
        bus,
        sm,
        FakeBackend(backend_behaviour),
        on_before_idle=lambda: drain(wake_q),
    )
    cue = FakeCue(events_log, hub)
    mic = FakeMic([[10, 20], [30, 40]])
    session = Session(cfg, bus, sm, hub, mic, stt, sup, cue, ptt_grace_s=0.05)
    return session, bus, sm, hub, wake_q, sup


def test_frame_hub_fans_out_and_drops_oldest_when_full():
    hub = FrameHub()
    q1 = hub.subscribe("wake", maxsize=2)
    q2 = hub.subscribe("stt", maxsize=2)
    hub.publish(1)
    hub.publish(2)
    hub.publish(3)  # drops oldest (1)
    assert [q1.get_nowait(), q1.get_nowait()] == [2, 3]
    assert [q2.get_nowait(), q2.get_nowait()] == [2, 3]
    hub.unsubscribe("stt")
    assert hub.get("stt") is None


async def test_cue_noop_when_missing_and_generator_writes_valid_wav(tmp_path):
    wav_path = tmp_path / "cue.wav"
    cue = Cue(wav_path)
    await cue.play()  # must not raise when file is absent
    generate_cue_wav(wav_path)
    assert wav_path.exists()
    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 4000


def test_sarvam_b64_accepts_bytes_and_int16_list():
    raw = struct.pack("<3h", -100, 0, 250)
    assert b64(raw) == base64.b64encode(raw).decode("utf-8")
    assert b64([-100, 0, 250]) == base64.b64encode(raw).decode("utf-8")


async def test_wake_sequence_cue_drain_stt_and_consistent_turn_id(tmp_path):
    order: list[str] = []
    stt = FakeStt(
        SttResult("what is two plus two", "final"), partial="what is", log=order
    )
    session, bus, sm, hub, wake_q, sup = make_session(tmp_path, stt, events_log=order)
    hub.publish([7] * 1280)  # stale frame before wake
    session.on_wake(0.87)
    await asyncio.wait_for(session._task, 5)
    assert sup._task is not None
    await asyncio.wait_for(sup._task, 5)

    assert order == ["cue_start", "cue_end", "stt_start"]
    assert stt.seen_preroll is None  # wake never replays preroll
    assert stt.seen_queue_empty_at_start is True  # STT subscribed after drain
    assert wake_q.empty()  # drained before returning to IDLE
    assert sm.get() == "IDLE"

    types = [e.type for e in bus._history]
    assert EventType.WAKE in types
    assert EventType.PARTIAL in types
    assert EventType.FINAL in types
    assert EventType.ANSWER in types
    assert EventType.TRACE in types

    turn_ids = {e.turn_id for e in bus._history if e.turn_id is not None}
    assert len(turn_ids) == 1  # single turn_id from wake through answer/trace


async def test_false_wake_no_speech_drains_and_returns_idle(tmp_path):
    stt = FakeStt(SttResult(None, "no_speech"))
    session, bus, sm, _hub, wake_q, sup = make_session(tmp_path, stt)
    session.on_wake(0.61)
    await asyncio.wait_for(session._task, 5)

    assert sm.get() == "IDLE"
    assert wake_q.empty()
    assert not sup.busy
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "no_speech"
        for e in bus._history
    )


async def test_ptt_uses_preroll_and_toggle_stops_utterance(tmp_path):
    stt = FakeStt(SttResult("open firefox", "final"), delay_s=0.02)
    session, bus, sm, _hub, _wake_q, sup = make_session(tmp_path, stt)
    session.on_ptt("toggle")  # starts listening
    assert sm.get() == "LISTENING"
    session.on_ptt("toggle")  # stops listening; grace window lets final arrive
    await asyncio.wait_for(session._task, 5)
    assert sup._task is not None
    await asyncio.wait_for(sup._task, 5)

    assert stt.seen_preroll == [[10, 20], [30, 40]]
    assert sm.get() == "IDLE"
    assert any(e.type is EventType.ANSWER for e in bus._history)


async def test_ptt_stop_with_no_speech_times_out_grace_cleanly(tmp_path):
    stt = FakeStt(SttResult("late", "final"), delay_s=5.0)
    session, bus, sm, _hub, _wake_q, _sup = make_session(tmp_path, stt)
    session.on_ptt("start")
    await asyncio.sleep(0.01)
    session.on_ptt("stop")
    await asyncio.wait_for(session._task, 2)

    assert sm.get() == "IDLE"
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "no_speech"
        for e in bus._history
    )


async def test_session_ignores_trigger_while_busy_and_recovers_from_stt_error(tmp_path):
    stt = FakeStt(raise_exc=RuntimeError("boom"), delay_s=0.02)
    session, bus, sm, _hub, _wake_q, _sup = make_session(tmp_path, stt)
    session.on_wake(0.9)
    first_task = session._task
    session.on_wake(0.95)  # ignored while listening
    assert session._task is first_task
    await asyncio.wait_for(first_task, 5)

    assert sm.get() == "IDLE"
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "internal" for e in bus._history
    )


async def test_session_cancel_returns_idle(tmp_path):
    stt = FakeStt(delay_s=5.0)
    session, bus, sm, _hub, _wake_q, _sup = make_session(tmp_path, stt)
    session.on_wake(0.8)
    await asyncio.sleep(0.01)
    session.cancel()
    try:
        await asyncio.wait_for(session._task, 2)
    except asyncio.CancelledError:
        pass
    assert sm.get() == "IDLE"
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "cancelled"
        for e in bus._history
    )
