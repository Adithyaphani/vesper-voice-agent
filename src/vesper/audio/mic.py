import asyncio
import collections
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from pvrecorder import PvRecorder

log = logging.getLogger(__name__)


class MicThread(threading.Thread):
    """Reads 80ms frames forever. Never blocks on the queue; never stops until shutdown."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        sink: Callable[[list[int]], Any] | asyncio.Queue[Any],
        on_failure: Callable[[Exception], Any],
        device_index: int = -1,
        frame_length: int = 1280,
        preroll_frames: int = 13,
    ):
        """Initialize the MicThread that runs uninterrupted in a separate thread.

        Args:
            loop: The daemon's asyncio event loop.
            sink: Either a callback (such as FrameHub.publish) or a bounded asyncio.Queue.
            on_failure: Callback invoked on the event loop if audio capture fails.
            device_index: PvRecorder device index (-1 = system default).
            frame_length: Samples per frame (1280 = 80 ms at 16 kHz).
            preroll_frames: Number of frames retained for push-to-talk pre-roll (~1 s).
        """
        super().__init__(daemon=True, name="mic")
        self.loop = loop
        self.on_failure = on_failure
        if isinstance(sink, asyncio.Queue):
            self.queue: asyncio.Queue[Any] | None = sink
            self._sink: Callable[[list[int]], Any] = self._put
        else:
            self.queue = None
            self._sink = sink
        self.ring: collections.deque[list[int]] = collections.deque(
            maxlen=preroll_frames
        )  # about 1 s, for push-to-talk only
        self.device_index, self.frame_length = device_index, frame_length
        self.stop_event = threading.Event()
        self._last_drop_warn = 0.0
        self._dropped = 0

    def run(self):
        rec = None
        try:
            rec = PvRecorder(
                frame_length=self.frame_length, device_index=self.device_index
            )
            rec.start()
            while not self.stop_event.is_set():
                frame = rec.read()  # blocks until a frame is ready
                self.ring.append(frame)
                self.loop.call_soon_threadsafe(self._sink, frame)
        except Exception as exc:  # device unplugged, driver error
            log.exception("mic failed")
            self.loop.call_soon_threadsafe(self.on_failure, exc)
        finally:
            if rec is not None:
                with contextlib.suppress(Exception):
                    rec.stop()
                    rec.delete()

    def _put(self, frame):
        assert self.queue is not None
        if self.queue.full():
            self.queue.get_nowait()  # drop the oldest
            self._dropped += 1
            now = time.monotonic()
            if now - self._last_drop_warn >= 5.0:
                self._last_drop_warn = now
                log.warning("mic queue full; dropped %d frame(s)", self._dropped)
                self._dropped = 0
        self.queue.put_nowait(frame)

    def preroll(self) -> list[list[int]]:
        return list(self.ring)
