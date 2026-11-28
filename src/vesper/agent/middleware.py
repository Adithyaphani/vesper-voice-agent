import logging

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

log = logging.getLogger("vesper.agent")


class ToolErrorMiddleware(AgentMiddleware):
    """By default an exception inside a tool ends the whole run. Turn it into a tool result
    the model can read, so one broken tool does not kill the turn."""

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except Exception as exc:
            log.exception("tool %s failed", request.tool_call["name"])
            return ToolMessage(
                content=f"Tool failed: {type(exc).__name__}: {exc}",
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
                status="error",
            )
