"""System control and built-in handlers (Phase 2 Steps 3 & 5)."""

from ...backends.base import Backends
from ...config import Config
from ...index.store import EntityStore
from ..registry import Registry
from .apps import register_app_handlers
from .calc import register_calc_handlers
from .clip import register_clipboard_handlers
from .media import register_media_handlers
from .net import register_net_handlers
from .power import register_power_handlers
from .shot import register_screenshot_handlers
from .stats import register_stats_handlers
from .time import register_time_handlers
from .volume import register_volume_handlers
from .web import register_web_handlers


def register_system_handlers(
    registry: Registry,
    backends: Backends,
    store: EntityStore,
    cfg: Config,
) -> None:
    """Register all Step 5 desktop/system handlers (gated by `features.system_handlers`)."""
    register_volume_handlers(registry, backends, max_percent=cfg.volume.max_percent)
    register_media_handlers(registry, backends, store, cfg)
    register_app_handlers(registry, backends, store)
    register_web_handlers(registry, backends, store, cfg)
    register_power_handlers(registry, backends)
    register_net_handlers(registry, backends)
    register_screenshot_handlers(registry, backends, store, cfg)
    register_clipboard_handlers(registry, backends)
    register_stats_handlers(registry)


__all__ = [
    "register_calc_handlers",
    "register_system_handlers",
    "register_time_handlers",
]
