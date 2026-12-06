"""Clipboard read/write handlers (Phase 2 Guide §5.3).

- `clipboard.read` is marked `untrusted_output=True` (clipboard text can come from untrusted apps/pages).
- `clipboard.copy_text` keeps NO inverse on purpose: clipboard contents can be secrets and must never sit in undo_log.
"""

from pydantic import BaseModel, Field

from ...backends.base import Backends
from ..ctx import HandlerContext
from ..registry import Handler, Registry
from ..result import Result


class CopyTextArgs(BaseModel):
    text: str = Field(description="Text to place on the system clipboard.")


def register_clipboard_handlers(registry: Registry, backends: Backends) -> None:
    async def clipboard_read(ctx: HandlerContext) -> Result:
        """Read text from the system clipboard."""
        assert backends.clipboard is not None
        text = await backends.clipboard.read()
        if not text:
            return Result(ok=True, summary="Clipboard is empty.", data="")
        snippet = " ".join(text.split())
        if len(snippet) > 80:
            snippet = snippet[:79] + "..."
        return Result(ok=True, summary=snippet, data=text)

    async def clipboard_copy_text(ctx: HandlerContext, text: str) -> Result:
        """Copy text to the system clipboard."""
        assert backends.clipboard is not None
        await backends.clipboard.copy_text(text)
        return Result(ok=True, summary="Copied to clipboard.")

    registry.register(
        Handler(
            id="clipboard.read",
            risk="safe",
            read_only=True,
            untrusted_output=True,
            needs=("clipboard",),
            run=clipboard_read,
        )
    )
    registry.register(
        Handler(
            id="clipboard.copy_text",
            risk="safe",
            read_only=False,
            args_model=CopyTextArgs,
            needs=("clipboard",),
            run=clipboard_copy_text,
        )
    )
