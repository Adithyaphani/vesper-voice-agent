"""LangChain / LangGraph implementation of `AgentBackend`.

Layer:
    Agent (Tier 3). Wraps LangChain's `create_agent` with `AsyncSqliteSaver`
    checkpointing and the three-layer middleware stack (`ToolErrorMiddleware`,
    `HumanInTheLoopMiddleware`, `ModelCallLimitMiddleware`).

Boundaries:
    - Implements `AgentBackend` (text-in, protocol-events-out). Never leaks
      LangChain messages or LangGraph interrupts to callers.
    - `SYSTEM_PROMPT` is model-facing runtime data; do not alter casually.
    - Prepends a `[<timestamp>]` header line to every user message rather than
      adding a second system message (`llama-server` rejects multiple system
      messages).

Feature flags:
    - None; serves as the Tier-3 LLM fallback behind `CompositeBackend` or
      directly in evals.

Concurrency:
    - Async-only (`astream`, `aget_state`, `alist`) on the daemon's single
      `asyncio` event loop. Never uses synchronous invoke calls.

Invariants:
    - `MAX_MODEL_CALLS = 8` caps LLM calls per turn (`exit_behavior="end"`).
    - `MAX_SESSION_TOKENS = 90_000` rolls over to a fresh session ID when
      estimated context (`chars // 4`) exceeds the guard threshold.
    - Refuses a new `run()` with `RuntimeError` if `pending_question(thread_id)`
      is non-`None`.
    - Sets and resets `current_turn_var` around every `_stream()` call.

Failure modes:
    - `openai.APIConnectionError`, `openai.APITimeoutError`, and
      `httpx.TransportError` are caught and yielded as a recoverable
      `EventType.ERROR` (`code="model_unavailable"`).
    - Tool exceptions are converted to error `ToolMessage`s by
      `ToolErrorMiddleware`.

Side effects:
    - Sends HTTP chat-completion requests to `cfg.llm.base_url`.
    - Reads/writes LangGraph checkpoints via `checkpointer`.

References:
    - Design v2.0.6 (`AgentBackend`), Phase 1 Step 7 Guide v1.2, ADR 0001.
"""

import json
import logging
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.runnables.config import RunnableConfig
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from langgraph.types import Checkpointer, Command

from vesper.agent.backend import AgentBackend
from vesper.secrets import get_secret

from ..config import Config
from ..handlers.ctx import Turn
from ..protocol import Event, EventType, error
from ..session_ids import SessionIds
from .adapters import current_turn_var
from .budget import budget_error_message, budget_ok, get_tool_budget
from .hitl import ask_user, hitl_middleware, parse_interrupt, respond_decision
from .middleware import ToolErrorMiddleware
from .models import (
    LOCAL_UNAVAILABLE_MESSAGE,
    CloudRedactionMiddleware,
    is_cloud_failure,
)

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are Vesper, a voice assistant that controls the user's computer only through the tools
provided to you.

- Answer in one or two short sentences; your answers will be spoken.
- Ask the user a question (ask_user) only when a required detail is missing and cannot be inferred. Never invent file paths, names or times.
- Each user message starts with the current date and time in square brackets. Use it for "today", "tomorrow" and similar.
- Never say you did something unless a tool result says so.
- To ask the user anything, you MUST call the ask_user tool. Never ask a question in plain text, and never end a plain-text reply with a question mark.
  Example: if a required detail is missing, output only a tool call like ask_user(question="What would you like to search for?") with no plain-text reply."""

MAX_MODEL_CALLS = 8
MAX_SESSION_TOKENS = 90_000


def llm_api_key(name: str = "llm") -> str:
    """Return the LLM API key from env/keyring, or `"none"` for local `llama-server`.

    Local `llama-server` ignores the API key, so a missing secret is not an
    error here even though `get_secret()` itself raises `RuntimeError`.
    """
    try:
        return get_secret(name)
    except RuntimeError:
        return "none"


def make_llm(cfg: Config) -> BaseChatModel:
    """Construct a `ChatOpenAI` client configured from `cfg.llm` with `max_retries=0` and usage streaming."""
    return ChatOpenAI(
        base_url=cfg.llm.base_url,
        api_key=llm_api_key(),
        model=cfg.llm.model,
        temperature=cfg.llm.temperature,
        timeout=cfg.llm.request_timeout_s,
        max_retries=0,
        stream_usage=True,
    )


def extract_usage_tokens(msg: Any) -> tuple[int | None, int | None]:
    """Extract `(prompt_tokens, completion_tokens)` from an `AIMessage` or `AIMessageChunk`."""
    prompt_toks: int | None = None
    comp_toks: int | None = None
    usage = getattr(msg, "usage_metadata", None)
    if isinstance(usage, dict):
        raw_in = usage.get("input_tokens")
        raw_out = usage.get("output_tokens")
        if raw_in is not None:
            prompt_toks = int(raw_in)
        if raw_out is not None:
            comp_toks = int(raw_out)
    if prompt_toks is None or comp_toks is None:
        rmeta = getattr(msg, "response_metadata", None)
        if isinstance(rmeta, dict):
            tusage = rmeta.get("token_usage") or rmeta.get("usage")
            if isinstance(tusage, dict):
                if prompt_toks is None:
                    raw_in = tusage.get("prompt_tokens")
                    if raw_in is None:
                        raw_in = tusage.get("input_tokens")
                    if raw_in is not None:
                        prompt_toks = int(raw_in)
                if comp_toks is None:
                    raw_out = tusage.get("completion_tokens")
                    if raw_out is None:
                        raw_out = tusage.get("output_tokens")
                    if raw_out is not None:
                        comp_toks = int(raw_out)
    return prompt_toks, comp_toks


def time_line(now: datetime | None = None) -> str:
    """Format the local date/time header prepended to each user message."""
    now = now or datetime.now().astimezone()
    return now.strftime("%A %d %B %Y, %H:%M, ") + (now.tzname() or "local time")


def summarize(text: str, limit: int = 80) -> str:
    """Collapse whitespace and truncate `text` to at most `limit` characters."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "..."


