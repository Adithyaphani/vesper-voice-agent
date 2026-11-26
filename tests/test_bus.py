import asyncio
from vesper.bus import EventBus
from vesper.protocol import Event, EventType


def ev():
    return Event(type=EventType.STATE, data={"status": "IDLE"})


def test_sequence_and_backlog():
    bus = EventBus()
    for _ in range(3):
        bus.emit(ev())
    q, backlog = bus.subscribe(since=1)
    assert [e.seq for e in backlog] == [2, 3]


async def test_slow_subscriber_is_dropped_not_blocking():
    bus = EventBus()
    q, _ = bus.subscribe(maxsize=2)
    for _ in range(5):
        bus.emit(ev())
    assert q not in bus._subs
