import asyncio
import contextlib
import logging
import signal
from typing import Any

import aiosqlite
import httpx
import uvicorn
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from ..agent.langchain_backend import LangChainBackend
from ..api import build_app, ensure_loopback, make_token
from ..audio.cue import Cue, generate_cue_wav
from ..audio.hub import FrameHub
from ..audio.mic import MicThread
from ..audio.wake import WakeStats, drain, load_model, wake_consumer
from ..audio.wakelog import WakeLogger
from ..bus import EventBus
from ..config import Config, load_config
from ..eval.agent_backend import make_tools
from ..logging import setup_logging
from ..protocol import Event, EventType, error
from ..session import Session
from ..state import StateMachine
from ..stt.base import SttResult
from ..stt.sarvam import SarvamStt
from ..supervisor import Supervisor

log = logging.getLogger(__name__)

MODEL_HEALTH_RETRY_S = 15.0
MODEL_HEALTH_POLL_S = 60.0
MIC_RETRY_DELAY_S = 2.0
MIC_MAX_RETRIES = 5


class _NoSignalServer(uvicorn.Server):
    """Uvicorn server that leaves SIGTERM/SIGINT handling to the daemon's event loop."""

    def install_signal_handlers(self) -> None:
        return None


class _UnavailableStt:
    """Fallback when Sarvam credentials are missing; keeps typed turns working."""

    async def transcribe(self, frames, on_partial, preroll=None) -> SttResult:
        return SttResult(None, "stt_unavailable")


