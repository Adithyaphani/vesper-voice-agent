"""Tests and safety cases for `files.list` (Phase 3 Step 1.1)."""

import os
from pathlib import Path

from vesper.backends.fake import FakeWindowManager
from vesper.backends.select import select_backend
from vesper.bus import EventBus
from vesper.config import Config, FilesConfig
from vesper.db import Db
from vesper.files.workingset import WorkingSet
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.files import register_file_handlers, register_undo_handler
from vesper.handlers.registry import Registry
from vesper.handlers.session import register_session_handlers
from vesper.handlers.system import register_calc_handlers, register_time_handlers
from vesper.handlers.undo import UndoLog
from vesper.index.apps import AppIndex
from vesper.index.base import stable_path_id
from vesper.index.bookmarks import BookmarkIndex
from vesper.index.files import FileIndex
from vesper.index.music import MusicIndex
from vesper.index.recents import RecentIndex
from vesper.index.store import EntityStore
from vesper.prompts import Prompts
from vesper.protocol import State
from vesper.router.intents import (
    COMMAND_SESSION_INTENT_FILES,
    SCHEDULER_INTENT_FILES,
    SYSTEM_HANDLER_INTENT_FILES,
    WINDOW_INTENT_FILES,
    load_intents,
)
from vesper.router.slots import default_slot_registry
from vesper.router.tier1 import Tier1Router
from vesper.session_ids import SessionIds
from vesper.state import StateMachine


async def _make_env(tmp_path: Path):
    docs = tmp_path / "Documents"
    downloads = tmp_path / "Downloads"
    outside = tmp_path / "Outside"
    ssh_dir = tmp_path / ".ssh"
    for d in (docs, downloads, outside, ssh_dir):
        d.mkdir(parents=True, exist_ok=True)

    cfg = Config(
        files=FilesConfig(
            allowed_roots=[str(docs), str(downloads)],
            deny_paths=[str(ssh_dir)],
            deny_names=[".env", "id_rsa*", "*.pem", "*.key"],
            working_set_ttl_s=120.0,
        )
    )
    db = Db(tmp_path / "vesper.db")
    await db.open()
    bus = EventBus()
    sm = StateMachine(bus)
    sm.set(State.THINKING, "test", reason="unit_test")
    prompts = Prompts(bus, sm)
    sessions = SessionIds()
    ws = WorkingSet(ttl_s=120.0)
    recents = RecentIndex(
        db,
        roots=cfg.files.allowed_roots,
        deny_paths=cfg.files.deny_paths,
        deny_names=cfg.files.deny_names,
        xbel_path=tmp_path / "none.xbel",
    )
    store = EntityStore(
        apps=AppIndex(app_dirs=[], desktop_override="KDE"),
        files=FileIndex(
            db,
            roots=cfg.files.allowed_roots,
            deny_paths=cfg.files.deny_paths,
            deny_names=cfg.files.deny_names,
            recent_ids_fn=recents.recent_ids,
        ),
        music=MusicIndex(
            music_dirs=[],
            video_dirs=[],
            allowed_roots=cfg.files.allowed_roots,
            deny_paths=cfg.files.deny_paths,
            deny_names=cfg.files.deny_names,
        ),
        bookmarks=BookmarkIndex(enabled=False),
        recents=recents,
    )
    _desk, backends = select_backend(env_desktop="KDE", windows=FakeWindowManager([]))
    reg = Registry()
    undo_log = UndoLog(db)
    disp = Dispatcher(reg, prompts, bus, AuditLog(db), undo_log)
    register_time_handlers(reg)
    register_calc_handlers(reg)
    register_session_handlers(reg, sessions)
    register_file_handlers(reg, store, ws, cfg, backends, trash_dir=tmp_path / "Trash")
    register_undo_handler(reg, disp, undo_log)
    sreg = default_slot_registry()
    store.register_slot_resolvers(sreg, working_set=ws, cfg=cfg)
    intents = load_intents(
        None,
        reg,
        sreg,
        skip_files=SYSTEM_HANDLER_INTENT_FILES
        | WINDOW_INTENT_FILES
        | SCHEDULER_INTENT_FILES
        | COMMAND_SESSION_INTENT_FILES,
    )
    router = Tier1Router(intents, sreg, prompts, bus)
    return db, store, ws, disp, router, reg, docs, downloads, outside, ssh_dir


