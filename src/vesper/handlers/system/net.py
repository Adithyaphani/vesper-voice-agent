"""Wi-Fi and Bluetooth radio toggle handlers (Phase 2 Guide §5.3)."""

from ...backends.base import Backends
from ..ctx import HandlerContext
from ..registry import Handler, Registry
from ..result import Inverse, Result


def register_net_handlers(registry: Registry, backends: Backends) -> None:
    async def wifi_on(ctx: HandlerContext) -> Result:
        """Turn Wi-Fi on."""
        assert backends.network is not None
        await backends.network.set_wifi(True)
        return Result(
            ok=True,
            summary="Wi-Fi turned on.",
            inverse=Inverse(handler_id="net.wifi_off", args={}),
        )

    async def wifi_off(ctx: HandlerContext) -> Result:
        """Turn Wi-Fi off."""
        assert backends.network is not None
        await backends.network.set_wifi(False)
        return Result(
            ok=True,
            summary="Wi-Fi turned off.",
            inverse=Inverse(handler_id="net.wifi_on", args={}),
        )

    async def bluetooth_on(ctx: HandlerContext) -> Result:
        """Turn Bluetooth on."""
        assert backends.network is not None
        await backends.network.set_bluetooth(True)
        return Result(
            ok=True,
            summary="Bluetooth turned on.",
            inverse=Inverse(handler_id="net.bluetooth_off", args={}),
        )

    async def bluetooth_off(ctx: HandlerContext) -> Result:
        """Turn Bluetooth off."""
        assert backends.network is not None
        await backends.network.set_bluetooth(False)
        return Result(
            ok=True,
            summary="Bluetooth turned off.",
            inverse=Inverse(handler_id="net.bluetooth_on", args={}),
        )

    for hid, fn in (
        ("net.wifi_on", wifi_on),
        ("net.wifi_off", wifi_off),
        ("net.bluetooth_on", bluetooth_on),
        ("net.bluetooth_off", bluetooth_off),
    ):
        registry.register(
            Handler(
                id=hid,
                risk="reversible",
                read_only=False,
                needs=("network",),
                run=fn,
            )
        )
