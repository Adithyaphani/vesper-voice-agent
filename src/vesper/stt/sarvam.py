import array
import asyncio
import base64
import logging
from collections.abc import Sequence

from sarvamai import AsyncSarvamAI
from sarvamai.types import (
    RealtimeAudioInput,
    RealtimePing,
)

from vesper.config import Config

from ..secrets import get_secret
from .base import SttResult
from .breaker import CircuitBreaker

log = logging.getLogger(__name__)


def _to_pcm_bytes(frame: bytes | bytearray | memoryview | Sequence[int]) -> bytes:
    if isinstance(frame, (bytes, bytearray, memoryview)):
        return bytes(frame)
    return array.array("h", frame).tobytes()


def b64(pcm: bytes | bytearray | memoryview | Sequence[int]) -> str:
    return base64.b64encode(_to_pcm_bytes(pcm)).decode("utf-8")


class SarvamStt:
    def __init__(self, cfg: Config, breaker: CircuitBreaker | None = None):
        self.cfg = cfg
        self.client = AsyncSarvamAI(api_subscription_key=get_secret("sarvam"))
        self.breaker = breaker or CircuitBreaker(failures=3, cool_off_s=60)

    def _open(self):
        return self.client.speech_to_text_realtime_streaming.connect(  # Same argument as the probe
            language_code="auto",
            model="saaras:v4",
            mode="translate",
            encoding="linear16",
            sample_rate=16000,
            silence_duration_ms=500,
        )

    async def transcribe(
        self,
        frames,
        on_partial,
        preroll=None,
        *,
        no_speech_s: float | None = None,
        trace=None,
    ) -> SttResult:
        if not self.breaker.allow():
            return SttResult(
                None, "error"
            )  # The caller shows "speech service unavailable."
        spoken = asyncio.Event()
        sent: list[bytes] = []  # buffered for replay (6.3)
        try:
            async with self._open() as ws:
                if trace is not None:
                    trace.mark("ws_open")
                sender = asyncio.create_task(self._sender(ws, frames, preroll, sent))
                pinger = asyncio.create_task(self._pinger(ws))
                receiver = asyncio.create_task(
                    self._receiver(ws, on_partial, spoken, trace=trace)
                )
                tasks = [sender, pinger, receiver]
                try:
                    return await self._wait(
                        tasks, receiver, spoken, no_speech_s=no_speech_s
                    )
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(
                        *tasks, return_exceptions=True
                    )  # Cancel all three together always
        except asyncio.CancelledError:
            raise
        except Exception:
            self.breaker.record_failure()
            log.exception("stt failed")
            return SttResult(None, "error")

    async def _wait(
        self,
        tasks: list[asyncio.Task],
        receiver,
        spoken: asyncio.Event,
        *,
        no_speech_s: float | None = None,
    ) -> SttResult:
        t = self.cfg.timeouts
        wait_s = t.no_speech_s if no_speech_s is None else no_speech_s
        spoke = asyncio.create_task(spoken.wait())
        try:
            if not await self._race(
                {spoke, receiver}, tasks, wait_s
            ):  # 8 s (or 15 s follow-up) for speech to start
                return SttResult(None, "no_speech")
            if not await self._race({receiver}, tasks, t.hard_cap_s):  # 30 s hard cap
                return SttResult(None, "hard_cap")
        finally:
            spoke.cancel()
        text = receiver.result()
        self.breaker.record_success()
        return SttResult(text, "final" if text else "no_speech")

    async def _race(
        self, goals: set, tasks: list[asyncio.Task], timeout: float
    ) -> bool:
        """True if one of `goals` finishes first, False on timeout. If the sender, pinger
        or receiver fails first, raise its error now instead of waiting out the timeout."""
        done, _ = await asyncio.wait(
            {*goals, *tasks}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        for d in done:
            if not d.cancelled() and d.exception() is not None:
                raise d.exception()
        return bool(done & goals)

    async def _sender(self, ws, frames, preroll, sent):
        for pcm in preroll or []:  # push-to-talk pre-roll only
            sent.append(pcm)
            await ws.send_realtime_audio_input(RealtimeAudioInput(audio=b64(pcm)))
        while True:
            pcm = await frames.get()  # already frained of the wake cue
            sent.append(pcm)
            await ws.send_realtime_audio_input(RealtimeAudioInput(audio=b64(pcm)))

    async def _pinger(self, ws):
        while True:
            await asyncio.sleep(5)  # 5 s; no pings means a 1008 close at 60 s
            await ws.send_realtime_ping(RealtimePing())

    async def _receiver(self, ws, on_parital, spoken: asyncio.Event, *, trace=None):
        async for ev in ws:
            if ev.event == "vad.speech_start":
                if trace is not None and "speech_start" not in trace.marks:
                    trace.mark("speech_start")
                spoken.set()
            elif ev.event == "vad.speech_end":
                if trace is not None:
                    trace.mark("speech_end")
            elif ev.event == "transcript.partial":
                on_parital(ev.text)
            elif ev.event == "transcript.final":
                return ev.text  # final-only: partials are display, not input
        return None
