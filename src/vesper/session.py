import asyncio
import logging
from datetime import datetime
from typing import Any

from .audio.wake import drain
from .logging import new_turn_id
from .protocol import Event, EventType, State, error
from .stt.base import SttResult
from .trace import Trace

log = logging.getLogger(__name__)


class Session:
    """One listening session: trigger, cue, drain, STT, hand the text to the supervisor."""

    def __init__(
        self,
        cfg,
        bus,
        state,
        hub,
        mic,
        stt,
        supervisor,
        cue,
        ptt_grace_s: float = 1.5,
        wake_logger: Any = None,
        wake_stats: Any = None,
    ):
        self.cfg, self.bus, self.state, self.hub = cfg, bus, state, hub
        self.mic, self.stt, self.sup, self.cue = mic, stt, supervisor, cue
        self.ptt_grace_s = ptt_grace_s
        self.wake_logger = wake_logger
        self.wake_stats = wake_stats
        self._task: asyncio.Task | None = None
        self._ptt_open: asyncio.Event | None = None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    # --- triggers -------------------------------------------------------
    def on_wake(self, score: float, audio: Any = None) -> None:
        self._begin(
            "wake", {"score": round(score, 3)}, wake_score=score, wake_audio=audio
        )

    def on_ptt(self, action: str) -> None:
        listening = (
            self._ptt_open is not None
            and not self._ptt_open.is_set()
            and self.state.get() == State.LISTENING.value
        )
        if action == "toggle":
            action = "stop" if listening else "start"
        if action == "start":
            if self.state.get() != State.IDLE.value or self.busy:
                return
            self._ptt_open = asyncio.Event()
            self._begin("ptt", {})
        elif action == "stop" and self._ptt_open is not None:
            self._ptt_open.set()  # releasing the key ends the utterance

    def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def _begin(
        self,
        source: str,
        data: dict,
        *,
        wake_score: float | None = None,
        wake_audio: Any = None,
    ) -> None:
        if self.state.get() != State.IDLE.value or self.busy:
            return  # a turn or session is already running
        turn_id = new_turn_id()
        trace = Trace(turn_id, source=source)
        trace.mark("wake")
        self.state.set(State.LISTENING, turn_id, reason=source)
        self.bus.emit(
            Event(
                type=EventType.WAKE,
                turn_id=turn_id,
                data={
                    "source": source,
                    "threshold": self.cfg.wakeword.threshold,
                    **data,
                },
            )
        )
        self._task = asyncio.create_task(
            self._listen(
                turn_id,
                source,
                trace=trace,
                wake_score=wake_score,
                wake_audio=wake_audio,
            )
        )

    # --- the sequence ---------------------------------------------------
    async def _listen(
        self,
        turn_id: str,
        source: str,
        *,
        trace: Trace | None = None,
        wake_score: float | None = None,
        wake_audio: Any = None,
    ) -> None:
        q = None
        outcome = "empty"
        trace_outcome = "error"
        handed_off = False
        try:
            preroll = None
            if source == "wake":
                await self.cue.play()  # chime ends first, so cue is never transcribed
                if trace is not None:
                    trace.mark("cue_end")
                wake_q = self.hub.get("wake")
                if wake_q is not None:
                    drain(wake_q)  # and the wake phrase itself is never sent
            elif self.mic is not None:
                preroll = self.mic.preroll()  # push-to-talk keeps the first syllable
            q = self.hub.subscribe("stt")
            result = await self._transcribe(q, preroll, turn_id, source, trace=trace)
            if result.text:
                outcome = "transcript"
                if trace is not None:
                    trace.mark("final_transcript")
                self.bus.emit(
                    Event(
                        type=EventType.FINAL,
                        turn_id=turn_id,
                        data={"text": result.text, "source": "cloud"},
                    )
                )
                # Supervisor moves LISTENING -> THINKING and owns return to IDLE.
                handed_off = bool(
                    self.sup.start_text_turn(result.text, turn_id=turn_id, trace=trace)
                )
            else:
                outcome = "timeout" if result.reason == "no_speech" else "empty"
                trace_outcome = "no_speech" if result.reason == "no_speech" else "error"
                self.bus.emit(
                    error(turn_id, result.reason, "no usable speech", recoverable=True)
                )
        except asyncio.CancelledError:
            trace_outcome = "cancelled"
            self.bus.emit(error(turn_id, "cancelled", recoverable=True))
            raise
        except Exception:
            trace_outcome = "error"
            log.exception("session failed")
            self.bus.emit(error(turn_id, "internal", recoverable=True))
        finally:
            if trace is not None and not handed_off:
                trace.meta["outcome"] = trace_outcome
                trace.mark("turn_end")
                trace.dump(str(self.cfg.state_dir / "trace.jsonl"))
            if source == "wake" and self.wake_logger is not None:
                record = {
                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "turn_id": turn_id,
                    "score": round(float(wake_score or 0.0), 3),
                    "threshold": self.cfg.wakeword.threshold,
                    "stride": (
                        self.wake_stats.stride if self.wake_stats is not None else 1
                    ),
                    "avg_ms": (
                        round(self.wake_stats.avg_ms, 1)
                        if self.wake_stats is not None
                        else 0.0
                    ),
                    "outcome": outcome,
                }
                clip = wake_audio if self.cfg.wakeword.save_clips else None
                self.wake_logger.submit(record, clip)
            if q is not None:
                self.hub.unsubscribe("stt")
            wake_q = self.hub.get("wake")
            if wake_q is not None:
                drain(wake_q)  # drain again before IDLE
            self._ptt_open = None
            if not self.sup.busy:  # a turn only exists when we had text
                self.state.force_idle(turn_id)

    async def _transcribe(
        self, q, preroll, turn_id: str, source: str, *, trace: Trace | None = None
    ):
        def on_partial(text: str) -> None:
            self.bus.emit(
                Event(
                    type=EventType.PARTIAL,
                    turn_id=turn_id,
                    data={"text": text, "source": "cloud"},
                )
            )

        async def _call_stt():
            try:
                return await self.stt.transcribe(q, on_partial, preroll, trace=trace)
            except TypeError:
                return await self.stt.transcribe(q, on_partial, preroll)

        task = asyncio.create_task(_call_stt())
        if source == "ptt" and self._ptt_open is not None:
            waiter = asyncio.create_task(self._ptt_open.wait())
            done, _ = await asyncio.wait(
                {task, waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done and not task.done():
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(task), timeout=self.ptt_grace_s
                    )
                except TimeoutError:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    return SttResult(None, "no_speech")
            waiter.cancel()
        return await task

    async def listen_for_reply(self, turn_id: str) -> str | None:
        """Listen directly for a spoken follow-up to ask_user (no wake word needed)."""
        wake_q = self.hub.get("wake")
        if wake_q is not None:
            drain(wake_q)
        q = self.hub.subscribe("stt")
        try:

            def on_partial(text: str) -> None:
                self.bus.emit(
                    Event(
                        type=EventType.PARTIAL,
                        turn_id=turn_id,
                        data={"text": text, "source": "cloud"},
                    )
                )

            try:
                result = await self.stt.transcribe(
                    q, on_partial, None, no_speech_s=self.cfg.timeouts.follow_up_s
                )
            except TypeError:
                result = await self.stt.transcribe(q, on_partial, None)
            if result.text:
                self.bus.emit(
                    Event(
                        type=EventType.FINAL,
                        turn_id=turn_id,
                        data={"text": result.text, "source": "cloud"},
                    )
                )
                return result.text
            return None
        finally:
            self.hub.unsubscribe("stt")
            wake_q = self.hub.get("wake")
            if wake_q is not None:
                drain(wake_q)
