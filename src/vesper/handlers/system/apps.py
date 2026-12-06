"""Desktop application launching handler (Phase 2 Guide §5.3)."""

from pydantic import BaseModel, Field

from ...backends.base import Backends
from ...index.store import EntityStore
from ..ctx import HandlerContext
from ..registry import Handler, Registry
from ..result import Result


class AppOpenArgs(BaseModel):
    app_id: str = Field(description="Application entity ID (`app:...`).")


def register_app_handlers(
    registry: Registry, backends: Backends, store: EntityStore
) -> None:
    async def app_open(ctx: HandlerContext, app_id: str) -> Result:
        """Launch an installed desktop application by its entity ID."""
        assert backends.apps is not None
        ent = await store.get(app_id)
        if ent is None or not ent.path:
            return Result.error_("I couldn't find that app.")
        await backends.apps.launch_desktop(ent.path)
        await store.recents.record_use(ent)
        return Result(ok=True, summary=f"Opened {ent.name}.", data={"id": ent.id})

    registry.register(
        Handler(
            id="app.open",
            risk="safe",
            read_only=False,
            args_model=AppOpenArgs,
            needs=("apps",),
            run=app_open,
        )
    )
