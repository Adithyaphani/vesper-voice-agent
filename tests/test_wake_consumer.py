import asyncio
from types import SimpleNamespace

import numpy as np

from vesper.audio.wake import (
    WINDOW_FRAMES,
    _onnx_session_options,
    drain,
    wake_consumer,
)


class FakeModel:  # Dummy wakeword model
    def __init__(self, hot_after: int):
        self.n, self.hot_after = 0, hot_after

    def predict(self, audio: np.ndarray):
        assert audio.dtype == np.int16 and len(audio) == 1280 * WINDOW_FRAMES
        self.n += 1
        return {"hey_vesper": 0.9 if self.n >= self.hot_after else 0.0}


class State:  # Dummy State Machine
    def __init__(self, s="IDLE"):
        self.s = s

    def get(self):
        return self.s


CFG = SimpleNamespace(threshold=0.5, debounce_s=2.0, slow_ms=65, fast_ms=50)


async def run_frames(n, state, model):
    q, hits = asyncio.Queue(), []
    task = asyncio.create_task(
        wake_consumer(q, model, state, CFG, lambda score, _buf: hits.append(score))
    )
    for _ in range(n):
        q.put_nowait(np.zeros(1280, dtype=np.int16))
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    task.cancel()
    return hits


async def test_wake_fires_once_and_debounces():
    hits = await run_frames(WINDOW_FRAMES + 20, State(), FakeModel(hot_after=1))
    assert len(hits) == 1


async def test_no_scoring_unless_idle():
    hits = await run_frames(
        WINDOW_FRAMES + 20, State("THINKING"), FakeModel(hot_after=1)
    )
    assert hits == []


def test_drain_empties_queue():
    q = asyncio.Queue()
    for _ in range(5):
        q.put_nowait(b"x")
    drain(q)
    assert q.empty()


def test_onnx_session_options_disables_all_core_spinning():
    opts = _onnx_session_options()
    assert opts.intra_op_num_threads == 1
    assert opts.inter_op_num_threads == 1
    assert opts.get_session_config_entry("session.intra_op.allow_spinning") == "0"