def _message_chars(msg: Any) -> int:
    total = 0
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        total += len(content)
    elif content:
        total += len(json.dumps(content, default=str))
    tool_calls = getattr(msg, "tool_calls", None)
    if tool_calls:
        total += len(json.dumps(tool_calls, default=str))
    return total


class LangChainBackend(AgentBackend):
    """`AgentBackend` implementation backed by LangChain `create_agent` and `AsyncSqliteSaver`."""

    def __init__(
        self,
        cfg: Config,
        tools: Sequence[BaseTool],
        checkpointer: Checkpointer,
        llm: BaseChatModel | None = None,
        clock=None,
        sessions: SessionIds | None = None,
        max_session_tokens: int | None = None,
        model_name: str = "local",
        is_cloud: bool = False,
        raise_on_unavailable: bool = False,
        blocked_tool_names: frozenset[str] = frozenset(),
    ):
        """Initialise the LangChain agent graph, middleware stack, and session guards.

        An optional zero-argument `clock` callable may be supplied for
        deterministic date headers in tests and evals.

        Args:
            cfg: Root configuration providing `cfg.llm` and `cfg.session` settings.
            tools: `Dispatcher`-wrapped LangChain tools (excluding `ask_user`,
                which is prepended automatically).
            checkpointer: Async LangGraph checkpointer (e.g. `AsyncSqliteSaver`).
            llm: Optional pre-built `BaseChatModel` (used by tests/evals).
            sessions: Optional `SessionIds` manager for size-guard rollovers.
            max_session_tokens: Approximate token ceiling (`chars // 4`) above
                which a new session thread is started; defaults to
                `cfg.session.max_session_tokens` (fallback `MAX_SESSION_TOKENS`).
        """
        self.cfg, self.checkpointer, self.clock = cfg, checkpointer, clock
        self.sessions = sessions
        self.model_name = model_name
        self.is_cloud = is_cloud
        self.raise_on_unavailable = raise_on_unavailable
        self.num_tools = len(tools) + 1
        self.max_session_tokens = (
            max_session_tokens
            if max_session_tokens is not None
            else getattr(cfg.session, "max_session_tokens", MAX_SESSION_TOKENS)
        )
        self._turns: dict[str, Turn] = {}
        middleware: list[AgentMiddleware[Any, Any]] = [
            ToolErrorMiddleware(),
            hitl_middleware(),
            ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS, exit_behavior="end"),
        ]
        if is_cloud and blocked_tool_names:
            middleware.insert(0, CloudRedactionMiddleware(blocked_tool_names))
        self.agent = create_agent(
            model=llm if llm else make_llm(cfg),
            # Put ask_user first so quantised local models reliably attend to it even with 13-25+ tools.
            tools=[ask_user, *tools],
            system_prompt=SYSTEM_PROMPT,
            middleware=middleware,
            checkpointer=checkpointer,
        )
        self._llm_instance = llm if llm else None
        self._middleware = middleware

    def rebuild_tools(self, tools: Sequence[BaseTool]) -> int:
        """Rebuild the agent graph with `tools` in stable order (`ask_user` first).

        Call only at a session boundary so active `llama.cpp` prompt caches
        are never invalidated mid-session.
        """
        self.num_tools = len(tools) + 1
        self.agent = create_agent(
            model=self._llm_instance if self._llm_instance else make_llm(self.cfg),
            tools=[ask_user, *tools],
            system_prompt=SYSTEM_PROMPT,
            middleware=self._middleware,
            checkpointer=self.checkpointer,
        )
        return self.num_tools

    # --- the AgentBackend interface ---------------
    async def run(
        self,
        turn_id: str,
        user_text: str,
        *,
        session_id: str | None = None,
        turn: Turn | None = None,
    ):
        """Start a turn, prepending a `[<timestamp>]` line, and stream protocol events.

        Raises:
            RuntimeError: If the target thread still has a pending `ask_user`
                interrupt.
        """
        thread_id = session_id or (turn.session_id if turn is not None else turn_id)

        # One run at a time per thread: never start a new turn while an interrupt is pending.
        if await self.pending_question(thread_id) is not None:
            raise RuntimeError(
                f"cannot start a new turn on thread {thread_id!r} while a question is pending"
            )

        # Tool-budget gate (Guide §3.5): refuse rather than silently dropping tools.
        if not budget_ok(self.cfg, self.num_tools):
            budget = get_tool_budget(self.cfg)
            profile = turn.profile if turn is not None else "core"
            msg = budget_error_message(self.num_tools, budget, profile=profile)
            log.warning(
                "tool_budget_exceeded: profile=%s visible=%d budget=%d",
                profile,
                self.num_tools,
                budget,
            )
            yield Event(type=EventType.ANSWER, data={"text": msg})
            return

        # Size guard: roll over to a fresh session above the token safety threshold.
        est_tokens = await self.estimate_tokens(thread_id)
        if est_tokens > self.max_session_tokens:
            old_tid = thread_id
            if self.sessions is not None:
                thread_id = self.sessions.new("size_guard")
            else:
                thread_id = f"s-{uuid.uuid4().hex[:12]}"
            log.info(
                "session_rolled: %s -> %s (est_tokens=%d > %d)",
                old_tid,
                thread_id,
                est_tokens,
                self.max_session_tokens,
                extra={
                    "data": {
                        "event": "session_rolled",
                        "prev": old_tid,
                        "session_id": thread_id,
                        "est_tokens": est_tokens,
                    }
                },
            )

        if turn is not None:
            turn.session_id = thread_id
            active_turn = turn
        else:
            active_turn = Turn(id=turn_id, session_id=thread_id, utterance=user_text)
        self._turns[turn_id] = active_turn

        message = f"[{time_line(self.clock() if self.clock else None)}]\n{user_text}"
        async for ev in self._stream(
            {"messages": [("user", message)]}, turn_id=turn_id, turn=active_turn
        ):
            yield ev

    async def resume(
        self,
        turn_id: str,
        reply: str | None,
        *,
        session_id: str | None = None,
    ):
        """Resume a paused `ask_user` interrupt via `respond_decision(reply)`."""
        saved = self._turns.get(turn_id)
        thread_id = session_id or (saved.session_id if saved is not None else turn_id)
        if saved is not None:
            saved.session_id = thread_id
            active_turn = saved
        else:
            active_turn = Turn(id=turn_id, session_id=thread_id)
        self._turns[turn_id] = active_turn

        command = Command(resume={"decisions": [respond_decision(reply)]})
        async for ev in self._stream(command, turn_id, turn=active_turn):
            yield ev

    async def pending_question(self, thread_id: str) -> str | None:
        """Return the unanswered `ask_user` question for `thread_id`, or `None`."""
        return await self._question(self._config(thread_id))

    async def record_router_turn(
        self, thread_id: str, user_text: str, assistant_text: str
    ) -> bool:
        """Append a router-handled turn to session memory without invoking the LLM.

        Returns `False` if the thread currently has a pending `ask_user`
        interrupt so parked HITL state is never disturbed.
        """
        if await self.pending_question(thread_id) is not None:
            return False
        user_msg = f"[{time_line(self.clock() if self.clock else None)}]\n{user_text}"
        await self.agent.aupdate_state(
            self._config(thread_id),
            {
                "messages": [
                    HumanMessage(content=user_msg),
                    AIMessage(content=assistant_text),
                ]
            },
        )
        return True

    async def estimate_tokens(self, thread_id: str) -> int:
        """Estimate thread context size as total message characters divided by 4."""
        state = await self.agent.aget_state(self._config(thread_id))
        messages = state.values.get("messages", []) if state and state.values else []
        return sum(_message_chars(m) for m in messages) // 4

    async def pending_threads(self) -> list[str]:
        """Thread (session) ids paused on an unanswered question. Used once at daemon start-up."""
        ids: list[str] = []
        async for item in self.checkpointer.alist(None):
            tid = item.config["configurable"]["thread_id"]
            if tid not in ids:
                ids.append(tid)
        return [t for t in ids if await self._question(self._config(t))]

    # --- internals ------------------
    @staticmethod
    def _config(thread_id: str, turn_id: str | None = None) -> RunnableConfig:
        cfg: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        if turn_id is not None:
            cfg["metadata"] = {"turn_id": turn_id}
        return cfg

    async def _question(self, config: RunnableConfig) -> str | None:
        state = await self.agent.aget_state(config)
        for task in state.tasks:
            for interruption in task.interrupts:
                return parse_interrupt(interruption.value).text
        return None

    def _event_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {"model": self.model_name}
        if self.is_cloud:
            meta["cloud"] = True
        return meta

    async def _stream(self, payload, turn_id: str, *, turn: Turn | None = None):
        active_turn = turn or Turn(id=turn_id)
        active_turn.model = self.model_name
        active_turn.is_cloud = self.is_cloud
        if active_turn.trace is not None:
            active_turn.trace.meta["agent_num_tools"] = self.num_tools
            active_turn.trace.meta["model"] = self.model_name
            if self.is_cloud:
                active_turn.trace.meta["cloud"] = True
        token = current_turn_var.set(active_turn)
        final_text, last_tool_result, asked = "", "", False
        upd_prompt_toks = 0
        upd_comp_toks = 0
        saw_upd_prompt = False
        saw_upd_comp = False
        stream_prompt_toks = 0
        stream_comp_toks = 0
        saw_stream_prompt = False
        saw_stream_comp = False
        try:
            async for mode, data in self.agent.astream(
                payload,
                self._config(active_turn.session_id, turn_id=turn_id),
                stream_mode=["updates", "messages"],
            ):
                if mode == "messages":
                    chunk, meta = data
                    if (
                        isinstance(chunk, AIMessageChunk)
                        and meta.get("langgraph_node") == "model"
                    ):
                        c_in, c_out = extract_usage_tokens(chunk)
                        if c_in is not None:
                            stream_prompt_toks += c_in
                            saw_stream_prompt = True
                        if c_out is not None:
                            stream_comp_toks += c_out
                            saw_stream_comp = True
                        if isinstance(chunk.content, str) and chunk.content:
                            yield Event(
                                type=EventType.TOKEN,
                                data={"text": chunk.content, **self._event_meta()},
                            )
                    continue
                for node, update in data.items():
                    if node == "__interrupt__":
                        asked = True
                        for interrupt in update:
                            yield Event(
                                type=EventType.ASK_USER,
                                data={
                                    "question": parse_interrupt(interrupt.value).text,
                                    **self._event_meta(),
                                },
                            )
                        continue
                    for msg in (
                        (update or {}).get("messages", [])
                        if isinstance(update, dict)
                        else []
                    ):
                        if isinstance(msg, AIMessage) and node == "model":
                            u_in, u_out = extract_usage_tokens(msg)
                            if u_in is not None:
                                upd_prompt_toks += u_in
                                saw_upd_prompt = True
                            if u_out is not None:
                                upd_comp_toks += u_out
                                saw_upd_comp = True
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
                                            **self._event_meta(),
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
                                    **self._event_meta(),
                                },
                            )
        except Exception as exc:
            if not is_cloud_failure(exc):
                raise
            if self.raise_on_unavailable:
                raise
            log.warning("model unavailable: %r", exc)
            yield error(
                None,
                "model_unavailable",
                LOCAL_UNAVAILABLE_MESSAGE,
                recoverable=True,
            )
            return
        finally:
            if active_turn.trace is not None:
                if saw_upd_prompt:
                    active_turn.trace.meta["prompt_tokens"] = (
                        int(active_turn.trace.meta.get("prompt_tokens", 0))
                        + upd_prompt_toks
                    )
                elif saw_stream_prompt:
                    active_turn.trace.meta["prompt_tokens"] = (
                        int(active_turn.trace.meta.get("prompt_tokens", 0))
                        + stream_prompt_toks
                    )
                if saw_upd_comp:
                    active_turn.trace.meta["completion_tokens"] = (
                        int(active_turn.trace.meta.get("completion_tokens", 0))
                        + upd_comp_toks
                    )
                elif saw_stream_comp:
                    active_turn.trace.meta["completion_tokens"] = (
                        int(active_turn.trace.meta.get("completion_tokens", 0))
                        + stream_comp_toks
                    )
            current_turn_var.reset(token)
            if not asked:
                self._turns.pop(turn_id, None)
        if not asked:
            answer = final_text.strip() or active_turn.last_summary or last_tool_result
            yield Event(
                type=EventType.ANSWER, data={"text": answer, **self._event_meta()}
            )
