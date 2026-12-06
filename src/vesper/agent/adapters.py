from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from ..handlers.ctx import Turn
from ..handlers.dispatcher import Dispatcher
from ..handlers.registry import Handler, Registry

current_turn_var: ContextVar[Turn | None] = ContextVar("current_turn", default=None)


class _EmptyArgs(BaseModel):
    """Empty Pydantic schema for zero-argument handlers."""


def current_turn() -> Turn:
    turn = current_turn_var.get()
    if turn is None:
        raise RuntimeError("No active Turn in context")
    return turn


def to_langchain(
    h: Handler,
    registry: Registry,
    dispatcher: Dispatcher,
    get_turn: Callable[[], Turn] = current_turn,
) -> StructuredTool:
    """Wrap a registry Handler as a LangChain StructuredTool routed through Dispatcher."""

    async def run(**args: Any) -> str:
        result = await dispatcher.call(h.id, args, turn=get_turn())
        return result.for_model()

    return StructuredTool.from_function(
        coroutine=run,
        name=registry.model_name(h),
        description=h.description or h.id,
        args_schema=h.args_model or _EmptyArgs,
    )


def tools_for_profile(
    registry: Registry,
    dispatcher: Dispatcher,
    profile: str = "core",
    get_turn: Callable[[], Turn] = current_turn,
) -> list[StructuredTool]:
    """Build LangChain tools for every agent-visible handler in `profile`."""
    return [
        to_langchain(h, registry, dispatcher, get_turn)
        for h in registry.agent_tools_for_profile(profile)
    ]
