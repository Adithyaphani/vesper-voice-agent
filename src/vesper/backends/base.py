"""Desktop-neutral adapter Protocols and backend bundle (Phase 2 Guide §5.1)."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class AppLauncher(Protocol):
    async def launch_desktop(self, desktop_path: str) -> None: ...
    async def open_url(self, url: str) -> None: ...
    async def play_media_file(self, path: str) -> None: ...


class AudioControl(Protocol):
    async def get_volume(self) -> tuple[int, bool]: ...
    async def set_volume(self, percent: int) -> None: ...
    async def adjust_volume(self, delta: int) -> None: ...
    async def set_mute(self, muted: bool) -> None: ...


class MediaController(Protocol):
    async def play(self) -> str: ...
    async def pause(self) -> str: ...
    async def play_pause(self) -> str: ...
    async def next(self) -> str: ...
    async def previous(self) -> str: ...
    async def stop(self) -> str: ...


class BrightnessControl(Protocol):
    async def get_brightness(self) -> int: ...
    async def set_brightness(self, percent: int) -> None: ...
    async def adjust_brightness(self, delta: int) -> None: ...


class NetworkControl(Protocol):
    async def get_wifi(self) -> bool: ...
    async def set_wifi(self, enabled: bool) -> None: ...
    async def get_bluetooth(self) -> bool: ...
    async def set_bluetooth(self, enabled: bool) -> None: ...


class Screenshot(Protocol):
    async def take(self, mode: str, dest: Path) -> Path: ...


class Clipboard(Protocol):
    async def read(self) -> str: ...
    async def copy_text(self, text: str) -> None: ...


class PowerControl(Protocol):
    async def lock_screen(self) -> None: ...


@dataclass(frozen=True)
class Geometry:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Win:
    id: str
    title: str
    app: str
    active: bool = False
    minimized: bool = False
    maximized: bool = False
    fullscreen: bool = False
    desktop: int = 1


class WindowNotFoundError(LookupError):
    """Raised when a window ID no longer exists in the window manager."""


class WindowManager(Protocol):
    async def list(self) -> list[Win]: ...
    async def active(self) -> Win | None: ...
    async def focus(self, win_id: str) -> None: ...
    async def close(self, win_id: str) -> None: ...
    async def set_state(
        self,
        win_id: str,
        *,
        minimized: bool | None = None,
        maximized: bool | None = None,
        fullscreen: bool | None = None,
    ) -> None: ...
    async def tile(self, win_id: str, side: str) -> None: ...
    async def geometry(self, win_id: str) -> Geometry: ...
    async def set_geometry(self, win_id: str, g: Geometry) -> None: ...
    async def move_to_desktop(self, win_id: str, desktop: int) -> None: ...


@dataclass
class Backends:
    """Adapter bundle resolved for the active desktop. `None` means unsupported."""

    desktop: str | None = None
    apps: AppLauncher | None = None
    audio: AudioControl | None = None
    media: MediaController | None = None
    brightness: BrightnessControl | None = None
    network: NetworkControl | None = None
    screenshot: Screenshot | None = None
    clipboard: Clipboard | None = None
    power: PowerControl | None = None
    windows: WindowManager | None = None

    def has(self, name: str) -> bool:
        return getattr(self, name, None) is not None

    def get(self, name: str) -> Any:
        return getattr(self, name, None)
