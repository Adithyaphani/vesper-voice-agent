"""Tests for Phase 3 Step 4.5: Tier-1 reminder/compound fallthroughs and TTFT prompt-wait subtraction."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from scripts.latency_baseline import compute_durations
from scripts.summarize_turns import render_report
from vesper.bus import EventBus
from vesper.handlers.ctx import Turn
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.prompts import Prompts
from vesper.router.intents import load_intents
from vesper.router.slots import default_slot_registry
from vesper.router.tier1 import Tier1Router
from vesper.state import StateMachine
from vesper.trace import Trace
from vesper.turn_log import build_turn_record


async def _make_tier1(
    clock_iso: str = "2026-12-22T22:00:00+05:30",
    *,
    indexed_names: set[str] | None = None,
) -> Tier1Router:
    bus = EventBus()
    sm = StateMachine(bus)
    prompts = Prompts(bus, sm)
    reg = Registry()

    async def _noop(_ctx, **_kw) -> Result:
        return Result(ok=True, summary="ok")

    from vesper.router.slots import Resolved

    for hid, risk in (
        ("reminder.create", "reversible"),
        ("timer.set", "reversible"),
        ("reminder.list", "safe"),
        ("reminder.cancel", "reversible"),
        ("reminder.ack", "safe"),
        ("reminder.snooze", "reversible"),
        ("files.search", "safe"),
        ("files.list", "safe"),
        ("files.open", "safe"),
        ("files.reveal", "safe"),
        ("files.copy", "reversible"),
        ("files.move", "reversible"),
        ("files.rename", "reversible"),
        ("files.trash", "reversible"),
        ("undo.last", "safe"),
    ):
        reg.register(Handler(id=hid, risk=risk, read_only=False, run=_noop))

    sreg = default_slot_registry()

    async def _id_slot(val: str, _spec):
        return Resolved(val)

    sreg.register("file", _id_slot)
    sreg.register("file_write", _id_slot)
    sreg.register("folder", _id_slot)
    skip = frozenset(
        p.name
        for p in Path("intents").glob("*.yaml")
        if p.name not in ("files.yaml", "reminders.yaml")
    )
    intents = load_intents(None, reg, sreg, skip_files=skip)
    fixed = datetime.fromisoformat(clock_iso)
    names = indexed_names or set()
    return Tier1Router(
        intents,
        sreg,
        prompts,
        bus,
        clock=lambda: fixed,
        file_name_exists=(lambda q: q.strip().lower() in names) if names else None,
    )


async def test_tier1_reminder_non_time_falls_through_skip_tier2():
    router = await _make_tier1()
    dec = await router.route(
        Turn(id="t1", utterance="remind me what I just asked you to do")
    )
    assert dec.tier == 0
    assert dec.skip_tier2 is True


async def test_tier1_reminder_past_time_stays_tier1():
    router = await _make_tier1("2026-12-22T22:00:00+05:30")
    dec = await router.route(
        Turn(id="t2", utterance="remind me yesterday at 9 am to stretch")
    )
    assert dec.tier == 1
    assert dec.intent == "reminder.create"


async def test_tier1_compound_slot_falls_through_while_salt_and_pepper_stays():
    router = await _make_tier1(indexed_names={"salt and pepper"})

    dec_compound = await router.route(
        Turn(
            id="t3",
            utterance="find the budget file and remind me to review it tomorrow at 9 a.m.",
        )
    )
    assert dec_compound.tier == 0
    assert dec_compound.skip_tier2 is True

    dec_slot = await router.route(Turn(id="t4", utterance="find salt and pepper"))
    assert dec_slot.tier == 1
    assert dec_slot.intent == "files.search"
    assert dec_slot.args["query"] == "salt and pepper"


def test_latency_baseline_and_summarize_turns_subtract_prompt_wait_from_ttft():
    rec = {
        "turn_id": "t_pw",
        "ts": "2026-12-22T22:10:00+05:30",
        "meta": {
            "source": "ptt",
            "outcome": "answer",
            "asked": False,
            "prompt_wait_ms": 15001,
        },
        "marks": {
            "agent_start": 4000,
            "first_token": 23314,
            "answer": 24347,
            "turn_end": 24347,
        },
    }
    d = compute_durations(rec)
    assert d["ttft"] == 4313
    assert d["agent_total"] == 5346

    # Historical turns.jsonl row (without prompt_wait_subtracted flag)
    hist_row = {
        "turn_id": "hist1",
        "path": "cloud_stream",
        "tier": 3,
        "prompt_wait_ms": 15001,
        "times_ms": {},
        "agent": {"ttft_ms": 19314, "agent_total_ms": 20347, "prompt_tokens": 15175},
    }
    report_hist = render_report([hist_row], path=Path("logs/turns.jsonl"))
    assert "ttft p50/p95=4313/4313 ms" in report_hist
    assert "agent_total p50/p95=5346/5346 ms" in report_hist

    # Fresh build_turn_record row (already subtracted; must NOT double-subtract)
    tr = Trace("fresh1", source="ptt")
    tr.meta["route_tier"] = 3
    tr.meta["prompt_wait_ms"] = 15001
    tr.marks = {
        "agent_start": 4000,
        "first_token": 23314,
        "answer": 24347,
        "turn_end": 24347,
    }
    fresh_row = build_turn_record(tr, utterance_final="test")
    assert fresh_row["agent"]["ttft_ms"] == 4313
    assert fresh_row["agent"]["agent_total_ms"] == 5346
    assert fresh_row["prompt_wait_subtracted"] is True
    report_fresh = render_report([fresh_row], path=Path("logs/turns.jsonl"))
    assert "ttft p50/p95=4313/4313 ms" in report_fresh
