"""Entity and Index protocols (Phase 2 Guide §4.1)."""

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass
class Entity:
    id: str  # app:org.mozilla.firefox | file:<hash> | dir:<hash> | track:<hash> | bm:<hash>
    kind: str  # app | file | dir | track | window | bookmark | recent
    name: str  # what is shown and matched
    aliases: list[str] = field(default_factory=list)
    path: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Scored:
    entity: Entity
    score: float


@dataclass
class Single:
    scored: Scored


@dataclass
class Ambiguous:
    candidates: list[Scored]


@dataclass
class Missing:
    pass


PickOutcome = Single | Ambiguous | Missing


def stable_path_id(prefix: str, path: str | os.PathLike[str]) -> str:
    """Deterministic entity ID derived from the real path, stable across restarts."""
    real = os.path.realpath(Path(path).expanduser())
    digest = hashlib.sha1(real.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}:{digest}"


def stable_text_id(prefix: str, key: str) -> str:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}:{digest}"


class Index(Protocol):
    kind: str

    async def search(
        self, query: str, *, limit: int = 10, **filters: Any
    ) -> list[Scored]: ...

    async def get(self, entity_id: str) -> Entity | None: ...

    async def refresh(self, full: bool = False) -> None: ...

    def names(self, limit: int) -> list[str]: ...
