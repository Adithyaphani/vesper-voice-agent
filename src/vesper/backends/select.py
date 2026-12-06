"""Desktop environment detection and backend selection (Phase 2 Guide §5.1)."""

import os

from ..handlers.proc import Runner, run_cmd
from .base import Backends, WindowManager

_DESKTOP_ALIASES = {
    "kde": "kde",
    "plasma": "kde",
    "gnome": "gnome",
    "x-cinnamon": "cinnamon",
    "cinnamon": "cinnamon",
}


def detect_desktop(override: str = "", env_desktop: str | None = None) -> str | None:
    """Resolve the active desktop name from `override` or `XDG_CURRENT_DESKTOP`."""
    raw = (
        override.strip()
        if override.strip()
        else (
            env_desktop
            if env_desktop is not None
            else os.environ.get("XDG_CURRENT_DESKTOP", "")
        )
    )
    if not raw:
        return None
    tokens = [tok.strip().lower() for tok in raw.split(":") if tok.strip()]
    for tok in tokens:
        if tok in _DESKTOP_ALIASES:
            return _DESKTOP_ALIASES[tok]
    return tokens[0] if tokens else None


def select_backend(
    *,
    override: str = "",
    env_desktop: str | None = None,
    runner: Runner = run_cmd,
    has_backlight: bool | None = None,
    windows: WindowManager | None = None,
) -> tuple[str | None, Backends]:
    """Return `(desktop_name, Backends)`. KDE and GNOME are built; unknown/other returns empty Backends."""
    desktop = detect_desktop(override=override, env_desktop=env_desktop)
    if desktop == "kde":
        from .kde import build_kde_backends

        return desktop, build_kde_backends(
            runner=runner, has_backlight=has_backlight, windows=windows
        )
    if desktop == "gnome":
        from .gnome import build_gnome_backends

        return desktop, build_gnome_backends(
            runner=runner, has_backlight=has_backlight, windows=windows
        )
    return desktop, Backends(desktop=desktop)
