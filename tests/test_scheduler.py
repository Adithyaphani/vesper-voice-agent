"""Tests for Phase 2 Step 8: Prefs, deterministic timeparse, JobStore, JobRunner, and reminder handlers."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from vesper.api import build_app
from vesper.bus import EventBus
from vesper.config import Config, SchedulerConfig
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Registry
from vesper.handlers.reminders import register_reminder_handlers
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.protocol import EventType as T
from vesper.protocol import State
from vesper.router.intents import (
    COMMAND_SESSION_INTENT_FILES,
    FILE_INTENT_FILES,
    SYSTEM_HANDLER_INTENT_FILES,
    WINDOW_INTENT_FILES,
    load_intents,
)
from vesper.router.slots import default_slot_registry
from vesper.router.tier1 import Tier1Router
from vesper.sched.prefs import Prefs
from vesper.sched.runner import JobRunner
from vesper.sched.store import JobStore
from vesper.sched.timeparse import (
    NeedsPreference,
    Parsed,
    Unparseable,
    parse_clock_reply,
    parse_when,
)
from vesper.state import StateMachine

IST = ZoneInfo("Asia/Kolkata")
FIXED_NOW = datetime(2026, 12, 5, 9, 0, 0, tzinfo=IST)  # Saturday 5 Dec 2026, 09:00 IST


def test_parse_when_four_guide_fixed_clock_cases_and_edge_cases():
    # 1. "tomorrow at 8 am" -> 6 Dec 08:00 IST
    r1 = parse_when("tomorrow at 8 am", FIXED_NOW, IST, {})
    assert isinstance(r1, Parsed)
    assert r1.due_at == datetime(2026, 12, 6, 8, 0, tzinfo=IST)

    # 2. "in 10 minutes" -> exactly 600 s later
    r2 = parse_when("in 10 minutes", FIXED_NOW, IST, {})
    assert isinstance(r2, Parsed)
    assert (r2.due_at - FIXED_NOW).total_seconds() == 600

    # 3. "at 8 am" (already past today) -> 6 Dec 08:00 IST
    r3 = parse_when("at 8 am", FIXED_NOW, IST, {})
    assert isinstance(r3, Parsed)
    assert r3.due_at == datetime(2026, 12, 6, 8, 0, tzinfo=IST)

    # 4. "5 pm friday" -> 11 Dec 17:00 IST
    r4 = parse_when("5 pm friday", FIXED_NOW, IST, {})
    assert isinstance(r4, Parsed)
    assert r4.due_at == datetime(2026, 12, 11, 17, 0, tzinfo=IST)

    # Multi-part relative duration
    r5 = parse_when("in 2 hours 30 minutes", FIXED_NOW, IST, {})
    assert isinstance(r5, Parsed)
    assert (r5.due_at - FIXED_NOW).total_seconds() == 9000

    # Time word with clock time -> word only sets AM/PM
    r6 = parse_when("tomorrow at 6 in the evening", FIXED_NOW, IST, {})
    assert isinstance(r6, Parsed)
    assert r6.due_at == datetime(2026, 12, 6, 18, 0, tzinfo=IST)

    # Bare hour ("at 5") -> nearest future (17:00 today)
    r7 = parse_when("at 5", FIXED_NOW, IST, {})
    assert isinstance(r7, Parsed)
    assert r7.due_at == datetime(2026, 12, 5, 17, 0, tzinfo=IST)

    # Time word without clock time -> NeedsPreference when missing, Parsed when stored
    r8 = parse_when("tomorrow morning", FIXED_NOW, IST, {})
    assert isinstance(r8, NeedsPreference) and r8.word == "morning"

    r9 = parse_when("tomorrow morning", FIXED_NOW, IST, {"time_word.morning": "08:00"})
    assert isinstance(r9, Parsed)
    assert r9.due_at == datetime(2026, 12, 6, 8, 0, tzinfo=IST)

    # Past / < 30s ahead -> Unparseable
    r10 = parse_when("in 10 seconds", FIXED_NOW, IST, {})
    assert isinstance(r10, Unparseable) and "passed" in r10.reason


def test_parse_clock_reply():
    assert parse_clock_reply("8", "morning") == "08:00"
    assert parse_clock_reply("8 am", "morning") == "08:00"
    assert parse_clock_reply("eight thirty", "morning") == "08:30"
    assert parse_clock_reply("8:30", "evening") == "20:30"
    assert parse_clock_reply("half past seven", "morning") == "07:30"
    assert parse_clock_reply("banana", "morning") is None


async def test_prefs_crud_source_guard_and_api_endpoints(tmp_path):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        prefs = Prefs(db, clock=lambda: FIXED_NOW)
        assert await prefs.get("time_word.morning") is None

        # Reject invalid source (model must never write unconfirmed prefs)
        with pytest.raises(ValueError):
            await prefs.set("time_word.morning", "08:00", "model")

        await prefs.set("time_word.morning", "08:00", "user_answer")
        assert await prefs.get("time_word.morning") == "08:00"

        # Loopback HTTP API /prefs endpoints require Bearer token
        cfg = Config()
        bus = EventBus()
        sm = StateMachine(bus)

        class _DummySup:
            pass

        app = build_app(
            cfg,
            bus,
            sm,
            _DummySup(),  # type: ignore[arg-type]
            "secret-tok",
            on_ptt=lambda _a: None,
            prefs=prefs,
        )
        client = TestClient(app)
        assert client.get("/prefs").status_code == 401
        hdr = {"Authorization": "Bearer secret-tok"}
        r_list = client.get("/prefs", headers=hdr)
        assert r_list.status_code == 200
        assert r_list.json()["prefs"][0]["key"] == "time_word.morning"

        r_set = client.put(
            "/prefs/time_word.evening",
            headers=hdr,
            json={"value": "19:00", "source": "settings"},
        )
        assert r_set.status_code == 200
        assert await prefs.get("time_word.evening") == "19:00"

        r_del = client.delete("/prefs/time_word.evening", headers=hdr)
        assert r_del.status_code == 200 and r_del.json()["deleted"] is True
        assert await prefs.get("time_word.evening") is None
    finally:
        await db.close()


async def test_reminder_ask_once_remember_timeout_and_undo(tmp_path):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        bus = EventBus()
        sm = StateMachine(bus)
        sm.set(State.THINKING, "t", reason="test")
        replies = iter(["8:30", "yes", "yes"])

        async def _reply(_tid: str) -> str | None:
            return next(replies, None)

        prompts = Prompts(bus, sm, listen_reply=_reply)
        prefs = Prefs(db, clock=lambda: FIXED_NOW)
        store = JobStore(db, clock=lambda: FIXED_NOW)

        async def _noop(_j, _l):
            return None

        runner = JobRunner(store, bus, SchedulerConfig(), notifier=_noop)
        reg = Registry()
        undo = UndoLog(db, clock=lambda: FIXED_NOW)
        disp = Dispatcher(
            reg,
            prompts,
            bus,
            AuditLog(db, clock=lambda: FIXED_NOW),
            undo,
            clock=lambda: FIXED_NOW,
            ask_s=0.05,
        )
        register_reminder_handlers(reg, prefs, store, runner)

        # First call asks what morning means, stores 08:30, then confirms read-back
        r1 = await disp.call(
            "reminder.create",
            {"when": "tomorrow morning", "text": "stretch"},
            Turn(id="t1", session_id="s1"),
        )
        assert r1.ok
        assert await prefs.get("time_word.morning") == "08:30"
        assert "8:30 AM" in r1.summary
        jobs = await store.list_active()
        assert len(jobs) == 1
        assert jobs[0].due_at_utc == datetime(2026, 12, 6, 3, 0, tzinfo=UTC)

        # Second call uses stored preference without asking again (only confirms read-back)
        r2 = await disp.call(
            "reminder.create",
            {"when": "tomorrow morning", "text": "walk"},
            Turn(id="t2", session_id="s1"),
        )
        assert r2.ok
        assert len(await store.list_active()) == 2

        # Undo cancels the second reminder
        r_u = await undo.last("s1", disp, Turn(id="t3", session_id="s1"))
        assert r_u.ok
        assert len(await store.list_active()) == 1

        # Timeout on missing preference (evening) -> not saved, no silent default
        r_to = await disp.call(
            "reminder.create",
            {"when": "tomorrow evening", "text": "read"},
            Turn(id="t4", session_id="s1"),
        )
        assert not r_to.ok
        assert await prefs.get("time_word.evening") is None
        assert len(await store.list_active()) == 1
    finally:
        await db.close()


async def test_scheduler_idempotency_dual_claim_reconcile_repeat_and_snooze(tmp_path):
    now = [datetime(2026, 12, 5, 9, 0, 0, tzinfo=IST)]
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        bus = EventBus()
        store = JobStore(db, clock=lambda: now[0])
        delivered: list[tuple[str, bool]] = []

        async def _rec(job, late):
            delivered.append((job.id, late))

        cfg = SchedulerConfig(grace_s=3600.0, repeat_s=120.0, repeat_max=3)
        runner = JobRunner(store, bus, cfg, notifier=_rec)

        # 1. Idempotency: two creates with same turn_id/text/due -> one job
        due1 = now[0] + timedelta(minutes=10)
        j1, created1 = await store.create(
            due_at=due1, tz="Asia/Kolkata", text="stretch", turn_id="t-idem"
        )
        j1_dup, created2 = await store.create(
            due_at=due1, tz="Asia/Kolkata", text="stretch", turn_id="t-idem"
        )
        assert created1 is True and created2 is False and j1.id == j1_dup.id

        # 2. Atomic dual claimer: second claimer gets False
        now[0] = due1 + timedelta(seconds=5)
        assert await store.claim_one(j1.id, now[0]) is True
        assert await store.claim_one(j1.id, now[0]) is False

        # 3. Restart reconciliation:
        #    - j1 is currently in_flight -> re-delivered once
        #    - j2 is armed & 20 min overdue -> delivered with late=True
        #    - j3 is armed & 2 hours overdue -> marked missed (not delivered)
        j2, _ = await store.create(
            due_at=now[0] - timedelta(minutes=20),
            tz="Asia/Kolkata",
            text="late-ok",
            turn_id="t-j2",
        )
        j3, _ = await store.create(
            due_at=now[0] - timedelta(hours=2),
            tz="Asia/Kolkata",
            text="too-old",
            turn_id="t-j3",
        )
        count = await runner.reconcile(now[0])
        assert count == 2
        assert (j1.id, False) in delivered
        assert (j2.id, True) in delivered
        assert all(jid != j3.id for jid, _ in delivered)
        j3_after = await store.get(j3.id)
        assert j3_after is not None and j3_after.status == "missed"

        # 4. Snooze j2 by 15 minutes -> goes back to armed
        assert await store.snooze(j2.id, now[0] + timedelta(minutes=15)) is True
        j2_snz = await store.get(j2.id)
        assert j2_snz is not None and j2_snz.status == "armed"

        # 5. Repeat j1 until repeat_max=3, then mark missed
        # j1 already has notified_count=1 from reconcile
        now[0] += timedelta(seconds=125)
        await runner.tick(now[0])  # notified_count -> 2
        now[0] += timedelta(seconds=125)
        await runner.tick(now[0])  # notified_count -> 3
        j1_mid = await store.get(j1.id)
        assert (
            j1_mid is not None
            and j1_mid.status == "awaiting_ack"
            and j1_mid.notified_count == 3
        )

        now[0] += timedelta(seconds=125)
        await runner.tick(now[0])  # exhausted -> missed
        j1_end = await store.get(j1.id)
        assert j1_end is not None and j1_end.status == "missed"
        assert any(e.type is T.REMINDER_FIRED for e in bus._history)
    finally:
        await db.close()


async def test_ack_and_snooze_intents_guarded_by_awaiting_ack(tmp_path):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        bus = EventBus()
        sm = StateMachine(bus)
        sm.set(State.THINKING, "t", reason="test")
        prompts = Prompts(bus, sm)
        prefs = Prefs(db, clock=lambda: FIXED_NOW)
        store = JobStore(db, clock=lambda: FIXED_NOW)

        async def _noop(_j, _l):
            return None

        runner = JobRunner(store, bus, SchedulerConfig(), notifier=_noop)
        reg = Registry()
        disp = Dispatcher(
            reg, prompts, bus, AuditLog(db), UndoLog(db), clock=lambda: FIXED_NOW
        )
        register_reminder_handlers(reg, prefs, store, runner)

        sreg = default_slot_registry()
        intents = load_intents(
            None,
            reg,
            sreg,
            skip_files=SYSTEM_HANDLER_INTENT_FILES
            | WINDOW_INTENT_FILES
            | FILE_INTENT_FILES
            | COMMAND_SESSION_INTENT_FILES
            | frozenset({"system.yaml"}),
        )

        async def _has_awaiting() -> bool:
            return bool(await store.list_awaiting_ack())

        router = Tier1Router(
            intents, sreg, prompts, bus, guards={"awaiting_ack": _has_awaiting}
        )

        # No reminder awaiting ack -> "got it" falls through to agent (tier 0)
        d_idle = await router.route(Turn(id="t-idle", utterance="got it"))
        assert d_idle.tier == 0

        # Deliver a reminder -> now awaiting_ack; "got it" routes to reminder.ack
        job, _ = await store.create(
            due_at=FIXED_NOW - timedelta(seconds=5),
            tz="Asia/Kolkata",
            text="stretch",
            turn_id="t-rem",
        )
        await runner.tick(FIXED_NOW)
        d_ack = await router.route(Turn(id="t-ack", utterance="got it"))
        assert d_ack.tier == 1 and d_ack.handler_id == "reminder.ack"
        res = await disp.call(d_ack.handler_id, d_ack.args, Turn(id="t-ack"))
        assert res.ok and "Acknowledged" in res.summary
        after = await store.get(job.id)
        assert after is not None and after.status == "done"

        # Timer sets without confirmation
        d_tm = await router.route(
            Turn(id="t-tm", utterance="set a timer for ten minutes")
        )
        assert d_tm.tier == 1 and d_tm.handler_id == "timer.set"
        r_tm = await disp.call(d_tm.handler_id, d_tm.args, Turn(id="t-tm"))
        assert r_tm.ok and "Timer set for 10 minutes" in r_tm.summary
        assert not any(e.type is T.CONFIRM_REQUEST for e in bus._history)
    finally:
        await db.close()
