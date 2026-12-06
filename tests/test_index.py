import asyncio
import json
import sqlite3

import pytest

from vesper.bus import EventBus
from vesper.db import Db
from vesper.files.safety import PathDenied, resolve_allowed
from vesper.index.apps import AppIndex
from vesper.index.base import Ambiguous, Entity, Missing, Single, stable_path_id
from vesper.index.bookmarks import BookmarkIndex
from vesper.index.files import FileIndex
from vesper.index.music import MusicIndex
from vesper.index.ranking import normalize_name, pick, rank_entities
from vesper.index.recents import RecentIndex
from vesper.index.refresher import IndexRefresher
from vesper.index.store import EntityStore
from vesper.protocol import EventType
from vesper.router.slots import (
    Ambiguous as SlotAmbiguous,
)
from vesper.router.slots import (
    Resolved as SlotResolved,
)
from vesper.router.slots import (
    SlotSpec,
    Unresolved,
    default_slot_registry,
)


def test_resolve_allowed_blocks_escapes_and_deny_rules(tmp_path):
    root = tmp_path / "Documents"
    secret_dir = root / "secrets"
    outside = tmp_path / "outside"
    root.mkdir()
    secret_dir.mkdir()
    outside.mkdir()

    ok_file = root / "report.pdf"
    ok_file.write_text("hi", encoding="utf-8")
    env_file = root / ".env"
    env_file.write_text("KEY=1", encoding="utf-8")
    secret_file = secret_dir / "note.txt"
    secret_file.write_text("s", encoding="utf-8")
    outside_file = outside / "etc.txt"
    outside_file.write_text("x", encoding="utf-8")
    escape_link = root / "escape.txt"
    escape_link.symlink_to(outside_file)

    roots = [str(root)]
    denies = [str(secret_dir)]
    deny_names = [".env", "*.key"]

    assert resolve_allowed(ok_file, roots, denies, deny_names) == ok_file.resolve()

    with pytest.raises(PathDenied, match="outside"):
        resolve_allowed(outside_file, roots, denies, deny_names)
    with pytest.raises(PathDenied, match="outside"):
        resolve_allowed(escape_link, roots, denies, deny_names)
    with pytest.raises(PathDenied, match="protected location"):
        resolve_allowed(secret_file, roots, denies, deny_names)
    with pytest.raises(PathDenied, match="protected file name"):
        resolve_allowed(env_file, roots, denies, deny_names)
    with pytest.raises(PathDenied, match="outside"):
        resolve_allowed(root / ".." / "outside" / "etc.txt", roots, denies, deny_names)


async def test_app_index_desktop_parsing_filters_and_aliases(tmp_path):
    app_dir = tmp_path / "applications"
    app_dir.mkdir()

    # Valid KDE-compatible app with localized name & keywords
    (app_dir / "org.mozilla.firefox.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Firefox\n"
        "Name[en_GB]=Firefox Web Browser\n"
        "GenericName=Web Browser\n"
        "Keywords=Internet;WWW;Browser;\n"
        "Exec=firefox %u\n"
        "TryExec=sh\n",
        encoding="utf-8",
    )
    # Hidden / NoDisplay -> skipped
    (app_dir / "hidden.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=HiddenApp\nNoDisplay=true\nExec=sh\n",
        encoding="utf-8",
    )
    (app_dir / "deleted.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=DeletedApp\nHidden=true\nExec=sh\n",
        encoding="utf-8",
    )
    # GNOME-only app -> skipped on KDE
    (app_dir / "gnome_only.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=GnomeTool\nOnlyShowIn=GNOME;\nExec=sh\n",
        encoding="utf-8",
    )
    # Missing TryExec binary -> skipped
    (app_dir / "missing_bin.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=GhostApp\nTryExec=definitely_nonexistent_bin_xyz\n",
        encoding="utf-8",
    )

    idx = AppIndex(
        app_dirs=[app_dir],
        desktop_override="KDE",
        app_aliases={"browser": "firefox"},
    )
    await idx.refresh()

    assert await idx.get("app:org.mozilla.firefox") is not None
    assert await idx.get("app:hidden") is None
    assert await idx.get("app:deleted") is None
    assert await idx.get("app:gnome_only") is None
    assert await idx.get("app:missing_bin") is None

    # Matches by Name and by configured alias ("browser")
    hits = await idx.search("browser")
    assert hits and hits[0].entity.id == "app:org.mozilla.firefox"
    assert hits[0].score == 100.0
    assert "Firefox" in idx.names(10)


