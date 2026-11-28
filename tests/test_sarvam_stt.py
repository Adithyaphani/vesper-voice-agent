import asyncio
from types import SimpleNamespace

import pytest

from vesper.config import Config
from vesper.stt.breaker import CircuitBreaker
from vesper.stt.sarvam import SarvamStt


class FakeWs:
    """Stands in for the Sarvam connection. `script` is a list of (delay_s, event, text)."""

    def __init__(self, script, fail_on_send=False):
        self.script, self.fail_on_send = script, fail_on_send
        self.sent, self.pings, self.closed = [], 0, False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def send_realtime_audio_input(self, msg):
        if self.fail_on_send:
            raise ConnectionError("socked cloased")
        self.sent.append(msg)

    async def send_realtime_ping(self, msg):
        self.pings += 1

    def __aiter__(self):
        return self._events()

    async def _events(self):
        for delay, event, text in self.script:
            await asyncio.sleep(delay)
            yield SimpleNamespace(event=event, text=text)
        await asyncio.sleep(3600)  # Connection stays open, nothing more arrives


class FakeSarvamStt(SarvamStt):
    """The real SarvamStt logic with the network swapped for a FakeWs."""

    def __init__(self, cfg, ws, breaker=None):
        self.cfg, self._ws = cfg, ws
        self.breaker = breaker or CircuitBreaker(failures=3, cool_off_s=60)

    def _open(self):
        return self._ws


def cfg(no_speech_s=1.0, hard_cap_s=2.0):
    c = Config()
    c.timeouts.no_speech_s, c.timeouts.hard_cap_s = no_speech_s, hard_cap_s
    return c


def frames(n=3):
    q = asyncio.Queue()
    for _ in range(n):
        q.put_nowait(b"\x00\x00" * 1280)
    return q


async def run(stt, q=None):
    partials = []
    result = await stt.transcribe(q or frames(), partials.append)
    await asyncio.sleep(0)  # let cancelled tasks finish
    leftover = asyncio.all_tasks() - {asyncio.current_task()}
    assert not leftover, f"leaked tasks: {leftover}"
    return result, partials


async def test_normal_final():
    ws = FakeWs(
        [
            (0.0, "session.begin", None),
            (0.02, "vad.speech_start", None),
            (0.02, "transcript.partial", "open"),
            (0.02, "transcript.final", "open firefox"),
        ]
    )
    stt = FakeSarvamStt(cfg(), ws)
    result, partials = await run(stt)
    assert (result.text, result.reason) == ("open firefox", "final")
    assert partials == ["open"]
    assert len(ws.sent) == 3  # the three queued frames were sent
    assert ws.closed
    assert stt.breaker._count == 0


async def test_no_speech_times_out():
    ws = FakeWs([(0.0, "session.begin", None)])
    result, _ = await run(FakeSarvamStt(cfg(no_speech_s=0.2), ws))
    assert (result.text, result.reason) == (None, "no_speech")


async def test_hard_cap():
    ws = FakeWs([(0.0, "session.begin", None), (0.02, "vad.speech_start", None)])
    result, _ = await run(FakeSarvamStt(cfg(no_speech_s=0.5, hard_cap_s=0.2), ws))
    assert (result.text, result.reason) == (None, "hard_cap")


async def test_send_failure_is_an_error_and_counts_toward_the_breaker():
    ws = FakeWs([(0.0, "session.begin", None)], fail_on_send=True)
    stt = FakeSarvamStt(cfg(no_speech_s=1.0), ws)
    result, _ = await asyncio.wait_for(
        run(stt), 0.8
    )  # must not sit out the 1 s no-speech wait
    assert (result.text, result.reason) == (None, "error")
    assert stt.breaker._count == 1


async def test_receiver_failure_is_an_error():
    class Boom(FakeWs):
        async def _events(self):
            yield SimpleNamespace(event="session.begin", text=None)
            raise ConnectionError("1008 inactivity timeout")

    stt = FakeSarvamStt(cfg(), Boom([]))
    result, _ = await run(stt)
    assert (result.text, result.reason) == (None, "error")
    assert stt.breaker._count == 1


async def test_open_breaker_skips_the_connection():
    stt = FakeSarvamStt(
        cfg(), FakeWs([]), breaker=CircuitBreaker(failures=1, cool_off_s=60)
    )
    stt.breaker.record_failure()
    result, _ = await run(stt)
    assert result.reason == "error" and not stt._ws.closed  # never connected


async def test_cancel_leaves_no_tasks():
    ws = FakeWs([(0.0, "session.begin", None)])
    stt = FakeSarvamStt(cfg(no_speech_s=5), ws)
    task = asyncio.create_task(stt.transcribe(frames(), lambda t: None))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert not (asyncio.all_tasks() - {asyncio.current_task()})
