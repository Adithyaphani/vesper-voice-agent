"""Async scheduler JobRunner task for reminders and timers (Phase 2 Guide §8.4)."""

import asyncio
import contextlib
import logging
import shutil
from collections.abc import Awaitable, Callable
from datetime import datetime

from ..bus import EventBus
from ..config import SchedulerConfig
from ..handlers.proc import Runner, run_cmd
from ..protocol import reminder_fired
from .store import Job, JobStore

log = logging.getLogger(__name__)

NotifyFn = Callable[[Job, bool], Awaitable[None]]


async def default_notify_send(
    job: Job, late: bool, *, runner: Runner = run_cmd
) -> None:
    """Send a critical desktop notification via `notify-send` if installed."""
    if shutil.which("notify-send") is None:
        return
    title = (
        "Vesper Timer"
        if job.kind == "timer"
        else ("Vesper Reminder (late)" if late else "Vesper Reminder")
    )
    await runner("notify-send", "-u", "critical", title, job.text, timeout=5.0)


class JobRunner:
    """Sleeps until the earliest due job or repeat, claims atomically, and delivers."""

    def __init__(
        self,
        store: JobStore,
        bus: EventBus,
        cfg: SchedulerConfig | None = None,
        *,
        notifier: NotifyFn | None = None,
        runner: Runner = run_cmd,
    ) -> None:
        self.store = store
        self.bus = bus
        self.cfg = cfg or SchedulerConfig()
        self._notifier = notifier
        self._runner = runner
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    async def deliver(
        self, job: Job, *, late: bool | None = None, now_utc: datetime | None = None
    ) -> None:
        now_dt = now_utc or self.store.now_utc()
        is_late = (
            late
            if late is not None
            else (now_dt - job.due_at_utc).total_seconds() > 60.0
        )
        self.bus.emit(reminder_fired(job.id, job.text, late=is_late))
        try:
            if self._notifier is not None:
                await self._notifier(job, is_late)
            else:
                await default_notify_send(job, is_late, runner=self._runner)
        except Exception:
            log.exception(
                "reminder notification failed", extra={"data": {"job_id": job.id}}
            )
        await self.store.mark_awaiting_ack(job.id, now_dt)

    async def reconcile(self, now_utc: datetime | None = None) -> int:
        """Reconcile interrupted / overdue jobs on daemon startup. Returns delivered count."""
        now_dt = now_utc or self.store.now_utc()
        items = await self.store.reconcile(
            now_dt,
            grace_s=self.cfg.grace_s,
            repeat_max=self.cfg.repeat_max,
        )
        for job, late in items:
            await self.deliver(job, late=late, now_utc=now_dt)
        return len(items)

    async def tick(self, now_utc: datetime | None = None) -> int:
        """Run one due-job + repeat pass (useful for deterministic unit tests)."""
        now_dt = now_utc or self.store.now_utc()
        delivered = 0
        for job in await self.store.claim_due(now_dt):
            await self.deliver(job, now_utc=now_dt)
            delivered += 1
        for job in await self.store.check_repeats(
            now_dt, repeat_s=self.cfg.repeat_s, repeat_max=self.cfg.repeat_max
        ):
            await self.deliver(job, now_utc=now_dt)
            delivered += 1
        return delivered

    async def loop(self, shutdown: asyncio.Event) -> None:
        """Long-running daemon task joining `daemon/__main__.py`'s TaskGroup."""
        await self.reconcile()
        while not shutdown.is_set():
            due = await self.store.next_due_utc(repeat_s=self.cfg.repeat_s)
            timeout: float | None = None
            if due is not None:
                timeout = max(0.0, (due - self.store.now_utc()).total_seconds())
            wake_task = asyncio.create_task(self._wake.wait())
            stop_task = asyncio.create_task(shutdown.wait())
            try:
                await asyncio.wait(
                    {wake_task, stop_task},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (wake_task, stop_task):
                    if not t.done():
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await t
            if shutdown.is_set():
                break
            self._wake.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