async def test_files_list_newest_first_non_recursive_and_numbered(tmp_path: Path):
    db, store, ws, disp, router, reg, _docs, downloads, outside, _ssh = await _make_env(
        tmp_path
    )
    try:
        # Handler metadata: safe, read_only, untrusted_output, agent_visible
        h = reg.get("files.list")
        assert h is not None
        assert h.risk == "safe" and h.read_only is True
        assert h.untrusted_output is True and h.agent_visible is True

        # Create files with deterministic mtimes + a nested subfolder + denied/hidden/escaping entries
        old_f = downloads / "old.txt"
        old_f.write_text("old")
        os.utime(old_f, (1000, 1000))

        mid_f = downloads / "mid.pdf"
        mid_f.write_text("mid")
        os.utime(mid_f, (2000, 2000))

        sub = downloads / "nested"
        sub.mkdir()
        nested_child = sub / "hidden_inside.txt"
        nested_child.write_text("nested")
        os.utime(nested_child, (9000, 9000))
        os.utime(sub, (3000, 3000))

        new_f = downloads / "newest.zip"
        new_f.write_text("new")
        os.utime(new_f, (4000, 4000))

        # Denied & dot & escaping entries MUST NOT appear
        (downloads / ".env").write_text("SECRET=1")
        (downloads / ".hidden").write_text("dot")
        (outside / "secret.txt").write_text("outside")
        (downloads / "escape_link.txt").symlink_to(outside / "secret.txt")

        await store.refresh_all(full=True)

        # Route natural voice command through Tier 1
        dec = await router.route(Turn(id="t1", utterance="what's in Downloads"))
        assert dec.tier == 1 and dec.intent == "files.list"
        assert dec.handler_id == "files.list"

        res = await disp.call(
            dec.handler_id, dec.args, Turn(id="t1", utterance="what's in Downloads")
        )
        assert res.ok
        names = [r["name"] for r in res.data["results"]]
        assert names == ["newest.zip", "nested", "mid.pdf", "old.txt"]
        assert [r["n"] for r in res.data["results"]] == [1, 2, 3, 4]
        assert "hidden_inside.txt" not in names
        assert ".env" not in names
        assert ".hidden" not in names
        assert "escape_link.txt" not in names

        # Numbered candidates are stored in WorkingSet
        first = ws.resolve_ordinal("1")
        second = ws.resolve_ordinal("2")
        assert first is not None and first.name == "newest.zip"
        assert second is not None and second.name == "nested"

        # Limit parameter trims to newest N
        res2 = await disp.call(
            "files.list",
            {"folder_id": dec.args["folder_id"], "limit": 2},
            Turn(id="t2", utterance="list downloads"),
        )
        assert res2.ok
        assert [r["name"] for r in res2.data["results"]] == ["newest.zip", "nested"]
    finally:
        await db.close()


async def test_files_list_refuses_outside_denied_and_escaping_folders(tmp_path: Path):
    db, store, _ws, disp, _router, _reg, docs, _dl, outside, ssh_dir = await _make_env(
        tmp_path
    )
    try:
        (outside / "private.txt").write_text("nope")
        (ssh_dir / "id_ed25519").write_text("key")
        esc_dir = docs / "esc_dir"
        esc_dir.symlink_to(outside)

        await store.refresh_all(full=True)

        # 1. Raw outside folder path
        r1 = await disp.call(
            "files.list",
            {"folder_id": str(outside)},
            Turn(id="s1", utterance="list outside"),
        )
        assert not r1.ok

        # 2. Entity in store pointing outside allowed_roots (tampered/stale entry)
        out_id = stable_path_id("dir", outside)
        await store.files.db.conn.execute(
            """
            INSERT OR REPLACE INTO entities
                (id, kind, name, norm_name, aliases, path, dir_path, extra, updated_at_utc)
            VALUES (?, 'dir', 'Outside', 'outside', '[]', ?, ?, '{}', '2026-01-01T00:00:00+00:00')
            """,
            (out_id, str(outside), str(tmp_path)),
        )
        await store.files.db.conn.commit()
        r2 = await disp.call(
            "files.list",
            {"folder_id": out_id},
            Turn(id="s2", utterance="list outside"),
        )
        assert not r2.ok and "refused" in r2.summary.lower()

        # 3. Denied path (~/.ssh)
        ssh_id = stable_path_id("dir", ssh_dir)
        await store.files.db.conn.execute(
            """
            INSERT OR REPLACE INTO entities
                (id, kind, name, norm_name, aliases, path, dir_path, extra, updated_at_utc)
            VALUES (?, 'dir', '.ssh', 'ssh', '[]', ?, ?, '{}', '2026-01-01T00:00:00+00:00')
            """,
            (ssh_id, str(ssh_dir), str(tmp_path)),
        )
        await store.files.db.conn.commit()
        r3 = await disp.call(
            "files.list",
            {"folder_id": ssh_id},
            Turn(id="s3", utterance="list ssh"),
        )
        assert not r3.ok and "refused" in r3.summary.lower()

        # 4. Symlinked folder inside allowed_roots pointing outside allowed_roots
        esc_id = stable_path_id("dir", esc_dir)
        await store.files.db.conn.execute(
            """
            INSERT OR REPLACE INTO entities
                (id, kind, name, norm_name, aliases, path, dir_path, extra, updated_at_utc)
            VALUES (?, 'dir', 'esc_dir', 'esc dir', '[]', ?, ?, '{}', '2026-01-01T00:00:00+00:00')
            """,
            (esc_id, str(esc_dir), str(docs)),
        )
        await store.files.db.conn.commit()
        r4 = await disp.call(
            "files.list",
            {"folder_id": esc_id},
            Turn(id="s4", utterance="list esc_dir"),
        )
        assert not r4.ok and "refused" in r4.summary.lower()
    finally:
        await db.close()
