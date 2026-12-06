"""Recent items index: ~/.local/share/recently-used.xbel + Vesper's own recent uses."""

import asyncio
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..db import Db
from ..files.safety import PathDenied, resolve_allowed
from .base import Entity, Scored, stable_path_id
from .ranking import rank_entities

DEFAULT_XBEL_PATH = Path("~/.local/share/recently-used.xbel")


def _parse_xbel(
    xbel_path: Path,
    roots: Sequence[str],
    deny_paths: Sequence[str],
    deny_names: Sequence[str],
) -> list[Entity]:
    if not xbel_path.is_file():
        return []
    try:
        tree = ET.parse(xbel_path)
    except (OSError, ET.ParseError):
        return []
    out: list[Entity] = []
    for elem in tree.getroot().findall("bookmark"):
        href = elem.attrib.get("href", "")
        parsed = urlparse(href)
        if parsed.scheme != "file":
            continue
        raw_path = unquote(parsed.path)
        try:
            real = resolve_allowed(raw_path, roots, deny_paths, deny_names)
        except (PathDenied, OSError):
            continue
        if not real.exists():
            continue
        kind = "dir" if real.is_dir() else "file"
        out.append(
            Entity(
                id=stable_path_id(kind, real),
                kind=kind,
                name=real.name,
                path=str(real),
                extra={"source": "xbel", "modified": elem.attrib.get("modified", "")},
            )
        )
    return out


class RecentIndex:
    """Combines desktop recently-used.xbel entries and Vesper's own recent entity uses."""

    kind = "recent"

    def __init__(
        self,
        db: Db,
        *,
        roots: Sequence[str],
        deny_paths: Sequence[str],
        deny_names: Sequence[str],
        xbel_path: Path | None = None,
    ):
        self.db = db
        self.roots = list(roots)
        self.deny_paths = list(deny_paths)
        self.deny_names = list(deny_names)
        self.xbel_path = (xbel_path or DEFAULT_XBEL_PATH).expanduser()
        self._entities: dict[str, Entity] = {}
        self._recent_ids: set[str] = set()

    def recent_ids(self) -> set[str]:
        return set(self._recent_ids)

    async def record_use(self, entity: Entity) -> None:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        await self.db.conn.execute(
            """
            INSERT INTO recent_uses (entity_id, kind, name, path, used_at_utc, use_count)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(entity_id) DO UPDATE SET
                name = excluded.name,
                path = excluded.path,
                used_at_utc = excluded.used_at_utc,
                use_count = recent_uses.use_count + 1
            """,
            (entity.id, entity.kind, entity.name, entity.path, now),
        )
        await self.db.conn.commit()
        self._entities[entity.id] = entity
        self._recent_ids.add(entity.id)

    async def refresh(self, full: bool = False) -> None:
        xbel_items = await asyncio.to_thread(
            _parse_xbel,
            self.xbel_path,
            self.roots,
            self.deny_paths,
            self.deny_names,
        )
        merged: dict[str, Entity] = {e.id: e for e in xbel_items}
        async with self.db.conn.execute(
            "SELECT entity_id, kind, name, path, used_at_utc, use_count "
            "FROM recent_uses ORDER BY used_at_utc DESC LIMIT 200"
        ) as cur:
            for row in await cur.fetchall():
                merged[row["entity_id"]] = Entity(
                    id=row["entity_id"],
                    kind=row["kind"],
                    name=row["name"],
                    path=row["path"],
                    extra={
                        "source": "vesper",
                        "used_at_utc": row["used_at_utc"],
                        "use_count": row["use_count"],
                    },
                )
        self._entities = merged
        self._recent_ids = set(merged)

    async def search(
        self, query: str, *, limit: int = 10, **filters: Any
    ) -> list[Scored]:
        return rank_entities(
            query,
            self._entities.values(),
            limit=limit,
            recent_ids=self._recent_ids,
            use_kind_words=True,
        )

    async def get(self, entity_id: str) -> Entity | None:
        return self._entities.get(entity_id)

    def names(self, limit: int = 200) -> list[str]:
        return [e.name for e in list(self._entities.values())[:limit]]
