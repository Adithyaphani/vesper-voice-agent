"""Phase 2 placeholder handlers for capabilities landing in Steps 5–8.

`time.now` moved to `vesper.handlers.system.time` in Step 3.
Keep `add`, `search_files`, and `set_reminder` model tool names unchanged so
Phase 1 eval cases keep passing until real handlers replace them.
"""

from datetime import datetime

from pydantic import BaseModel, Field

from .ctx import HandlerContext
from .registry import Handler, Registry
from .result import Result


class AddArgs(BaseModel):
    a: int
    b: int


class SearchFilesArgs(BaseModel):
    query: str = Field(description="File name or search query.")


class SetReminderArgs(BaseModel):
    when: str = Field(
        description=(
            "ISO 8601 date and time, for example 2026-11-29T09:00+05:30, "
            "worked out from the date line at the top of the user's message."
        )
    )
    text: str = Field(description="What to remind the user about.")


def register_placeholders(
    registry: Registry,
    *,
    effects: list[str] | None = None,
    skip_search_files: bool = False,
    skip_set_reminder: bool = False,
) -> None:
    """Register the remaining placeholder handlers on `registry`."""

    async def add(ctx: HandlerContext, a: int, b: int) -> Result:
        """Add two integers."""
        total = a + b
        return Result(ok=True, summary=str(total), data=total)

    async def search_files(ctx: HandlerContext, query: str) -> Result:
        """Search the user's files by name and return matching paths."""
        matches = ["~/Documents/budget-2026.xlsx"]
        return Result(ok=True, summary=matches[0], data=matches)

    async def set_reminder(ctx: HandlerContext, when: str, text: str) -> Result:
        """Set a reminder. `when` is an ISO 8601 date and time, for example 2026-11-29T09:00+05:30,
        worked out from the date line at the top of the user's message. If the user gave no time, ask."""
        try:
            at = datetime.fromisoformat(when.strip())
        except ValueError:
            return Result.error_(
                "Not saved: 'when' must be an ISO 8601 date and time. Work it out from the date line, "
                "or use ask_user if the user gave no time."
            )
        if at.tzinfo is None:
            at = at.astimezone()
        if effects is not None:
            effects.append("reminder.create")
        summary = f"Reminder saved: {text!r} at {at.isoformat()}"
        return Result(
            ok=True,
            summary=summary,
            data={"text": text, "when": at.isoformat()},
        )

    registry.register(
        Handler(
            id="math.add",
            risk="safe",
            read_only=True,
            model_name="add",
            args_model=AddArgs,
            run=add,
        )
    )
    if not skip_search_files:
        registry.register(
            Handler(
                id="files.search_placeholder",
                risk="safe",
                read_only=True,
                model_name="search_files",
                args_model=SearchFilesArgs,
                run=search_files,
            )
        )
    if not skip_set_reminder:
        registry.register(
            Handler(
                id="reminder.create_placeholder",
                risk="safe",
                read_only=False,
                model_name="set_reminder",
                args_model=SetReminderArgs,
                run=set_reminder,
            )
        )
