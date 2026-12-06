import contextlib
from pathlib import Path

import aiosqlite

SCHEMA_VERSION = 4

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    ts_utc TEXT NOT NULL,
    turn_id TEXT,
    session_id TEXT,
    source TEXT,
    tool TEXT NOT NULL,
    risk TEXT NOT NULL,
    args TEXT,
    ok INTEGER,
    summary TEXT,
    refused TEXT,
    utterance TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit (ts_utc);
CREATE INDEX IF NOT EXISTS idx_audit_turn ON audit (turn_id);

CREATE TABLE IF NOT EXISTS undo_log (
    id INTEGER PRIMARY KEY,
    ts_utc TEXT NOT NULL,
    turn_id TEXT,
    session_id TEXT,
    handler_id TEXT NOT NULL,
    inverse TEXT NOT NULL,
    undone_utc TEXT
);

CREATE INDEX IF NOT EXISTS idx_undo_session ON undo_log (session_id, id DESC);

CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    aliases TEXT NOT NULL,
    path TEXT,
    dir_path TEXT,
    extra TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_kind ON entities (kind);
CREATE INDEX IF NOT EXISTS idx_entities_dir ON entities (kind, dir_path);
CREATE INDEX IF NOT EXISTS idx_entities_path ON entities (path);

CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
    id UNINDEXED,
    kind UNINDEXED,
    search_text
);

CREATE TABLE IF NOT EXISTS dir_mtimes (
    kind TEXT NOT NULL,
    dir_path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    PRIMARY KEY (kind, dir_path)
);

CREATE TABLE IF NOT EXISTS recent_uses (
    entity_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT,
    used_at_utc TEXT NOT NULL,
    use_count INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_recent_uses_at ON recent_uses (used_at_utc DESC);

CREATE TABLE IF NOT EXISTS preferences (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    due_at_utc TEXT NOT NULL,
    tz TEXT NOT NULL,
    rrule TEXT,
    payload TEXT NOT NULL,
    approval TEXT,
    idempotency_key TEXT UNIQUE,
    attempts INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 3,
    expires_at_utc TEXT,
    origin TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    notified_count INTEGER DEFAULT 0,
    last_notified_utc TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_due ON jobs (status, due_at_utc);

CREATE TABLE IF NOT EXISTS intent_embeddings (
    model_id TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    vec BLOB NOT NULL,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (model_id, text_hash)
);
"""


class Db:
    """Owns the single Phase 2 SQLite connection (WAL mode, aiosqlite)."""

    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser()
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Db is not open; call `await db.open()` first")
        return self._conn

    async def open(self) -> None:
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.executescript(_SCHEMA_SQL)
        await conn.execute(
            "INSERT OR IGNORE INTO schema_version (version, applied_at_utc) "
            "VALUES (?, datetime('now'))",
            (SCHEMA_VERSION,),
        )
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await self._conn.close()
            self._conn = None
