import asyncio
import collections
import contextlib
import logging
import threading
from collections.abc import Callable

from pvrecorder import PvRecorder

log = logging.getLogger(__name__)


class MicThread(threading.Thread):
    """Reads 80ms frames forever. Never blocks on the queue; never stops until shutdown."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue,
        on_failure: Callable,
        device_index=-1,
        frame_length=1280,
        preroll_frames=13,
    ):
        """Initialize the MicThread the runs uninterrupted in a separate thread.

        Args:
            loop (asyncio.AbstractEventLoop): The loop to execute the thread
            queue (asyncio.Queue): Threadsafe Async Queue
            on_failure (Callable): A function to callback incase of an exception, so that the daemon can receive the failure event and restart
            device_index (int, optional): The microphone device index to connect to. Defaults to -1.
            frame_length (int, optional): Number of audio samples in each frame. Defaults to 1280.
            preroll_frames (int, optional): Number of preroll frames (essentially determines how much audio is passed to the wakeword detector). Defaults to 13.
        """
        super().__init__(daemon=True, name="mic")
        self.loop, self.queue, self.on_failure = loop, queue, on_failure
        self.ring: collections.deque[list[int]] = collections.deque(
            maxlen=preroll_frames
        )  # about 1 s, for push-to-talk only
        self.device_index, self.frame_length = device_index, frame_length
        self.stop_event = threading.Event()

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
                self.loop.call_soon_threadsafe(self._put, frame)
        except Exception as exc:  # device unplugged, driver error
            log.exception("mic failed")
            self.loop.call_soon_threadsafe(self.on_failure, exc)
        finally:
            if rec is not None:
                with contextlib.suppress(Exception):
                    rec.stop()
                    rec.delete()

    def _put(self, frame):
        if self.queue.full():
            self.queue.get_nowait()  # drop the oldest
        self.queue.put_nowait(frame)

    def preroll(self) -> list:
        return list(self.ring)
