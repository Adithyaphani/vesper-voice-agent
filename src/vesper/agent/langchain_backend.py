import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import httpx
import openai
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.runnables.config import RunnableConfig
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from langgraph.types import Checkpointer, Command

from vesper.agent.backend import AgentBackend
from vesper.secrets import get_secret

from ..config import Config
from ..protocol import Event, EventType, error
from .hitl import ask_user, hitl_middleware, parse_interrupt, respond_decision
from .middleware import ToolErrorMiddleware

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are Vesper, a voice assistant that controls the user's computer only through the tools
provided to you.

- Answer in one or two short sentences; your answers will be spoken.
- Ask the user a question (ask_user) only when a required detail is missing and cannot be inferred. Never invent file paths, names or times.
- Each user message starts with the current date and time in square brackets. Use it for "today", "tomorrow" and similar.
- Never say you did something unless a tool result says so.
- To ask the user anything, you MUST call the ask_user tool. Never ask a question in plain text, and never end a plain-text reply with a question mark."""

MAX_MODEL_CALLS = 8


def llm_api_key(name: str = "llm") -> str:
    """The key for a hosted model, from the kerying or LLM_API_KEY. Local llama-server needs none
    and ignores the value, so a missing secret is not an error here (get_secret itself raises)."""
    try:
        return get_secret(name)
    except RuntimeError:
        return "none"


def make_llm(cfg: Config) -> BaseChatModel:
    return ChatOpenAI(
        base_url=cfg.llm.base_url,
        api_key=llm_api_key(),
        model=cfg.llm.model,
        temperature=cfg.llm.temperature,
        timeout=cfg.llm.request_timeout_s,
        max_retries=0,
    )


def time_line(now: datetime | None = None) -> str:
    now = now or datetime.now().astimezone()
    return now.strftime("%A %d %B %Y, %H:%M, ") + (now.tzname() or "local time")


def summarize(text: str, limit: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "..."


class LangChainBackend(AgentBackend):
    def __init__(
        self,
        cfg: Config,
        tools: Sequence[BaseTool],
        checkpointer: Checkpointer,
        llm: BaseChatModel | None = None,
        clock=None,
    ):
        self.cfg, self.checkpointer, self.clock = cfg, checkpointer, clock
        middleware: list[AgentMiddleware[Any, Any]] = [
            ToolErrorMiddleware(),
            hitl_middleware(),
            ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS, exit_behavior="end"),
        ]
        self.agent = create_agent(
            model=llm if llm else make_llm(cfg),
            tools=[*tools, ask_user],
            system_prompt=SYSTEM_PROMPT,
            middleware=middleware,
            checkpointer=checkpointer,
        )

    # --- the AgentBackend interface ---------------
    async def run(self, turn_id: str, user_text: str):
        message = f"[{time_line(self.clock() if self.clock else None)}]\n{user_text}"
        async for ev in self._stream(
            {"messages": [("user", message)]}, turn_id=turn_id
        ):
            yield ev

    async def resume(self, turn_id, reply):
        command = Command(resume={"decisions": [respond_decision(reply)]})
        async for ev in self._stream(command, turn_id):
            yield ev

    async def pending_question(self, turn_id) -> str | None:
        return await self._question(self._config(turn_id))

    async def pending_threads(self) -> list[str]:
        """Thread ids that are paused on an unanswered question. Used once at daemon start-up."""
        ids: list[str] = []
        async for item in self.checkpointer.alist(None):
            tid = item.config["configurable"]["thread_id"]
            if tid not in ids:
                ids.append(tid)
        return [t for t in ids if await self._question(self._config(t))]

    # --- internals ------------------
    @staticmethod
    def _config(thread_id: str) -> RunnableConfig:
        return {"configurable": {"thread_id": thread_id}}

    async def _question(self, config) -> str | None:
        state = await self.agent.aget_state(config)
        for task in state.tasks:
            for interruption in task.interrupts:
                return parse_interrupt(interruption.value).text
        return None

    async def _stream(self, payload, turn_id):
        final_text, last_tool_result, asked = "", "", False
        try:
            async for mode, data in self.agent.astream(
                payload, self._config(turn_id), stream_mode=["updates", "messages"]
            ):
                if mode == "messages":
                    chunk, meta = data
                    if (
                        isinstance(chunk, AIMessageChunk)
                        and isinstance(chunk.content, str)
                        and chunk.content
                        and meta.get("langgraph_node") == "model"
                    ):
                        yield Event(type=EventType.TOKEN, data={"text": chunk.content})
                    continue
                for node, update in data.items():
                    if node == "__interrupt__":
                        asked = True
                        for interrupt in update:
                            yield Event(
                                type=EventType.ASK_USER,
                                data={
                                    "question": parse_interrupt(interrupt.value).text
                                },
                            )
                        continue
                    for msg in (
                        (update or {}).get("messages", [])
                        if isinstance(update, dict)
                        else []
                    ):
                        if isinstance(msg, AIMessage) and node == "model":
                            final_text = (
                                msg.content
                                if isinstance(msg.content, str)
                                else final_text
                            )
                            for call in msg.tool_calls:
                                if call["name"] != "ask_user":
                                    yield Event(
                                        type=EventType.TOOL_STARTED,
                                        data={
                                            "tool": call["name"],
                                            "args_summary": summarize(call["args"]),
                                        },
                                    )
                        elif isinstance(msg, ToolMessage) and msg.name != "ask_user":
                            ok = msg.status != "error"
                            if ok and msg.content:
                                last_tool_result = str(msg.content)
                            yield Event(
                                type=EventType.TOOL_FINISHED,
                                data={
                                    "tool": msg.name,
                                    "ok": ok,
                                    "result_summary": summarize(msg.content),
                                },
                            )
        except (
            openai.APIConnectionError,
            openai.APITimeoutError,
            httpx.TransportError,
        ) as exc:
            log.warning("model unavailable: %r", exc)
            yield error(
                None,
                "model_unavailable",
                "The local model is not responding.",
                recoverable=True,
            )
            return
        if not asked:
            answer = final_text.strip() or last_tool_result
            yield Event(type=EventType.ANSWER, data={"text": answer})
