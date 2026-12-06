"""Short-lived WorkingSet for numbered candidates and pronoun resolution (Phase 2 Guide §7.4)."""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ..index.base import Entity

_FILE_PRONOUNS = frozenset({"it", "that", "that file", "this file", "the file"})
_FOLDER_PRONOUNS = frozenset(
    {"there", "that folder", "this folder", "the folder", "that directory"}
)


@dataclass
class WorkingSet:
    """Tracks recent numbered candidates and last-referenced entities across turns."""

    ttl_s: float = 120.0
    candidates: list[Entity] = field(default_factory=list)
    last_file: Entity | None = None
    last_folder: Entity | None = None
    last_app: Entity | None = None
    active_window: Entity | None = None
    clock: Callable[[], float] | None = None
    _updated_at: float = 0.0

    def _now(self) -> float:
        return self.clock() if self.clock is not None else time.monotonic()

    def expired(self) -> bool:
        if self._updated_at == 0.0:
            return True
        return (self._now() - self._updated_at) > self.ttl_s

    def _check_expiry(self) -> None:
        if self._updated_at != 0.0 and self.expired():
            self.clear()

    def touch(self) -> None:
        self._updated_at = self._now()

    def clear(self) -> None:
        self.candidates.clear()
        self.last_file = None
        self.last_folder = None
        self.last_app = None
        self.active_window = None
        self._updated_at = 0.0

    def set_candidates(self, entities: Sequence[Entity]) -> None:
        self.candidates = list(entities)
        if len(self.candidates) == 1 and self.candidates[0].kind == "file":
            self.last_file = self.candidates[0]
        self.touch()

    def touch_file(self, entity: Entity) -> None:
        self._check_expiry()
        self.last_file = entity
        self.touch()

    def touch_folder(self, entity: Entity) -> None:
        self._check_expiry()
        self.last_folder = entity
        self.touch()

    def touch_app(self, entity: Entity) -> None:
        self._check_expiry()
        self.last_app = entity
        self.touch()

    def resolve_ordinal(self, raw: str) -> Entity | None:
        self._check_expiry()
        if not self.candidates:
            return None
        from ..router.slots import Resolved, SlotSpec, resolve_ordinal

        out = resolve_ordinal(raw, SlotSpec(type="ordinal"))
        if not isinstance(out, Resolved):
            return None
        if out.value == "last":
            self.touch()
            return self.candidates[-1]
        idx = int(out.value)
        if 1 <= idx <= len(self.candidates):
            self.touch()
            return self.candidates[idx - 1]
        return None

    def resolve_file_pronoun(self, raw: str) -> Entity | None:
        self._check_expiry()
        if raw.strip().lower() in _FILE_PRONOUNS and self.last_file is not None:
            self.touch()
            return self.last_file
        return None

    def resolve_folder_pronoun(self, raw: str) -> Entity | None:
        self._check_expiry()
        if raw.strip().lower() in _FOLDER_PRONOUNS and self.last_folder is not None:
            self.touch()
            return self.last_folder
        return None