class MicSupervisor:
    """Owns the active MicThread and restarts it with backoff if audio capture fails."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        hub: FrameHub,
        bus: EventBus,
        device_index: int = -1,
        max_retries: int = MIC_MAX_RETRIES,
        retry_delay_s: float = MIC_RETRY_DELAY_S,
        mic_factory=MicThread,
    ):
        self.loop = loop
        self.hub = hub
        self.bus = bus
        self.device_index = device_index
        self.max_retries = max_retries
        self.retry_delay_s = retry_delay_s
        self._mic_factory = mic_factory
        self._mic: MicThread | None = None
        self._failures = 0
        self._stopped = False
        self._retry_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._stopped:
            return
        self._mic = self._mic_factory(
            self.loop,
            self.hub.publish,
            on_failure=self._on_failure,
            device_index=self.device_index,
        )
        self._mic.start()

    def _on_failure(self, exc: Exception) -> None:
        if self._stopped:
            return
        self._failures += 1
        if self._failures <= self.max_retries:
            log.warning(
                "mic failed (%r); retrying (%d/%d) in %.1fs",
                exc,
                self._failures,
                self.max_retries,
                self.retry_delay_s,
            )
            self.bus.emit(
                error(
                    None,
                    "mic_failed",
                    "Microphone error; reconnecting.",
                    recoverable=True,
                )
            )
            self._retry_task = asyncio.create_task(self._restart_after_delay())
        else:
            log.error("mic failed %d times; giving up", self._failures)
            self.bus.emit(
                Event(
                    type=EventType.HEALTH,
                    data={"component": "mic", "status": "error"},
                )
            )
            self.bus.emit(
                error(
                    None,
                    "mic_failed",
                    "Microphone unavailable.",
                    recoverable=False,
                )
            )

    async def _restart_after_delay(self) -> None:
        await asyncio.sleep(self.retry_delay_s)
        if not self._stopped:
            self.start()

    def preroll(self) -> list[list[int]]:
        return self._mic.preroll() if self._mic is not None else []

    def stop(self) -> None:
        self._stopped = True
        if self._retry_task is not None and not self._retry_task.done():
            self._retry_task.cancel()
        if self._mic is not None:
            self._mic.stop_event.set()
            if self._mic.is_alive():
                self._mic.join(timeout=1.0)


async def check_model_health(cfg: Config, bus: EventBus) -> bool:
    """Check whether the local LLM endpoint responds; emit a health event."""
    url = f"{cfg.llm.base_url.rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("model health check failed: %r", exc)
        bus.emit(
            Event(
                type=EventType.HEALTH,
                data={"component": "llm", "status": "degraded"},
            )
        )
        bus.emit(
            error(
                None,
                "model_unavailable",
                "The local model is not responding.",
                recoverable=True,
            )
        )
        return False
    bus.emit(Event(type=EventType.HEALTH, data={"component": "llm", "status": "ok"}))
    return True


async def _model_health_loop(
    cfg: Config, bus: EventBus, shutdown: asyncio.Event
) -> None:
    while not shutdown.is_set():
        ok = await check_model_health(cfg, bus)
        delay = MODEL_HEALTH_POLL_S if ok else MODEL_HEALTH_RETRY_S
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(shutdown.wait(), timeout=delay)


async def _wake_stats_loop(
    stats: WakeStats, shutdown: asyncio.Event, interval_s: float = 60.0
) -> None:
    while not shutdown.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(shutdown.wait(), timeout=interval_s)
        if shutdown.is_set():
            break
        log.info(
            "wake stats: avg_ms=%.1f stride=%d scored=%d skipped=%d",
            stats.avg_ms,
            stats.stride,
            stats.scored,
            stats.skipped,
            extra={
                "data": {
                    "avg_ms": round(stats.avg_ms, 1),
                    "stride": stats.stride,
                    "scored": stats.scored,
                    "skipped": stats.skipped,
                }
            },
        )


async def recover_pending_threads(
    backend: Any, bus: EventBus, max_passes: int = 3
) -> list[str]:
    """Resume any threads left parked on an unanswered ask_user after a restart."""
    ids = list(await backend.pending_threads())
    for tid in ids:
        bus.emit(
            error(
                tid,
                "recovered_after_restart",
                "Recovered an unanswered question after restart.",
                recoverable=True,
            )
        )
        for _ in range(max_passes):
            if await backend.pending_question(tid) is None:
                break
            async for _ in backend.resume(tid, None):
                pass
    return ids


def _build_stt(cfg: Config, bus: EventBus):
    try:
        stt = SarvamStt(cfg)
    except Exception as exc:  # noqa: BLE001
        log.warning("Sarvam STT disabled at startup: %r", exc)
        bus.emit(
            Event(
                type=EventType.HEALTH,
                data={"component": "stt", "status": "degraded"},
            )
        )
        return _UnavailableStt()
    bus.emit(Event(type=EventType.HEALTH, data={"component": "stt", "status": "ok"}))
    return stt


async def _close_stt(stt: Any) -> None:
    client = getattr(stt, "client", None)
    if client is None:
        return
    for method in ("aclose", "close"):
        fn = getattr(client, method, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
            return


async def main(cfg: Config | None = None) -> None:
    # 1. Config, logging, state dir, loopback check
    cfg = cfg or load_config()
    ensure_loopback(cfg.api.host)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(str(cfg.state_dir / "daemon.jsonl"))
    logging.getLogger("httpx").setLevel(logging.WARNING)

    loop = asyncio.get_running_loop()
    shutdown = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, shutdown.set)

    # 2. Bus, state machine, frame hub
    bus = EventBus()
    state = StateMachine(bus)
    hub = FrameHub()
    wake_q = hub.subscribe("wake")

    # 3. Checkpointer and agent backend
    db_path = cfg.state_dir / "checkpoints.sqlite"
    conn = await aiosqlite.connect(db_path)
    mic_sup: MicSupervisor | None = None
    wake_logger: WakeLogger | None = None
    stt: Any = None
    session: Session | None = None
    supervisor: Supervisor | None = None
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        tools = make_tools([])
        backend = LangChainBackend(cfg, tools, saver)

        # 4. Supervisor, STT, cue, wake logger, session
        wake_stats = WakeStats()
        wake_logger = WakeLogger(cfg.wakeword.log_dir, keep=cfg.wakeword.max_clips)
        wake_logger.start()
        supervisor = Supervisor(
            cfg,
            bus,
            state,
            backend,
            on_before_idle=lambda: drain(wake_q),
        )
        stt = _build_stt(cfg, bus)
        if not cfg.wakeword.cue_wav.exists():
            with contextlib.suppress(OSError):
                generate_cue_wav(cfg.wakeword.cue_wav)
        cue = Cue(cfg.wakeword.cue_wav)
        mic_sup = MicSupervisor(loop, hub, bus, device_index=cfg.device_index)
        session = Session(
            cfg,
            bus,
            state,
            hub,
            mic_sup,
            stt,
            supervisor,
            cue,
            wake_logger=wake_logger,
            wake_stats=wake_stats,
        )
        supervisor._listen_reply = session.listen_for_reply

        # 5. Load wake model (if installed) and start mic thread
        wake_model = None
        if cfg.wakeword.model.exists():
            wake_model = load_model(cfg.wakeword.model)
            bus.emit(
                Event(
                    type=EventType.HEALTH,
                    data={"component": "wakeword", "status": "ok"},
                )
            )
        else:
            log.warning(
                "wakeword model not found at %s; wake-word detection disabled",
                cfg.wakeword.model,
            )
            bus.emit(
                Event(
                    type=EventType.HEALTH,
                    data={"component": "wakeword", "status": "disabled"},
                )
            )
        mic_sup.start()

        # 6. Recover any threads left parked before restart
        recovered = await recover_pending_threads(backend, bus)
        if recovered:
            log.info("recovered %d pending thread(s): %s", len(recovered), recovered)

        # 7. Local API & uvicorn server
        token = make_token(cfg.api.token_file)
        app = build_app(
            cfg,
            bus,
            state,
            supervisor,
            token,
            on_ptt=session.on_ptt,
            on_cancel=session.cancel,
        )
        server = _NoSignalServer(
            uvicorn.Config(
                app, host=cfg.api.host, port=cfg.api.port, log_level="warning"
            )
        )

        async with asyncio.TaskGroup() as tg:
            health_task = tg.create_task(_model_health_loop(cfg, bus, shutdown))
            stats_task = tg.create_task(_wake_stats_loop(wake_stats, shutdown))
            wake_task = (
                tg.create_task(
                    wake_consumer(
                        wake_q,
                        wake_model,
                        state,
                        cfg.wakeword,
                        session.on_wake,
                        wake_stats,
                        on_near_miss=(
                            wake_logger.submit_near_miss
                            if cfg.wakeword.save_clips
                            else None
                        ),
                    )
                )
                if wake_model is not None
                else None
            )

            async def _serve_and_stop() -> None:
                try:
                    await server.serve()
                finally:
                    shutdown.set()

            async def _watch_shutdown() -> None:
                await shutdown.wait()
                server.should_exit = True
                if wake_task is not None:
                    wake_task.cancel()
                health_task.cancel()
                stats_task.cancel()

            tg.create_task(_serve_and_stop())
            tg.create_task(_watch_shutdown())
    finally:
        # 8. Graceful shutdown: cancel active work, stop mic, close DB & STT
        if session is not None:
            session.cancel()
            if session._task is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(session._task, timeout=2.0)
        if supervisor is not None:
            supervisor.cancel()
            if supervisor._task is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(supervisor._task, timeout=2.0)
        if mic_sup is not None:
            mic_sup.stop()
        if wake_logger is not None:
            wake_logger.stop()
        if stt is not None:
            await _close_stt(stt)
        with contextlib.suppress(Exception):
            await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
