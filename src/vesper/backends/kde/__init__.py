"""KDE Plasma Wayland desktop adapters (Phase 2 Guide §5.1 & §5.3)."""

from pathlib import Path

from ...handlers.proc import Runner, run_cmd
from ..base import Backends, WindowManager
from .apps import XdgAppLauncher
from .audio import WpctlAudio
from .brightness import KdeBrightness, has_system_backlight
from .clip import WaylandClipboard
from .media import MprisMedia
from .net import NmBluezNetwork
from .power import LoginctlPower
from .shot import SpectacleScreenshot
from .windows import KWinWindowManager


def build_kde_backends(
    *,
    runner: Runner = run_cmd,
    has_backlight: bool | None = None,
    windows: WindowManager | None = None,
) -> Backends:
    backlight_ok = (
        has_backlight if has_backlight is not None else has_system_backlight()
    )
    return Backends(
        desktop="kde",
        apps=XdgAppLauncher(runner=runner),
        audio=WpctlAudio(runner=runner),
        media=MprisMedia(runner=runner),
        brightness=KdeBrightness(runner=runner) if backlight_ok else None,
        network=NmBluezNetwork(runner=runner),
        screenshot=SpectacleScreenshot(runner=runner),
        clipboard=WaylandClipboard(runner=runner),
        power=LoginctlPower(runner=runner),
        windows=windows if windows is not None else KWinWindowManager(),
    )


__all__ = [
    "KWinWindowManager",
    "KdeBrightness",
    "LoginctlPower",
    "MprisMedia",
    "NmBluezNetwork",
    "Path",
    "SpectacleScreenshot",
    "WaylandClipboard",
    "WpctlAudio",
    "XdgAppLauncher",
    "build_kde_backends",
]
