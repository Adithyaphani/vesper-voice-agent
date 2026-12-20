"""Read-only `files.list` handler listing the newest entries in one allowed folder.

Layer:
    Handlers / Files. Complements `files.search` for utterances such as
    `"what's in Downloads"` by scanning a single allowed folder non-recursively,
    sorting entries newest-first by modification time, and populating
    `WorkingSet` with numbered candidates.

Boundaries:
    - Accepts an opaque `folder_id` (`dir:...`), never a raw filesystem path.
    - Re-validates both the target folder and every listed child via
      `resolve_allowed()` at the moment of use.
    - Marked `untrusted_output=True` so filenames are never acted on as
      instructions or written as assistant summaries into agent memory.

Feature flags:
    - Gated with the rest of file handlers by `features.files`.

Concurrency:
    - Async handler on the daemon's `asyncio` event loop; runs `os.scandir`
      via `asyncio.to_thread()`.

Invariants:
    - `risk="safe"`, `read_only=True`, `untrusted_output=True`,
      `agent_visible=True`, `model_name="files_list"`.
    - Non-recursive: child directories are listed as single entries and never
      traversed.
    - Skips dotfiles, denied names, and symlinks escaping `allowed_roots`.

Failure modes:
    - Missing folders, non-directories, or `PathDenied` violations return
      `Result.error_(...)` without reading directory contents.

Side effects:
    - Updates `WorkingSet` candidates so follow-up ordinal references
      (`"open number two"`) work immediately.

References:
    - Phase 3 Guide v2.0.7 (§1.1), Design v2.0.7 (Files & Safety), ADR 0003.
"""

import asyncio
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..config import Config
from ..files.safety import PathDenied, is_denied_name, resolve_allowed
from ..files.workingset import WorkingSet
from ..index.base import Entity, stable_path_id
from ..index.store import EntityStore
from .ctx import HandlerContext
from .registry import Handler, Registry
from .result import Result

DEFAULT_LIST_LIMIT = 10
MAX_LIST_LIMIT = 50


class _ListArgs(BaseModel):
    folder_id: str = Field(
        ...,
        description="Folder entity ID (`dir:...`) to list recent entries from.",
    )
    limit: int = Field(
        default=DEFAULT_LIST_LIMIT,
        ge=1,
        le=MAX_LIST_LIMIT,
        description="Maximum number of newest entries to return (1 to 50).",
    )


def _scan_folder_sync(
    folder: Path,
    limit: int,
    *,
    roots: list[str],
    deny_paths: list[str],
    deny_names: list[str],
) -> list[tuple[int, Entity]]:
    """Non-recursively scan `folder`, returning up to `limit` newest allowed entries."""
    items: list[tuple[int, Entity]] = []
    with os.scandir(folder) as it:
        for entry in it:
            name = entry.name
            if name.startswith(".") or is_denied_name(name, deny_names):
                continue
            raw_path = Path(entry.path)
            try:
                real = resolve_allowed(raw_path, roots, deny_paths, deny_names)
            except PathDenied:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            kind = "dir" if is_dir else "file"
            ent = Entity(
                id=stable_path_id(kind, real),
                kind=kind,
                name=name,
                path=str(real),
                aliases=(),
            )
            items.append((st.st_mtime_ns, ent))
    items.sort(key=lambda pair: (pair[0], pair[1].name.lower()), reverse=True)
    return items[:limit]


def register_files_list_handler(
    registry: Registry,
    store: EntityStore,
    working_set: WorkingSet,
    cfg: Config,
) -> None:
    """Register the read-only `files.list` handler on `registry`."""
    roots = list(cfg.files.allowed_roots)
    deny_paths = list(cfg.files.deny_paths)
    deny_names = list(cfg.files.deny_names)

    async def _resolve_folder(folder_id: str) -> tuple[Entity, Path]:
        ent = await store.get(folder_id)
        if ent is None or not ent.path:
            for r in roots:
                rp = Path(os.path.realpath(Path(r).expanduser()))
                if stable_path_id("dir", rp) == folder_id:
                    ent = Entity(
                        id=folder_id,
                        kind="dir",
                        name=rp.name or str(rp),
                        path=str(rp),
                        aliases=(),
                    )
                    break
        if ent is None or not ent.path:
            raise FileNotFoundError("That folder is gone")
        p = Path(ent.path)
        if not p.exists() and not p.is_symlink():
            raise FileNotFoundError("That folder is gone")
        real = resolve_allowed(p, roots, deny_paths, deny_names)
        if not real.exists():
            raise FileNotFoundError("That folder is gone")
        if not real.is_dir():
            raise NotADirectoryError("That item is not a folder.")
        return ent, real

    async def files_list(
        _ctx: HandlerContext,
        folder_id: str,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> Result:
        try:
            ent, real = await _resolve_folder(folder_id)
        except FileNotFoundError:
            return Result.error_("That folder is gone.")
        except NotADirectoryError as exc:
            return Result.error_(str(exc))
        except PathDenied as exc:
            return Result.error_(f"Refused: {exc}.")

        capped = max(1, min(int(limit), MAX_LIST_LIMIT))
        try:
            entries = await asyncio.to_thread(
                _scan_folder_sync,
                real,
                capped,
                roots=roots,
                deny_paths=deny_paths,
                deny_names=deny_names,
            )
        except OSError as exc:
            return Result.error_(f"Could not list folder: {exc.strerror or exc}.")

        results: list[dict[str, Any]] = []
        entities: list[Entity] = []
        for idx, (_mtime_ns, child) in enumerate(entries, 1):
            entities.append(child)
            results.append(
                {
                    "n": idx,
                    "id": child.id,
                    "name": child.name,
                    "kind": child.kind,
                }
            )
        working_set.set_candidates(entities)
        folder_name = real.name or str(real)
        if not results:
            return Result(
                ok=True,
                data={"folder_id": ent.id, "folder": folder_name, "results": []},
                summary=f"{folder_name} is empty.",
            )
        listing = ", ".join(f"{r['n']}. {r['name']}" for r in results[:5])
        more = f" (+{len(results) - 5} more)" if len(results) > 5 else ""
        return Result(
            ok=True,
            data={"folder_id": ent.id, "folder": folder_name, "results": results},
            summary=f"In {folder_name}: {listing}{more}.",
        )

    registry.register(
        Handler(
            id="files.list",
            risk="safe",
            read_only=True,
            untrusted_output=True,
            agent_visible=True,
            model_name="files_list",
            description=(
                "List the newest entries in one allowed folder (non-recursive), "
                "sorted by modification time."
            ),
            args_model=_ListArgs,
            run=files_list,
        )
    )
