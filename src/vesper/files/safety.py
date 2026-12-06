"""Single source of truth for file path containment and deny rules (Phase 2 Guide §7.1)."""

import os
from collections.abc import Sequence
from fnmatch import fnmatch
from pathlib import Path


class PathDenied(Exception):
    """Raised when a path escapes allowed roots or matches a protected location/name."""


def is_denied_name(name: str, deny_names: Sequence[str]) -> bool:
    return any(fnmatch(name, pat) for pat in deny_names)


def resolve_allowed_precomputed(
    path: str | os.PathLike[str],
    real_roots: Sequence[Path],
    real_denies: Sequence[Path],
    deny_names: Sequence[str],
) -> Path:
    """Fast path of `resolve_allowed` when roots and deny_paths are already realpath-resolved."""
    real = Path(os.path.realpath(Path(path).expanduser()))
    if not any(real.is_relative_to(r) for r in real_roots):
        raise PathDenied("outside the allowed folders")
    for d in real_denies:
        if real.is_relative_to(d):
            raise PathDenied("protected location")
    if any(fnmatch(part, pat) for part in real.parts for pat in deny_names):
        raise PathDenied("protected file name")
    return real


def resolve_allowed(
    path: str | os.PathLike[str],
    roots: Sequence[str | os.PathLike[str]],
    deny_paths: Sequence[str | os.PathLike[str]],
    deny_names: Sequence[str],
) -> Path:
    """Return the real path if it is inside an allowed root and not denied; raise PathDenied otherwise.

    Always call at the moment of use, never rely solely on an indexed path.
    """
    real_roots = [Path(os.path.realpath(Path(r).expanduser())) for r in roots]
    real_denies = [Path(os.path.realpath(Path(d).expanduser())) for d in deny_paths]
    return resolve_allowed_precomputed(path, real_roots, real_denies, deny_names)
