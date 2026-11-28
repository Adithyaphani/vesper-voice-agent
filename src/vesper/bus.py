import asyncio
import collections

from .protocol import Event


class EventBus:
    def __init__(self, history: int = 500):
        self._seq = 0
        self._history: collections.deque[Event] = collections.deque(maxlen=history)
        self._subs: set[asyncio.Queue[Event]] = set()

    def emit(self, event: Event) -> Event:
        self._seq += 1
        event.seq = self._seq
        self._history.append(event)
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:  # a slow client must never block the daemon
                self._subs.discard(q)  # drop it; it can reconnect with `since`
        return event

    def subscribe(self, since: int | None = None, maxsize: int = 1000):
        """Returns (queue, backlog). Backlog is every retained event after `since`."""
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)
        backlog = [e for e in self._history if since is not None and e.seq > since]
        self._subs.add(q)
        return q, backlog

    def unsubscribe(self, q: asyncio.Queue[Event]) -> None:
        self._subs.discard(q)

    @property
    def last_seq(self) -> int:
        return self._seq
