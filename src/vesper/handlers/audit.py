import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..db import Db
from .result import Result


def _utc_now(clock: Callable[[], datetime] | None = None) -> str:
    now = clock() if clock is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).isoformat(timespec="seconds")


class AuditLog:
    """Records side-effecting handler calls and refusals in vesper.db."""

    def __init__(self, db: Db, clock: Callable[[], datetime] | None = None):
        self.db = db
        self.clock = clock

    async def write(
        self,
        turn: Any,
        handler: Any,
        args: dict[str, Any],
        result: Result,
        *,
        refused: str | None = None,
    ) -> bool:
        """Persist an audit row if the call had side effects or was refused."""
        if refused is None and handler.risk == "safe" and handler.read_only:
            return False
        await self.db.conn.execute(
            """
            INSERT INTO audit (
                ts_utc, turn_id, session_id, source, tool, risk,
                args, ok, summary, refused, utterance
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _utc_now(self.clock),
                turn.id,
                turn.session_id,
                turn.source,
                handler.id,
                handler.risk,
                json.dumps(args, default=str, ensure_ascii=False),
                1 if result.ok else 0,
                result.summary,
                refused,
                turn.utterance,
            ),
        )
        await self.db.conn.commit()
        return True

    async def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self.db.conn.execute(
            "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
