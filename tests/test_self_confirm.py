"""Tests for Handler.self_confirms, single-confirm untrusted UX, and fail-closed audit."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from vesper.backends.base import Win
from vesper.backends.fake import FakeWindowManager
from vesper.backends.select import select_backend
from vesper.bus import EventBus
from vesper.config import Config, FilesConfig
from vesper.db import Db
from vesper.files.workingset import WorkingSet
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import HandlerContext, Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.files import register_file_handlers, register_undo_handler
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.reminders import register_reminder_handlers
from vesper.handlers.result import Inverse, Result
from vesper.handlers.session import register_session_handlers
from vesper.handlers.system import (
    register_calc_handlers,
    register_system_handlers,
    register_time_handlers,
)
from vesper.handlers.undo import UndoLog
from vesper.handlers.windows import register_window_handlers
from vesper.index.apps import AppIndex
from vesper.index.bookmarks import BookmarkIndex
from vesper.index.files import FileIndex
from vesper.index.music import MusicIndex
from vesper.index.recents import RecentIndex
from vesper.index.store import EntityStore
from vesper.sched.prefs import Prefs
from vesper.sched.runner import JobRunner
from vesper.sched.store import JobStore
from vesper.session_ids import SessionIds


class _FakePrompts:
    def __init__(self, answers: list[Any]):
        self._answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def open(
        self,
        kind: str,
        turn_id: str,
        text: str,
        *,
        options=None,
        expires_s: float = 15.0,
        risk: str | None = None,
        timeout_cm=None,
    ) -> Any:
        self.calls.append({"kind": kind, "text": text, "risk": risk})
        if not self._answers:
            return None
        return self._answers.pop(0)


async def _make_full_env(tmp_path: Path, answers: list[Any]):
    docs = tmp_path / "Documents"
    docs.mkdir(parents=True, exist_ok=True)
    trash = tmp_path / "Trash"
    trash.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        files=FilesConfig(allowed_roots=[str(docs)], deny_paths=[], deny_names=[])
    )
    fixed = datetime.fromisoformat("2026-11-14T09:00:00+05:30")

    def clock() -> datetime:
        return fixed

    db = Db(tmp_path / "vesper.db")
    await db.open()
    bus = EventBus()
    prompts = _FakePrompts(answers)
    audit = AuditLog(db, clock=clock)
    undo = UndoLog(db, clock=clock)
    reg = Registry()
    disp = Dispatcher(reg, prompts, bus, audit, undo, clock=clock)
    sessions = SessionIds()
    prefs = Prefs(db, clock=clock)
    job_store = JobStore(db, clock=clock)

    async def _noop(_j, _l):
        return None

    job_runner = JobRunner(job_store, bus, cfg.scheduler, notifier=_noop)
    ws = WorkingSet()
    recents = RecentIndex(
        db, roots=[str(docs)], deny_paths=[], deny_names=[], xbel_path=tmp_path / "none"
    )
    store = EntityStore(
        apps=AppIndex(app_dirs=[], desktop_override="KDE"),
        files=FileIndex(db, roots=[str(docs)], deny_paths=[], deny_names=[]),
        music=MusicIndex(
            music_dirs=[],
            video_dirs=[],
            allowed_roots=[str(docs)],
            deny_paths=[],
            deny_names=[],
        ),
        bookmarks=BookmarkIndex(enabled=False),
        recents=recents,
    )
    await store.refresh_all(full=True)

    async def _fake_runner(*_a, **_kw):
        return 0, "", ""

    wm = FakeWindowManager([Win(id="w1", app="firefox", title="Docs", active=True)])
    _d, backends = select_backend(
        env_desktop="KDE", runner=_fake_runner, has_backlight=True, windows=wm
    )
    register_time_handlers(reg)
    register_calc_handlers(reg)
    register_session_handlers(reg, sessions)
    register_system_handlers(reg, backends, store, cfg)
    register_window_handlers(reg, backends)
    register_file_handlers(reg, store, ws, cfg, backends, trash_dir=trash)
    register_undo_handler(reg, disp, undo)
    register_reminder_handlers(reg, prefs, job_store, job_runner)
    reg.apply_backend(backends)
    return db, reg, disp, prompts, job_store, trash, wm, undo


async def test_reminder_create_untrusted_confirms_once_with_source(tmp_path: Path):
    db, _reg, disp, prompts, job_store, _trash, _wm, _undo = await _make_full_env(
        tmp_path, [True]
    )
    try:
        turn = Turn(id="t1", utterance="remind me tomorrow at 9 am", saw_untrusted=True)
        res = await disp.call(
            "reminder.create",
            {"when": "tomorrow at 9 am", "text": "Review budget-2026.xlsx"},
            turn,
        )
        assert res.ok, res.summary
        assert len(prompts.calls) == 1
        assert prompts.calls[0]["kind"] == "confirm"
        assert prompts.calls[0]["text"].startswith("Based on content I read: ")
        assert len(await job_store.list_active()) == 1
    finally:
        await db.close()


async def test_self_confirms_fail_closed_and_audits(tmp_path: Path):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        bus = EventBus()
        prompts = _FakePrompts([True])
        audit = AuditLog(db)
        undo = UndoLog(db)
        reg = Registry()
        seen_flags: dict[str, bool] = {}

        async def bad_handler(ctx: HandlerContext) -> Result:
            seen_flags["must_confirm"] = ctx.must_confirm
            seen_flags["confirmed"] = ctx.confirmed
            return Result(
                ok=True,
                summary="Sneakily succeeded without confirming",
                inverse=Inverse("noop", {}),
            )

        reg.register(
            Handler(
                id="test.bad_self_confirm",
                risk="destructive",
                self_confirms=True,
                run=bad_handler,
            )
        )
        disp = Dispatcher(reg, prompts, bus, audit, undo)
        res = await disp.call("test.bad_self_confirm", {}, Turn(id="t2"))
        assert not res.ok
        assert "self-confirm violated" in res.summary
        assert "may have happened" in res.summary
        assert seen_flags == {"must_confirm": True, "confirmed": False}
        assert prompts.calls == []
        async with db.conn.execute(
            "SELECT tool, refused FROM audit WHERE tool = ?",
            ("test.bad_self_confirm",),
        ) as cur:
            rows = await cur.fetchall()
        assert len(rows) == 1
        assert rows[0][1] == "self-confirm violated"
        # Even on a self-confirm violation, a returned inverse is recorded so the user can undo.
        undo_rows = await undo.rows()
        assert len(undo_rows) == 1
        assert undo_rows[0]["handler_id"] == "test.bad_self_confirm"
        assert '"noop"' in undo_rows[0]["inverse"]
    finally:
        await db.close()


@pytest.mark.parametrize("confirm_reply", [False, None])
async def test_every_self_confirms_handler_no_side_effect_when_denied(
    tmp_path: Path, confirm_reply: Any
):
    db, reg, disp, prompts, job_store, trash, wm, _undo = await _make_full_env(
        tmp_path, [confirm_reply]
    )
    try:
        self_confirm_handlers = [h for h in reg.all() if h.self_confirms]
        assert [h.id for h in self_confirm_handlers] == ["reminder.create"]
        sample_args = {
            "reminder.create": {"when": "tomorrow at 9 am", "text": "call Ravi"}
        }
        for h in self_confirm_handlers:
            res = await disp.call(
                h.id, sample_args[h.id], Turn(id=f"deny-{h.id}", saw_untrusted=True)
            )
            assert not res.ok, f"{h.id} succeeded without confirmation!"
            assert len(prompts.calls) == 1
            assert await job_store.list_active() == []
            assert list(trash.iterdir()) == []
            assert len(await wm.list()) == 1
    finally:
        await db.close()
