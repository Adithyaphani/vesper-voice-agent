"""Screenshot handler (Phase 2 Guide §5.3)."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ...backends.base import Backends
from ...config import Config
from ...files.safety import PathDenied, resolve_allowed
from ...index.store import EntityStore
from ..ctx import HandlerContext
from ..registry import Handler, Registry
from ..result import Inverse, Result


class ScreenshotArgs(BaseModel):
    mode: Literal["full", "active"] = Field(
        default="full", description="Capture full screen or active window."
    )


class UndoScreenshotArgs(BaseModel):
    file_id: str


def register_screenshot_handlers(
    registry: Registry, backends: Backends, store: EntityStore, cfg: Config
) -> None:
    async def screenshot_take(
        ctx: HandlerContext, mode: Literal["full", "active"] = "full"
    ) -> Result:
        """Take a screenshot and save it under ~/Pictures/Screenshots."""
        assert backends.screenshot is not None
        shots_dir = Path("~/Pictures/Screenshots").expanduser()
        shots_dir.mkdir(parents=True, exist_ok=True)
        stamp = ctx.now().strftime("%Y%m%d-%H%M%S")
        dest = shots_dir / f"vesper-{stamp}.png"
        try:
            safe_dest = resolve_allowed(
                dest,
                cfg.files.allowed_roots,
                cfg.files.deny_paths,
                cfg.files.deny_names,
            )
        except PathDenied:
            return Result.error_("Screenshots folder is outside allowed folders.")
        await backends.screenshot.take(mode, safe_dest)
        ent = await store.files.upsert_path(safe_dest)
        inv = (
            Inverse(handler_id="screenshot.undo_remove", args={"file_id": ent.id})
            if ent is not None
            else None
        )
        return Result(
            ok=True,
            summary="Screenshot saved.",
            data={"name": safe_dest.name, "id": ent.id if ent else None},
            inverse=inv,
        )

    async def screenshot_undo_remove(ctx: HandlerContext, file_id: str) -> Result:
        """Remove a screenshot previously created by Vesper (undo inverse)."""
        ent = await store.get(file_id)
        if ent is None or not ent.path:
            return Result.error_("Screenshot file is already gone.")
        try:
            real = resolve_allowed(
                ent.path,
                cfg.files.allowed_roots,
                cfg.files.deny_paths,
                cfg.files.deny_names,
            )
        except PathDenied:
            return Result.error_("Screenshot path is not allowed.")
        if not real.is_file():
            return Result.error_("Screenshot file is already gone.")
        real.unlink()
        await store.files.remove_path(real)
        return Result(ok=True, summary="Removed the screenshot.")

    registry.register(
        Handler(
            id="screenshot.take",
            risk="reversible",
            read_only=False,
            args_model=ScreenshotArgs,
            needs=("screenshot",),
            run=screenshot_take,
        )
    )
    registry.register(
        Handler(
            id="screenshot.undo_remove",
            risk="reversible",
            read_only=False,
            agent_visible=False,
            args_model=UndoScreenshotArgs,
            run=screenshot_undo_remove,
        )
    )
