import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..db import Db
from .result import Inverse, Result


def _utc_now(clock: Callable[[], datetime] | None = None) -> str:
    now = clock() if clock is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).isoformat(timespec="seconds")


class UndoLog:
    """Stores reversible action inverses in vesper.db and replays them via Dispatcher."""

    def __init__(self, db: Db, clock: Callable[[], datetime] | None = None):
        self.db = db
        self.clock = clock

    async def push(self, turn: Any, handler_id: str, inverse: Inverse) -> int:
        payload = json.dumps(
            {"handler_id": inverse.handler_id, "args": inverse.args},
            default=str,
            ensure_ascii=False,
        )
        cur = await self.db.conn.execute(
            """
            INSERT INTO undo_log (ts_utc, turn_id, session_id, handler_id, inverse, undone_utc)
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (
                _utc_now(self.clock),
                turn.id,
                turn.session_id,
                handler_id,
                payload,
            ),
        )
        await self.db.conn.commit()
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    async def last(self, session_id: str, dispatcher: Any, turn: Any) -> Result:
        """Undo the newest un-undone reversible action in `session_id`."""
        async with self.db.conn.execute(
            """
            SELECT id, handler_id, inverse
            FROM undo_log
            WHERE session_id = ? AND undone_utc IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (session_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return Result.error_("Nothing to undo.")
        data = json.loads(row["inverse"])
        inv = Inverse(handler_id=data["handler_id"], args=data.get("args", {}))
        # Inverse runs through dispatcher (audited and gated) without recording a nested undo.
        result = await dispatcher.call(
            inv.handler_id, inv.args, turn, record_undo=False
        )
        if result.ok:
            await self.db.conn.execute(
                "UPDATE undo_log SET undone_utc = ? WHERE id = ?",
                (_utc_now(self.clock), row["id"]),
            )
            await self.db.conn.commit()
        return result

    async def rows(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id is None:
            sql = "SELECT * FROM undo_log ORDER BY id DESC"
            params: tuple[Any, ...] = ()
        else:
            sql = "SELECT * FROM undo_log WHERE session_id = ? ORDER BY id DESC"
            params = (session_id,)
        async with self.db.conn.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]
