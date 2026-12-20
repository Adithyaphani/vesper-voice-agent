"""Tests for trace metadata tagging, duration math, and latency_baseline.py reporting."""

import asyncio
import json

from scripts.latency_baseline import (
    compute_durations,
    filter_records,
    load_records,
    render_report,
    slowest_turns,
)
from tests.fakes import FakeBackend
from vesper.bus import EventBus
from vesper.config import Config
from vesper.protocol import Event, EventType
from vesper.state import StateMachine
from vesper.supervisor import Supervisor


def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_duration_math_voice_typed_no_token_and_await_subtraction(tmp_path):
    trace_file = tmp_path / "trace.jsonl"
    rows = [
        # Voice wake turn with tool
        {
            "turn_id": "v1",
            "ts": "2026-12-03T18:00:00+05:30",
            "meta": {
                "source": "wake",
                "tools": ["get_time"],
                "asked": False,
                "outcome": "answer",
            },
            "wake": 0,
            "cue_end": 280,
            "ws_open": 350,
            "speech_start": 1850,
            "speech_end": 3350,
            "final_transcript": 3470,
            "agent_start": 3480,
            "first_token": 4480,
            "answer": 4680,
            "turn_end": 4695,
        },
        # Voice PTT turn (no cue_end)
        {
            "turn_id": "p1",
            "ts": "2026-12-03T18:01:00+05:30",
            "meta": {
                "source": "ptt",
                "tools": [],
                "asked": False,
                "outcome": "answer",
            },
            "wake": 0,
            "ws_open": 90,
            "speech_start": 200,
            "speech_end": 1200,
            "final_transcript": 1310,
            "agent_start": 1315,
            "first_token": 1715,
            "answer": 1815,
            "turn_end": 1825,
        },
        # Typed turn with no token events (ttft falls back to answer - agent_start)
        {
            "turn_id": "t_notok",
            "ts": "2026-12-03T18:02:00+05:30",
            "meta": {
                "source": "typed",
                "tools": [],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "answer": 650,
            "turn_end": 660,
        },
        # Asked turn: 6000 ms human reply wait must be subtracted from agent_total
        {
            "turn_id": "ask1",
            "ts": "2026-12-03T18:03:00+05:30",
            "meta": {
                "source": "typed",
                "tools": ["set_reminder"],
                "asked": True,
                "outcome": "answer",
            },
            "agent_start": 0,
            "await_start": 800,
            "await_end": 6800,
            "first_token": 7500,
            "answer": 7700,
            "turn_end": 7720,
        },
    ]
    _write_jsonl(trace_file, rows)
    loaded = load_records(trace_file)
    by_id = {r["turn_id"]: compute_durations(r) for r in loaded}

    assert by_id["v1"] == {
        "cue": 280,
        "ws_open": 70,
        "stt_finalize": 120,
        "handoff": 10,
        "wait_to_speak": 1500,
        "speech_len": 1500,
        "ttft": 1000,
        "stream": 200,
        "wrap_up": 15,
        "agent_total": 1215,
        "agent_total_raw": 1215,
    }
    assert by_id["p1"]["cue"] is None
    assert by_id["p1"]["ws_open"] == 90
    assert by_id["p1"]["agent_total"] == 510

    assert by_id["t_notok"]["ttft"] == 650
    assert by_id["t_notok"]["stream"] is None
    assert by_id["t_notok"]["wrap_up"] == 10
    assert by_id["t_notok"]["agent_total"] == 660

    assert by_id["ask1"]["reply_wait"] == 6000
    assert by_id["ask1"]["ttft"] == 1500  # 7500 - 0 - 6000
    assert by_id["ask1"]["stream"] == 200
    assert by_id["ask1"]["wrap_up"] == 20
    assert by_id["ask1"]["agent_total"] == 1720  # 7720 - 0 - 6000


def test_filtering_since_grouping_and_slowest_turns(tmp_path):
    trace_file = tmp_path / "trace.jsonl"
    rows = [
        # Before --since cutoff (excluded by --since)
        {
            "turn_id": "old1",
            "ts": "2026-12-03T17:00:00+05:30",
            "meta": {
                "source": "typed",
                "tools": [],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "first_token": 100,
            "answer": 200,
            "turn_end": 210,
        },
        # Eval turn (excluded by default)
        {
            "turn_id": "eval1",
            "ts": "2026-12-03T18:05:00+05:30",
            "meta": {
                "source": "eval",
                "tools": [],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "first_token": 5000,
            "answer": 5100,
            "turn_end": 5200,
        },
        # Error / no_speech / cancelled turns (excluded by default)
        {
            "turn_id": "err1",
            "ts": "2026-12-03T18:06:00+05:30",
            "meta": {
                "source": "typed",
                "tools": [],
                "asked": False,
                "outcome": "error",
            },
            "agent_start": 0,
            "turn_end": 9000,
        },
        {
            "turn_id": "ns1",
            "ts": "2026-12-03T18:06:10+05:30",
            "meta": {
                "source": "wake",
                "tools": [],
                "asked": False,
                "outcome": "no_speech",
            },
            "wake": 0,
            "turn_end": 8000,
        },
        {
            "turn_id": "can1",
            "ts": "2026-12-03T18:06:20+05:30",
            "meta": {
                "source": "typed",
                "tools": [],
                "asked": False,
                "outcome": "cancelled",
            },
            "agent_start": 0,
            "turn_end": 4000,
        },
        # 6 real answer turns across voice/typed/tool/no-tool/asked
        {
            "turn_id": "real1",
            "ts": "2026-12-03T18:10:00+05:30",
            "meta": {
                "source": "wake",
                "tools": ["get_time"],
                "asked": False,
                "outcome": "answer",
            },
            "wake": 0,
            "cue_end": 250,
            "ws_open": 310,
            "speech_start": 1000,
            "speech_end": 2000,
            "final_transcript": 2100,
            "agent_start": 2105,
            "first_token": 3105,
            "answer": 3205,
            "turn_end": 3215,
        },
        {
            "turn_id": "real2",
            "ts": "2026-12-03T18:10:10+05:30",
            "meta": {
                "source": "typed",
                "tools": [],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "first_token": 400,
            "answer": 500,
            "turn_end": 510,
        },
        {
            "turn_id": "real3",
            "ts": "2026-12-03T18:10:20+05:30",
            "meta": {
                "source": "typed",
                "tools": ["add"],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "first_token": 900,
            "answer": 1100,
            "turn_end": 1120,
        },
        {
            "turn_id": "real4",
            "ts": "2026-12-03T18:10:30+05:30",
            "meta": {
                "source": "typed",
                "tools": ["set_reminder"],
                "asked": True,
                "outcome": "answer",
            },
            "agent_start": 0,
            "await_start": 700,
            "await_end": 5700,
            "first_token": 6500,
            "answer": 6700,
            "turn_end": 6750,
        },
        {
            "turn_id": "real5",
            "ts": "2026-12-03T18:10:40+05:30",
            "meta": {
                "source": "typed",
                "tools": [],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "first_token": 2000,
            "answer": 2200,
            "turn_end": 2210,
        },
        {
            "turn_id": "real6",
            "ts": "2026-12-03T18:10:50+05:30",
            "meta": {
                "source": "typed",
                "tools": ["get_time"],
                "asked": False,
                "outcome": "answer",
            },
            "agent_start": 0,
            "first_token": 1400,
            "answer": 1500,
            "turn_end": 1510,
        },
    ]
    _write_jsonl(trace_file, rows)

    records = load_records(trace_file, since="2026-12-03T18:00:00+05:30")
    assert all(r["turn_id"] != "old1" for r in records)

    kept, excluded = filter_records(records)
    assert len(kept) == 6
    assert excluded == {"eval": 1, "error": 1, "no_speech": 1, "cancelled": 1}

    top5 = slowest_turns(kept, limit=5)
    assert [r["turn_id"] for r in top5] == ["real5", "real4", "real6", "real3", "real1"]
    assert top5[1]["agent_total"] == 1750  # 6750 - 5000 reply_wait

    report = render_report(records, since="2026-12-03T18:00:00+05:30")
    for heading in (
        "Voice Turns",
        "Typed Turns",
        "Tool Turns",
        "No-Tool Turns",
        "Asked Turns",
        "5 Slowest Turns",
    ):
        assert heading in report
    assert "| Stage | n | p50 (ms) | p95 (ms) | max (ms) |" in report
    assert "`real5`" in report and "`real4`" in report
    assert "`eval1`" not in report and "`err1`" not in report


async def test_supervisor_records_meta_tools_and_await_marks(tmp_path):
    class ToolAndAskBackend:
        async def run(self, turn_id, text):
            yield Event(
                type=EventType.TOOL_STARTED,
                data={"tool": "search_files", "args_summary": "{}"},
            )
            yield Event(type=EventType.ASK_USER, data={"question": "Which one?"})

        async def resume(self, turn_id, reply):
            yield Event(type=EventType.TOKEN, data={"text": "Done"})
            yield Event(type=EventType.ANSWER, data={"text": "Done"})

        async def pending_question(self, turn_id):
            return None

    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    sup = Supervisor(cfg, bus, sm, ToolAndAskBackend())
    sup.start_text_turn("find file", source="typed")
    await asyncio.sleep(0.05)
    sup.reply("budget")
    assert sup._task is not None
    await asyncio.wait_for(sup._task, 5)

    rows = (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    row = json.loads(rows[0])
    assert row["meta"]["source"] == "typed"
    assert row["meta"]["tools"] == ["search_files"]
    assert row["meta"]["asked"] is True
    assert row["meta"]["outcome"] == "answer"
    assert row["meta"]["prompt_wait_ms"] >= 0
    assert "ts" in row
    assert "await_start" in row and "await_end" in row
    assert row["await_end"] >= row["await_start"]


async def test_supervisor_tags_eval_error_and_cancelled_outcomes(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)

    sup = Supervisor(cfg, bus, sm, FakeBackend("raise"))
    sup.start_text_turn("boom", source="eval")
    assert sup._task is not None
    await asyncio.wait_for(sup._task, 5)

    sup2 = Supervisor(cfg, bus, sm, FakeBackend("hang"))
    sup2.start_text_turn("slow")
    await asyncio.sleep(0.02)
    sup2.cancel()
    assert sup2._task is not None
    try:
        await asyncio.wait_for(sup2._task, 5)
    except asyncio.CancelledError:
        pass

    rows = [
        json.loads(line)
        for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert rows[0]["meta"]["source"] == "eval"
    assert rows[0]["meta"]["outcome"] == "error"
    assert rows[1]["meta"]["source"] == "typed"
    assert rows[1]["meta"]["outcome"] == "cancelled"


async def test_session_tags_wake_no_speech_outcome(tmp_path):
    from tests.test_session import FakeCue, FakeMic, FakeStt
    from vesper.audio.hub import FrameHub
    from vesper.session import Session
    from vesper.stt.base import SttResult

    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    hub = FrameHub()
    hub.subscribe("wake")
    sup = Supervisor(cfg, bus, sm, FakeBackend("answer"))
    session = Session(
        cfg,
        bus,
        sm,
        hub,
        FakeMic(),
        FakeStt(SttResult(None, "no_speech")),
        sup,
        FakeCue(),
    )
    session.on_wake(0.8)
    assert session._task is not None
    await asyncio.wait_for(session._task, 5)

    rows = [
        json.loads(line)
        for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 1
    assert rows[0]["meta"] == {
        "source": "wake",
        "tools": [],
        "asked": False,
        "outcome": "no_speech",
    }


def test_render_report_includes_router_turns_table():
    records = [
        {
            "turn_id": "r-1",
            "ts": "2026-12-05T19:00:00+05:30",
            "meta": {
                "source": "typed",
                "tools": ["time.now"],
                "asked": False,
                "outcome": "answer",
                "route_tier": 1,
                "intent": "time.now",
            },
            "marks": {
                "agent_start": 1,
                "route_start": 1,
                "route_end": 2,
                "tool_start": 2,
                "tool_end": 4,
                "answer": 5,
                "turn_end": 5,
            },
        }
    ]
    d = compute_durations(records[0])
    assert d["route"] == 1
    assert d["handler"] == 2
    assert d["total"] == 4
    report = render_report(records)
    assert "### Router Turns (tier 1/2, no LLM) (turns=1)" in report
    assert "| `route` |" in report
    assert "| `handler` |" in report
    assert "| `total` |" in report
