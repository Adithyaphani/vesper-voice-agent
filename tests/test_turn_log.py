"""Unit tests for Part A measurement logging (`src/vesper/turn_log.py` & `scripts/summarize_turns.py`)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import numpy as np
import pytest

from scripts.summarize_turns import intent_group, load_records, render_report
from vesper.bus import EventBus
from vesper.config import Config
from vesper.handlers.ctx import HandlerContext
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.prompts import Prompts
from vesper.router.intents import IntentDef, validate_intents
from vesper.router.slots import Ambiguous, Resolved, Unresolved, default_slot_registry
from vesper.router.tier1 import Tier1Router
from vesper.state import StateMachine
from vesper.stt.base import SttResult
from vesper.stt.hybrid import HybridStt
from vesper.stt.local import WordConfidence, evaluate_local_result
from vesper.stt.sarvam import FRAME_SAMPLES
from vesper.stt.vad import EnergyVad
from vesper.trace import Trace
from vesper.turn_log import TurnLogger, build_turn_record, map_miss_reason


def test_build_turn_record_shape_relative_times_and_no_audio_or_embeddings():
    trace = Trace("turn-123", source="wake")
    trace.marks.update(
        {
            "wake": 0,
            "cue_end": 270,
            "speech_start": 900,
            "speech_end": 2000,
            "local_final": 2008,
            "replay_start": 2010,
            "cloud_final": 2410,
            "route_start": 2411,
            "route_end": 2412,
            "semantic_start": 2412,
            "semantic_end": 2417,
            "first_handler_start": 2418,
            "action_done": 2445,
            "answer": 2446,
            "turn_end": 2447,
        }
    )
    trace.meta.update(
        {
            "path": "cloud_replay",
            "intent": "volume.up",
            "route_tier": 2,
            "handler_id": "volume.up",
            "vad_hangover_ms": 300.0,
            "local_miss": {
                "reason": "low_confidence",
                "min_word_conf": 0.42,
                "lowest_word": "louder",
                "vosk_text": "louder",
                "partial_text": "louder",
            },
            "tier2": {
                "best_intent": "volume.up",
                "best_score": 0.9123,
                "second_intent": "volume.down",
                "second_score": 0.8011,
                "margin": 0.1112,
                "action": "accept",
                "selected": "volume.up",
            },
        }
    )

    rec = build_turn_record(trace, utterance_final="make it louder")
    assert rec["turn_id"] == "turn-123"
    assert rec["utterance_final"] == "make it louder"
    assert rec["path"] == "cloud_replay"
    assert rec["intent"] == "volume.up"
    assert rec["tier"] == 2
    assert rec["handler_id"] == "volume.up"
    assert rec["vad_hangover_ms"] == 300.0
    assert rec["times_ms"] == {
        "local_final": 8,
        "replay_start": 10,
        "cloud_final": 410,
        "routed": 417,
        "first_handler_start": 418,
        "action_done": 445,
    }
    assert rec["local_miss"] == {
        "reason": "low_conf",
        "min_word_conf": 0.42,
        "lowest_word": "louder",
        "vosk_text": "louder",
        "partial_text": "louder",
    }
    assert rec["tier2"]["best_intent"] == "volume.up"
    assert rec["tier2"]["second_intent"] == "volume.down"
    assert rec["tier2"]["margin"] == 0.1112
    assert rec["tier2"]["selected"] == "volume.up"
    assert "agent" not in rec
    # Ensure no raw audio or embeddings ever appear
    blob = json.dumps(rec)
    assert "audio" not in blob and "embedding" not in blob


def test_build_turn_record_tier3_agent_excludes_prompt_wait():
    trace = Trace("turn-agent", source="wake")
    trace.marks.update(
        {
            "speech_end": 1000,
            "agent_start": 1200,
            "await_start": 1800,
            "await_end": 6800,  # 5000 ms human reply wait
            "first_token": 7400,
            "answer": 8000,
            "turn_end": 8010,
        }
    )
    trace.meta.update(
        {
            "path": "cloud_stream",
            "route_tier": 3,
            "asked": True,
            "agent_num_tools": 42,
            "prompt_tokens": 3150,
            "vad_hangover_ms": 0.0,
        }
    )
    rec = build_turn_record(trace, utterance_final="set a reminder")
    assert rec["tier"] == 3
    assert rec["agent"] == {
        "ttft_ms": 1200,  # (7400 - 1200) - 5000
        "agent_total_ms": 1810,  # (8010 - 1200) - 5000
        "num_tools": 42,
        "prompt_tokens": 3150,
        "completion_tokens": None,
    }


def test_turn_logger_is_non_blocking_and_writes_jsonl(tmp_path: Path):
    out = tmp_path / "logs" / "turns.jsonl"
    logger = TurnLogger(out, maxsize=64)
    try:
        t0 = time.perf_counter()
        for i in range(25):
            assert logger.log({"turn_id": f"t-{i}", "path": "local_vosk"}) is True
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 50.0  # non-blocking queue puts
        logger.flush()
    finally:
        logger.close()

    assert logger.log({"turn_id": "after-close"}) is False
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 25
    assert json.loads(lines[0])["turn_id"] == "t-0"
    assert json.loads(lines[-1])["turn_id"] == "t-24"


@pytest.mark.parametrize(
    ("raw_reason", "expected"),
    [
        ("unk", "unk"),
        ("low_confidence", "low_conf"),
        ("no_tier1_match", "no_tier1_match"),
        ("ambiguous_slot", "ambiguous_slot"),
        ("empty", "empty"),
    ],
)
def test_map_miss_reason(raw_reason: str, expected: str):
    assert map_miss_reason(raw_reason) == expected


async def test_local_miss_reasons_mapped_including_ambiguous_slot():
    # 1. empty
    d_empty = await evaluate_local_result("", [], confidence_floor=0.7)
    assert d_empty.reason == "empty"

    # 2. unk
    d_unk = await evaluate_local_result(
        "open [unk]",
        [WordConfidence("open", 0.95), WordConfidence("[unk]", 0.4)],
        confidence_floor=0.7,
    )
    assert d_unk.reason == "unk" and d_unk.lowest_word == "[unk]"

    # 3. low_confidence -> mapped to low_conf
    d_low = await evaluate_local_result(
        "volume up",
        [WordConfidence("volume", 0.92), WordConfidence("up", 0.51)],
        confidence_floor=0.7,
    )
    assert d_low.reason == "low_confidence"
    assert map_miss_reason(d_low.reason) == "low_conf"
    assert d_low.min_conf == pytest.approx(0.51)
    assert d_low.lowest_word == "up"

    # 4. ambiguous_slot & no_tier1_match via Tier1Router.check_resolved
    async def _ok(_ctx: HandlerContext, **_kw) -> Result:
        return Result(ok=True, summary="ok")

    reg = Registry()
    reg.register(Handler(id="app.open", risk="safe", read_only=True, run=_ok))
    sreg = default_slot_registry()

    def _resolve_app(raw: str, _spec):
        if raw == "firefox":
            return Resolved("app:firefox")
        if raw == "browser":
            return Ambiguous(
                [{"n": 1, "id": "a", "label": "A"}, {"n": 2, "id": "b", "label": "B"}],
                prompt_text="Which app?",
            )
        return Unresolved("missing")

    sreg.register("app", _resolve_app)
    intents = validate_intents(
        [
            IntentDef(
                id="app.open",
                handler="app.open",
                risk="safe",
                examples=["open {app_id}", "launch {app_id}", "start {app_id}"],
                slots={"app_id": {"type": "app"}},
            )
        ],
        reg,
        sreg,
    )
    bus = EventBus()
    router = Tier1Router(intents, sreg, Prompts(bus, StateMachine(bus)), bus)

    d_amb = await evaluate_local_result(
        "open browser",
        [WordConfidence("open", 0.95), WordConfidence("browser", 0.88)],
        confidence_floor=0.7,
        tier1_matches=router.check_resolved,
    )
    assert d_amb.reason == "ambiguous_slot" and d_amb.lowest_word == "browser"

    d_nomatch = await evaluate_local_result(
        "open nonexistent",
        [WordConfidence("open", 0.95), WordConfidence("nonexistent", 0.85)],
        confidence_floor=0.7,
        tier1_matches=router.check_resolved,
    )
    assert d_nomatch.reason == "no_tier1_match"


async def test_hybrid_stt_records_local_miss_and_path_on_trace():
    class _FakeLocal:
        def start_session(self):
            class _S:
                def accept_pcm(self, _pcm: bytes) -> str:
                    return "open something"

                def finalize(self):
                    return "open something", [
                        WordConfidence("open", 0.91),
                        WordConfidence("something", 0.45),
                    ]

            return _S()

    class _FakeOpen:
        async def transcribe_pcm(self, _pcm: bytes) -> SttResult:
            return SttResult("open firefox", "final", source="offline")

    t = np.arange(FRAME_SAMPLES, dtype=np.float32) / 16000.0
    tone = (8000 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.int16).tobytes()
    silence = bytes(FRAME_SAMPLES * 2)
    q: asyncio.Queue[bytes] = asyncio.Queue()
    for f in [tone, tone, tone, silence, silence, silence, silence]:
        q.put_nowait(f)

    trace = Trace("t-hyb", source="wake")
    hybrid = HybridStt(
        Config(),
        vad=EnergyVad(hangover_ms=240.0),
        local=_FakeLocal(),
        cloud=None,
        open_local=_FakeOpen(),
        tier1_matches=lambda _t: True,
    )
    res = await hybrid.transcribe(q, lambda *_a, **_kw: None, trace=trace)
    assert res == SttResult("open firefox", "final", source="offline")
    assert trace.meta["path"] == "offline_whisper"
    assert trace.meta["vad_hangover_ms"] == 240.0
    assert trace.meta["local_miss"]["reason"] == "low_confidence"
    assert trace.meta["local_miss"]["lowest_word"] == "something"
    assert trace.meta["local_miss"]["partial_text"] == "open something"


def test_summarize_turns_script_renders_tables(tmp_path: Path):
    p = tmp_path / "turns.jsonl"
    sample = [
        {
            "turn_id": "t1",
            "ts": "2026-12-17T20:00:01+05:30",
            "utterance_final": "volume up",
            "path": "local_vosk",
            "intent": "volume.up",
            "tier": 1,
            "handler_id": "volume.up",
            "times_ms": {"routed": 5, "action_done": 25},
            "vad_hangover_ms": 300.0,
        },
        {
            "turn_id": "t2",
            "ts": "2026-12-17T20:00:10+05:30",
            "utterance_final": "find budget",
            "path": "cloud_replay",
            "intent": "files.search",
            "tier": 1,
            "handler_id": "files.search",
            "times_ms": {"routed": 410, "action_done": 430},
            "vad_hangover_ms": 300.0,
            "local_miss": {
                "reason": "low_conf",
                "min_word_conf": 0.52,
                "lowest_word": "budget",
                "vosk_text": "find budget",
                "partial_text": "find",
            },
        },
        {
            "turn_id": "t3",
            "ts": "2026-12-17T20:00:20+05:30",
            "utterance_final": "explain systemd",
            "path": "cloud_stream",
            "intent": None,
            "tier": 3,
            "handler_id": None,
            "times_ms": {"routed": 350, "action_done": 1800},
            "vad_hangover_ms": 0.0,
            "agent": {
                "ttft_ms": 900,
                "agent_total_ms": 1450,
                "num_tools": 45,
                "prompt_tokens": 3200,
            },
        },
    ]
    p.write_text("\n".join(json.dumps(r) for r in sample) + "\n", encoding="utf-8")

    rows = load_records(p)
    assert len(rows) == 3
    assert intent_group(rows[0]) == "system"
    assert intent_group(rows[1]) == "files"
    assert intent_group(rows[2]) == "agent"

    md = render_report(rows, path=p)
    assert "stayed_local=1/3 (33.3%)" in md
    assert "`local_vosk`" in md
    assert "`cloud_replay`" in md
    assert "`low_conf`" in md
    assert "`budget`" in md
    assert "Tier-3 Agent Summary" in md


async def test_supervisor_logs_wake_turn_when_source_only_on_trace(tmp_path: Path):
    from vesper.protocol import Event, EventType
    from vesper.supervisor import Supervisor

    class _SimpleBackend:
        async def run(self, _tid, _text, **_kw):
            yield Event(type=EventType.ANSWER, data={"text": "ok"})

    out = tmp_path / "logs" / "turns.jsonl"
    tlog = TurnLogger(out)
    try:
        cfg = Config(state_dir=tmp_path)
        bus = EventBus()
        sm = StateMachine(bus)
        sup = Supervisor(cfg, bus, sm, _SimpleBackend(), turn_logger=tlog)
        # Matches Session._listen(): trace carries source="wake" while start_text_turn uses default source="typed"
        trace = Trace("wake-1", source="wake")
        trace.mark("speech_end")
        trace.meta["path"] = "local_vosk"
        assert sup.start_text_turn("what time is it", turn_id="wake-1", trace=trace)
        await sup.wait_current_turn()
        tlog.flush()
    finally:
        tlog.close()

    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["turn_id"] == "wake-1"
    assert rec["utterance_final"] == "what time is it"
    assert rec["path"] == "local_vosk"
