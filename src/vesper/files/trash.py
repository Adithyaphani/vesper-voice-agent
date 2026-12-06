"""XDG Trash implementation with atomic reservation and reversible restore (Phase 2 Guide §7.2)."""

import os
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote

from .safety import resolve_allowed


def default_trash_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "Trash"


def trash_file(
    path: str | os.PathLike[str],
    trash_dir: str | os.PathLike[str] | None = None,
) -> str:
    """Move a file or directory to XDG Trash on the same filesystem.

    Uses atomic `O_EXCL` on `<name>.trashinfo` to reserve the destination name.
    Raises `OSError` (including `EXDEV` across filesystems) if `os.rename` fails.
    Returns the reserved entry name inside `Trash/files`.
    """
    src = Path(path)
    tdir = Path(trash_dir) if trash_dir is not None else default_trash_dir()
    files_dir = tdir / "files"
    info_dir = tdir / "info"
    files_dir.mkdir(parents=True, exist_ok=True)
    info_dir.mkdir(parents=True, exist_ok=True)

    name = src.name
    n = 1
    while True:
        info_path = info_dir / f"{name}.trashinfo"
        try:
            fd = os.open(info_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            n += 1
            name = f"{src.stem}.{n}{src.suffix}"

    encoded = quote(str(src.resolve()), safe="/")
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"[Trash Info]\nPath={encoded}\nDeletionDate={stamp}\n")

    try:
        os.rename(src, files_dir / name)
    except OSError:
        info_path.unlink(missing_ok=True)
        raise
    return name


def restore_from_trash(
    trash_name: str,
    trash_dir: str | os.PathLike[str] | None = None,
    *,
    roots: Sequence[str | os.PathLike[str]],
    deny_paths: Sequence[str | os.PathLike[str]],
    deny_names: Sequence[str],
) -> Path:
    """Restore an XDG Trash entry back to its original path if unoccupied and allowed.

    Raises:
        FileNotFoundError: if the trash entry or `.trashinfo` is missing.
        FileExistsError: if the original path is now occupied (file stays in trash).
        PathDenied: if the original path is no longer inside allowed roots / not denied.
    """
    tdir = Path(trash_dir) if trash_dir is not None else default_trash_dir()
    file_path = tdir / "files" / trash_name
    info_path = tdir / "info" / f"{trash_name}.trashinfo"

    if not info_path.exists() or (
        not file_path.exists() and not file_path.is_symlink()
    ):
        raise FileNotFoundError(f"Trash entry {trash_name!r} no longer exists")

    orig_raw: str | None = None
    for line in info_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Path="):
            orig_raw = unquote(line[len("Path=") :].strip())
            break
    if not orig_raw:
        raise ValueError(f"Malformed trashinfo for {trash_name!r}")

    orig = Path(orig_raw)
    if not orig.is_absolute():
        orig = (tdir.parent / orig).resolve()

    # Validate destination path before restoring.
    allowed_orig = resolve_allowed(orig, roots, deny_paths, deny_names)

    if allowed_orig.exists() or allowed_orig.is_symlink():
        raise FileExistsError(f"Destination already occupied: {allowed_orig}")

    allowed_orig.parent.mkdir(parents=True, exist_ok=True)
    os.rename(file_path, allowed_orig)
    info_path.unlink(missing_ok=True)
    return allowed_orig
