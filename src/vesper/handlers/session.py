"""Session lifecycle handlers (Phase 2 Step 2)."""

from collections.abc import Callable

from ..session_ids import SessionIds
from .ctx import HandlerContext
from .registry import Handler, Registry
from .result import Result


def register_session_handlers(
    registry: Registry,
    sessions: SessionIds,
    *,
    on_new: Callable[[], None] | None = None,
    on_command_start: Callable[[], bool] | None = None,
    on_command_end: Callable[[], None] | None = None,
) -> None:
    """Register `session.new` and optional command-session handlers (router/command only)."""

    async def session_new(ctx: HandlerContext) -> Result:
        """Start a fresh conversation session."""
        sid = sessions.new("user_command")
        if on_new is not None:
            on_new()
        return Result(
            ok=True,
            summary="Started a new conversation.",
            data={"session_id": sid},
        )

    registry.register(
        Handler(
            id="session.new",
            risk="safe",
            read_only=False,
            agent_visible=False,
            profiles=("core",),
            run=session_new,
        )
    )

    if on_command_start is not None or on_command_end is not None:

        async def command_start(ctx: HandlerContext) -> Result:
            if on_command_start is None or not on_command_start():
                return Result.error_("Command mode is currently disabled.")
            return Result(ok=True, summary="Command mode started.")

        async def command_end(ctx: HandlerContext) -> Result:
            if on_command_end is not None:
                on_command_end()
            return Result(ok=True, summary="Ended command mode.")

        registry.register(
            Handler(
                id="session.command_start",
                risk="safe",
                read_only=False,
                agent_visible=False,
                profiles=("core",),
                run=command_start,
            )
        )
        registry.register(
            Handler(
                id="session.command_end",
                risk="safe",
                read_only=False,
                agent_visible=False,
                profiles=("core",),
                run=command_end,
            )
        )
