import asyncio
import json
import wave
from types import SimpleNamespace

import numpy as np

from scripts.wake_review import format_review
from tests.fakes import FakeBackend
from tests.test_session import FakeCue, FakeMic, FakeStt
from vesper.audio.hub import FrameHub
from vesper.audio.wake import WINDOW_FRAMES, WakeStats, drain, wake_consumer
from vesper.audio.wakelog import WakeLogger
from vesper.bus import EventBus
from vesper.config import Config
from vesper.session import Session
from vesper.state import StateMachine
from vesper.stt.base import SttResult
from vesper.supervisor import Supervisor


def test_wake_logger_writes_jsonl_wav_and_trims_retention(tmp_path):
    logger = WakeLogger(tmp_path, keep=2)
    logger.start()
    audio = np.zeros(32000, dtype=np.int16)
    for i in range(4):
        assert logger.submit(
            {
                "ts": f"2026-12-02T10:00:0{i}+05:30",
                "turn_id": f"t-{i}",
                "score": 0.6 + i * 0.05,
                "threshold": 0.5,
                "stride": 1,
                "avg_ms": 22.5,
                "outcome": "transcript" if i % 2 == 0 else "timeout",
            },
            audio,
        )
    for i in range(3):
        assert logger.submit_near_miss(0.35 + i * 0.03, audio)
    logger.stop()

    lines = (tmp_path / "wake.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    first = json.loads(lines[0])
    assert first["turn_id"] == "t-0" and first["clip"].startswith("wake/")

    wake_clips = sorted((tmp_path / "wake").glob("*.wav"))
    near_clips = sorted((tmp_path / "near_miss").glob("*.wav"))
    assert len(wake_clips) == 2  # trimmed to keep=2
    assert len(near_clips) == 2

    with wave.open(str(wake_clips[0]), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 32000

    summary = format_review(tmp_path)
    assert "Total wakes: 4" in summary
    assert "timeout" in summary and "transcript" in summary
    assert "Near-miss clips: 2" in summary


def test_wake_logger_drops_when_queue_is_full(tmp_path):
    # Do not start the thread so queue stays full.
    logger = WakeLogger(tmp_path, maxsize=2)
    audio = np.zeros(1280, dtype=np.int16)
    assert logger.submit({"score": 0.7, "outcome": "timeout"}, audio) is True
    assert logger.submit_near_miss(0.4, audio) is True
    assert logger.submit({"score": 0.8, "outcome": "timeout"}, audio) is False
    assert logger.submit_near_miss(0.45, audio) is False
    assert logger.dropped == 2


async def test_wake_consumer_emits_rate_limited_near_misses_and_wake_audio():
    class ScriptedWakeModel:
        def __init__(self, scores: list[float]):
            self.scores = scores
            self.idx = 0

        def predict(self, audio: np.ndarray):
            val = self.scores[min(self.idx, len(self.scores) - 1)]
            self.idx += 1
            return {"hey_vesper": val}

    class IdleState:
        def get(self):
            return "IDLE"

    cfg = SimpleNamespace(
        threshold=0.5,
        debounce_s=2.0,
        slow_ms=65.0,
        fast_ms=50.0,
        near_miss_threshold=0.3,
        near_miss_interval_s=10.0,
    )
    q: asyncio.Queue = asyncio.Queue()
    wakes: list[tuple[float, int]] = []
    near_misses: list[tuple[float, int]] = []
    model = ScriptedWakeModel([0.1, 0.38, 0.44, 0.42, 0.81])

    task = asyncio.create_task(
        wake_consumer(
            q,
            model,
            IdleState(),
            cfg,
            lambda s, buf: wakes.append((s, len(buf))),
            on_near_miss=lambda s, buf: near_misses.append((s, len(buf))),
        )
    )
    for _ in range(WINDOW_FRAMES + 4):
        q.put_nowait(np.zeros(1280, dtype=np.int16))
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)
    task.cancel()

    assert len(near_misses) == 1  # 0.38 captured; 0.44 & 0.42 rate-limited within 10 s
    assert near_misses[0] == (0.38, 1280 * WINDOW_FRAMES)
    assert len(wakes) == 1
    assert wakes[0] == (0.81, 1280 * WINDOW_FRAMES)


async def test_session_submits_wake_outcomes_to_logger(tmp_path):
    cfg = Config(state_dir=tmp_path)
    cfg.wakeword.log_dir = tmp_path / "wake_logs"
    cfg.wakeword.save_clips = True
    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    wake_q = hub.subscribe("wake")
    stats = WakeStats()
    stats.avg_ms = 24.3
    logger = WakeLogger(cfg.wakeword.log_dir, keep=10)
    logger.start()

    try:
        sup = Supervisor(
            cfg, bus, sm, FakeBackend("answer"), on_before_idle=lambda: drain(wake_q)
        )
        # 1. Transcript outcome
        s1 = Session(
            cfg,
            bus,
            sm,
            hub,
            FakeMic(),
            FakeStt(SttResult("hello", "final")),
            sup,
            FakeCue(),
            wake_logger=logger,
            wake_stats=stats,
        )
        s1.on_wake(0.82, np.zeros(32000, dtype=np.int16))
        await asyncio.wait_for(s1._task, 5)
        await asyncio.wait_for(sup._task, 5)

        # 2. Timeout (false wake) outcome
        s2 = Session(
            cfg,
            bus,
            sm,
            hub,
            FakeMic(),
            FakeStt(SttResult(None, "no_speech")),
            sup,
            FakeCue(),
            wake_logger=logger,
            wake_stats=stats,
        )
        s2.on_wake(0.55, np.zeros(32000, dtype=np.int16))
        await asyncio.wait_for(s2._task, 5)
    finally:
        logger.stop()

    rows = [
        json.loads(line)
        for line in (cfg.wakeword.log_dir / "wake.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [r["outcome"] for r in rows] == ["transcript", "timeout"]
    assert rows[0]["score"] == 0.82 and rows[0]["avg_ms"] == 24.3
    assert rows[0]["clip"].startswith("wake/")
    assert rows[1]["score"] == 0.55 and rows[1]["clip"].startswith("wake/")