async def test_file_index_safety_stable_ids_and_incremental_refresh(tmp_path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    reports = docs / "Reports"
    reports.mkdir()
    denied_dir = docs / "private_vault"
    denied_dir.mkdir()
    dot_dir = docs / ".hidden"
    dot_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    b25 = docs / "budget-2025.xlsx"
    b26 = docs / "budget-2026.xlsx"
    b25.write_text("a", encoding="utf-8")
    b26.write_text("b", encoding="utf-8")
    (docs / ".env").write_text("SECRET=1", encoding="utf-8")
    (denied_dir / "secret_budget.xlsx").write_text("no", encoding="utf-8")
    (dot_dir / "hidden_budget.xlsx").write_text("no", encoding="utf-8")
    out_file = outside / "outside_budget.xlsx"
    out_file.write_text("no", encoding="utf-8")
    (docs / "symlink_budget.xlsx").symlink_to(out_file)

    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        fi = FileIndex(
            db,
            roots=[str(docs)],
            deny_paths=[str(denied_dir)],
            deny_names=[".env", "*.key"],
        )
        await fi.refresh(full=True)

        hits = await fi.search("budget spreadsheet", kind="file")
        names = {h.entity.name for h in hits}
        assert names == {"budget-2025.xlsx", "budget-2026.xlsx"}

        # Stable IDs across a full rebuild
        id_before = stable_path_id("file", b26)
        assert await fi.get(id_before) is not None
        await fi.refresh(full=True)
        ent_after = await fi.get(id_before)
        assert ent_after is not None and ent_after.id == id_before

        # Incremental refresh sees a newly added file and a deleted file
        new_file = reports / "quarterly_plan.docx"
        new_file.write_text("plan", encoding="utf-8")
        b25.unlink()
        await fi.refresh(full=False)

        assert await fi.get(stable_path_id("file", b25)) is None
        plan_hits = await fi.search("quarterly plan", kind="file")
        assert plan_hits and plan_hits[0].entity.name == "quarterly_plan.docx"

        # Directory search finds Reports
        dir_hits = await fi.search("documents reports", kind="dir")
        assert dir_hits and dir_hits[0].entity.name == "Reports"
    finally:
        await db.close()


def test_ranking_and_pick_rules_read_vs_write():
    entities = [
        Entity(
            id="file:1",
            kind="file",
            name="budget-2025.xlsx",
            path="/tmp/budget-2025.xlsx",
        ),
        Entity(
            id="file:2",
            kind="file",
            name="budget-2026.xlsx",
            path="/tmp/budget-2026.xlsx",
        ),
        Entity(
            id="file:3",
            kind="file",
            name="budget-notes.txt",
            path="/tmp/budget-notes.txt",
        ),
        Entity(id="file:4", kind="file", name="resume.pdf", path="/tmp/resume.pdf"),
    ]
    assert normalize_name("budget_twenty_five.xlsx") == "budget 25"

    # Exact unique match -> Single for both read and write
    exact = rank_entities("resume", entities)
    assert isinstance(pick(exact, for_write=False), Single)
    assert isinstance(pick(exact, for_write=True), Single)

    # Kind-word boost ranks .xlsx spreadsheets above .txt notes
    sheets = rank_entities("budget spreadsheet", entities)
    assert sheets[0].entity.name.endswith(".xlsx")
    assert sheets[1].entity.name.endswith(".xlsx")

    # Ambiguous two budget files -> Ambiguous
    ambig = rank_entities("budget", entities)
    assert isinstance(pick(ambig, for_write=False), Ambiguous)
    assert isinstance(pick(ambig, for_write=True), Ambiguous)

    # Single fuzzy match ("resum") -> Single for read, Ambiguous for write (never silent write!)
    fuzzy = rank_entities("resum", [entities[3]])
    assert fuzzy and fuzzy[0].score < 100.0
    assert isinstance(pick(fuzzy, for_write=True), Ambiguous)

    # Missing
    missing = rank_entities("zzzz_unrelated_thing", entities)
    assert isinstance(pick(missing), Missing)


async def test_music_bookmarks_and_recents_indexes(tmp_path):
    music_dir = tmp_path / "Music"
    video_dir = tmp_path / "Videos"
    docs_dir = tmp_path / "Documents"
    music_dir.mkdir()
    video_dir.mkdir()
    docs_dir.mkdir()

    (music_dir / "Midnight Jazz.mp3").write_bytes(b"not-a-real-mp3")
    (video_dir / "Holiday Clip.mp4").write_bytes(b"mp4")
    doc_file = docs_dir / "notes.pdf"
    doc_file.write_text("notes", encoding="utf-8")

    # Music index falls back cleanly to filename when audio file has no mutagen tags
    midx = MusicIndex(
        music_dirs=[str(music_dir)],
        video_dirs=[str(video_dir)],
        allowed_roots=[str(music_dir), str(video_dir)],
        deny_paths=[],
        deny_names=[],
    )
    await midx.refresh()
    t_hits = await midx.search("midnight jazz", kind="track")
    assert t_hits and t_hits[0].entity.id.startswith("track:")
    v_hits = await midx.search("holiday clip", kind="file")
    assert v_hits and v_hits[0].entity.extra.get("kind_hint") == "video"

    # Bookmarks: temp Firefox places.sqlite + Chromium JSON
    ff_db = tmp_path / "places.sqlite"
    c = sqlite3.connect(ff_db)
    c.execute("CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT)")
    c.execute(
        "CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, type INTEGER, fk INTEGER, title TEXT)"
    )
    c.execute("INSERT INTO moz_places VALUES (1, 'https://github.com/vesper')")
    c.execute("INSERT INTO moz_bookmarks VALUES (1, 1, 1, 'Vesper GitHub')")
    c.commit()
    c.close()

    ch_file = tmp_path / "Bookmarks"
    ch_file.write_text(
        json.dumps(
            {
                "roots": {
                    "bookmark_bar": {
                        "children": [
                            {
                                "type": "url",
                                "name": "Python Docs",
                                "url": "https://docs.python.org/3/",
                            }
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    bidx_off = BookmarkIndex(
        enabled=False, firefox_paths=[ff_db], chromium_paths=[ch_file]
    )
    await bidx_off.refresh()
    assert await bidx_off.search("vesper") == []

    bidx = BookmarkIndex(enabled=True, firefox_paths=[ff_db], chromium_paths=[ch_file])
    await bidx.refresh()
    gh = await bidx.search("vesper github")
    py = await bidx.search("python docs")
    assert gh and gh[0].entity.extra["url"] == "https://github.com/vesper"
    assert py and py[0].entity.extra["url"] == "https://docs.python.org/3/"

    # Recents: XBEL + Vesper record_use
    xbel = tmp_path / "recently-used.xbel"
    xbel.write_text(
        f'<?xml version="1.0"?><xbel><bookmark href="file://{doc_file}" modified="2026-12-06T01:00:00Z"/></xbel>',
        encoding="utf-8",
    )
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        ridx = RecentIndex(
            db,
            roots=[str(docs_dir)],
            deny_paths=[],
            deny_names=[],
            xbel_path=xbel,
        )
        await ridx.refresh()
        assert stable_path_id("file", doc_file) in ridx.recent_ids()
        await ridx.record_use(Entity(id="app:firefox", kind="app", name="Firefox"))
        assert "app:firefox" in ridx.recent_ids()
    finally:
        await db.close()


async def test_entity_store_slots_and_refresher_fault_resilience(tmp_path):
    docs = tmp_path / "Documents"
    apps_dir = tmp_path / "applications"
    docs.mkdir()
    apps_dir.mkdir()
    (docs / "budget-2025.xlsx").write_text("1", encoding="utf-8")
    (docs / "budget-2026.xlsx").write_text("2", encoding="utf-8")
    (apps_dir / "firefox.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Firefox\nExec=firefox\n",
        encoding="utf-8",
    )

    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        bus = EventBus()
        recents = RecentIndex(
            db,
            roots=[str(docs)],
            deny_paths=[],
            deny_names=[],
            xbel_path=tmp_path / "none.xbel",
        )
        apps = AppIndex(
            app_dirs=[apps_dir],
            desktop_override="KDE",
            recent_ids_fn=recents.recent_ids,
        )
        files = FileIndex(
            db,
            roots=[str(docs)],
            deny_paths=[],
            deny_names=[],
            recent_ids_fn=recents.recent_ids,
        )
        music = MusicIndex(
            music_dirs=[],
            video_dirs=[],
            allowed_roots=[str(docs)],
            deny_paths=[],
            deny_names=[],
        )
        bookmarks = BookmarkIndex(enabled=False)
        store = EntityStore(
            apps=apps, files=files, music=music, bookmarks=bookmarks, recents=recents
        )
        await store.refresh_all(full=True)

        # Slot resolvers
        sreg = default_slot_registry()
        store.register_slot_resolvers(sreg)
        assert await sreg.resolve("firefox", SlotSpec(type="app")) == SlotResolved(
            "app:firefox"
        )
        amb = await sreg.resolve("budget", SlotSpec(type="file"))
        assert isinstance(amb, SlotAmbiguous) and len(amb.candidates) == 2
        assert isinstance(
            await sreg.resolve("nonexistent", SlotSpec(type="app")), Unresolved
        )

        # Refresher crash resilience: raising index emits degraded health & preserves prior data
        async def broken_refresh(full: bool = False) -> None:
            raise RuntimeError("disk error")

        files.refresh = broken_refresh  # type: ignore[method-assign]
        refresher = IndexRefresher(store, bus, startup_delay_s=0.01)
        ok = await refresher.refresh_once(include_apps=True)
        assert ok is False
        assert any(
            e.type is EventType.HEALTH
            and e.data.get("component") == "index"
            and e.data.get("status") == "degraded"
            for e in bus._history
        )
        # Existing indexed files remain searchable!
        assert len(await store.search("file", "budget")) == 2

        # Loop cancels cleanly on shutdown
        shutdown = asyncio.Event()
        shutdown.set()
        await refresher.loop(shutdown)
    finally:
        await db.close()
