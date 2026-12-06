"""Background IndexRefresher task (Phase 2 Guide §4.5)."""

import asyncio
import contextlib
import logging
import time

from ..bus import EventBus
from ..protocol import Event, EventType
from .store import EntityStore

log = logging.getLogger(__name__)


class IndexRefresher:
    """Refreshes apps every 15 min and files/music incrementally without blocking wake scoring."""

    def __init__(
        self,
        store: EntityStore,
        bus: EventBus,
        *,
        startup_delay_s: float = 10.0,
        app_interval_s: float = 900.0,
        file_interval_s: float = 300.0,
    ):
        self.store = store
        self.bus = bus
        self.startup_delay_s = startup_delay_s
        self.app_interval_s = app_interval_s
        self.file_interval_s = file_interval_s
        self._last_app_refresh = 0.0
        self._last_file_refresh = 0.0

    async def refresh_once(
        self, *, include_apps: bool = True, full: bool = False
    ) -> bool:
        """Run one safe refresh cycle. Returns True if all refreshed indexes succeeded."""
        ok = True
        steps: list[tuple[str, object]] = [
            ("recents", self.store.recents.refresh),
            ("files", self.store.files.refresh),
            ("music", self.store.music.refresh),
        ]
        if include_apps:
            steps.append(("apps", self.store.apps.refresh))
            steps.append(("bookmarks", self.store.bookmarks.refresh))

        for name, fn in steps:
            try:
                await fn(full=full)  # type: ignore[operator]
            except asyncio.CancelledError:
                raise
            except Exception:
                ok = False
                log.exception(
                    "index refresh failed for %s; serving previous data", name
                )
                self.bus.emit(
                    Event(
                        type=EventType.HEALTH,
                        data={
                            "component": "index",
                            "status": "degraded",
                            "index": name,
                        },
                    )
                )

        now = time.monotonic()
        self._last_file_refresh = now
        if include_apps:
            self._last_app_refresh = now
        if ok:
            self.bus.emit(
                Event(
                    type=EventType.HEALTH,
                    data={"component": "index", "status": "ok"},
                )
            )
        return ok

    async def loop(self, shutdown: asyncio.Event) -> None:
        """Daemon background loop: waits startup_delay_s, then refreshes on schedule."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(shutdown.wait(), timeout=self.startup_delay_s)
        if shutdown.is_set():
            return

        await self.refresh_once(include_apps=True, full=False)

        tick_s = max(1.0, min(self.file_interval_s, self.app_interval_s))
        while not shutdown.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(shutdown.wait(), timeout=tick_s)
            if shutdown.is_set():
                break
            now = time.monotonic()
            need_apps = (now - self._last_app_refresh) >= self.app_interval_s
            need_files = (now - self._last_file_refresh) >= self.file_interval_s
            if need_apps or need_files:
                await self.refresh_once(include_apps=need_apps, full=False)
