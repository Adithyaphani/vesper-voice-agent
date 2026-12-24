"""Model table, cloud fallback routing, and `local_only` / `deny_tools` enforcement.

Layer:
    Agent / Model Routing (Phase 3 Guide §5.1–§5.3). Resolves `[profiles.*]`
    to `[models.*]`, validates cloud credentials at start-up, strips
    `local_only` and `deny_tools` handlers before building cloud tool lists,
    enforces per-model circuit breakers and `daily_token_cap`, and performs
    one-way cloud-to-local fallback on outage.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import openai
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI

from ..config import VALID_PROFILES, Config, ModelConfig, ProfileConfig
from ..handlers.ctx import Turn
from ..handlers.registry import Handler, Registry
from ..protocol import Event, EventType
from ..secrets import get_secret
from .backend import AgentBackend
from .breaker import Breaker

log = logging.getLogger(__name__)

CLOUD_DEFAULT_DENY_TOOLS: frozenset[str] = frozenset({"clipboard.read"})
CLOUD_FALLBACK_NOTICE = "the cloud model is unavailable, using the local one"
LOCAL_UNAVAILABLE_MESSAGE = "the local model is not running"

_CLOUD_FAILURE_TYPES: tuple[type[BaseException], ...] = (
    openai.APIConnectionError,
    openai.APITimeoutError,
    openai.InternalServerError,
    openai.AuthenticationError,
    openai.PermissionDeniedError,
    openai.RateLimitError,
    httpx.TransportError,
    httpx.HTTPStatusError,
    TimeoutError,
    ConnectionError,
    OSError,
)


def is_cloud_failure(exc: BaseException) -> bool:
    """Return `True` if `exc` represents a cloud outage, timeout, auth, or rate-limit failure."""
    if isinstance(exc, _CLOUD_FAILURE_TYPES):
        return True
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code >= 500 or exc.status_code in (401, 403, 408, 429)
    return False


def effective_deny_tools(
    model_cfg: ModelConfig,
    profile_cfg: ProfileConfig | None = None,
) -> frozenset[str]:
    """Return the combined `deny_tools` set for `model_cfg` and `profile_cfg`."""
    denied: set[str] = set(model_cfg.deny_tools)
    if profile_cfg is not None:
        denied.update(profile_cfg.deny_tools)
    if model_cfg.is_cloud:
        denied.update(CLOUD_DEFAULT_DENY_TOOLS)
    return frozenset(denied)


def filter_handlers_for_model(
    handlers: Sequence[Handler],
    model_cfg: ModelConfig,
    profile_cfg: ProfileConfig | None = None,
) -> list[Handler]:
    """Strip `local_only` (for cloud) and `deny_tools` handlers before building a tool list."""
    denied = effective_deny_tools(model_cfg, profile_cfg)
    out: list[Handler] = []
    for h in handlers:
        if h.id in denied:
            continue
        if model_cfg.is_cloud and h.local_only:
            continue
        out.append(h)
    return out


def blocked_model_tool_names(
    registry: Registry,
    model_cfg: ModelConfig,
    profile_cfg: ProfileConfig | None = None,
) -> frozenset[str]:
    """Return all LLM tool names blocked for `model_cfg` (`local_only` + `deny_tools`)."""
    denied = effective_deny_tools(model_cfg, profile_cfg)
    names: set[str] = {tid.replace(".", "_") for tid in denied}
    for h in registry.all():
        if h.id in denied or (model_cfg.is_cloud and h.local_only):
            names.add(Registry.model_name(h))
    return frozenset(names)


def filter_cloud_messages(
    messages: Sequence[BaseMessage],
    blocked_tool_names: frozenset[str],
) -> list[BaseMessage]:
    """Drop whole turns (request, tool calls, results, reply) that touched a blocked tool."""
    if not blocked_tool_names:
        return list(messages)
    prefix: list[BaseMessage] = []
    turns: list[list[BaseMessage]] = []
    for msg in messages:
        if isinstance(msg, HumanMessage):
            turns.append([msg])
        elif turns:
            turns[-1].append(msg)
        else:
            prefix.append(msg)

    kept: list[BaseMessage] = list(prefix)
    for group in turns:
        blocked = False
        for msg in group:
            if isinstance(msg, ToolMessage) and msg.name in blocked_tool_names:
                blocked = True
                break
            if isinstance(msg, AIMessage):
                for call in msg.tool_calls or ():
                    if call.get("name") in blocked_tool_names:
                        blocked = True
                        break
                if blocked:
                    break
        if not blocked:
            kept.extend(group)
    return kept


class CloudRedactionMiddleware(AgentMiddleware[Any, Any]):
    """Strips prior turns containing `local_only` or `deny_tools` content before cloud calls."""

    def __init__(self, blocked_tool_names: frozenset[str]) -> None:
        """Initialise middleware with the set of model tool names to redact from cloud history."""
        super().__init__()
        self.blocked_tool_names = blocked_tool_names

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        """Filter blocked turns out of `request.messages` before invoking the sync model."""
        filtered = filter_cloud_messages(request.messages, self.blocked_tool_names)
        return handler(request.override(messages=filtered))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        """Filter blocked turns out of `request.messages` before invoking the async model."""
        filtered = filter_cloud_messages(request.messages, self.blocked_tool_names)
        return await handler(request.override(messages=filtered))


def resolve_model_api_key(
    model_name: str,
    model_cfg: ModelConfig,
    *,
    secret_getter: Callable[[str], str] = get_secret,
) -> str:
    """Return the API key for `model_name`, raising `RuntimeError` if a cloud key is missing."""
    if not model_cfg.is_cloud:
        try:
            return secret_getter(model_cfg.api_key_secret or "llm")
        except RuntimeError:
            return "none"
    if model_cfg.auth == "adc":
        adc_env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if adc_env and Path(adc_env).expanduser().exists():
            return "adc"
        default_adc = Path(
            "~/.config/gcloud/application_default_credentials.json"
        ).expanduser()
        if default_adc.exists():
            return "adc"
        raise RuntimeError(
            f"Cloud model {model_name!r} uses ADC auth, but no Application Default "
            "Credentials file was found; refusing to fall back silently."
        )
    secret_name = model_cfg.api_key_secret or model_name
    try:
        key = secret_getter(secret_name)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cloud model {model_name!r} is missing its API key "
            f"(keyring 'vesper/{secret_name}' or env '{secret_name.upper()}_API_KEY'); "
            "refusing to fall back silently."
        ) from exc
    if not key or not key.strip():
        raise RuntimeError(
            f"Cloud model {model_name!r} has an empty API key "
            f"(keyring 'vesper/{secret_name}'); refusing to fall back silently."
        )
    return key.strip()


def validate_configured_models(
    cfg: Config,
    *,
    secret_getter: Callable[[str], str] = get_secret,
) -> None:
    """Validate that every profile's configured model exists and has credentials at start-up."""
    models = cfg.models.all_models()
    for profile_name in VALID_PROFILES:
        prof = cfg.profiles.get(profile_name)
        mcfg = models.get(prof.model)
        if mcfg is None:
            raise RuntimeError(
                f"Profile {profile_name!r} references unknown model {prof.model!r}."
            )
        if mcfg.is_cloud:
            resolve_model_api_key(prof.model, mcfg, secret_getter=secret_getter)


def make_chat_model(
    cfg: Config,
    model_name: str,
    model_cfg: ModelConfig,
    *,
    secret_getter: Callable[[str], str] = get_secret,
) -> BaseChatModel:
    """Construct a `BaseChatModel` for `model_name` from `model_cfg`."""
    api_key = resolve_model_api_key(model_name, model_cfg, secret_getter=secret_getter)
    temp = (
        model_cfg.temperature
        if model_cfg.temperature is not None
        else cfg.llm.temperature
    )
    timeout = (
        model_cfg.request_timeout_s
        if model_cfg.request_timeout_s is not None
        else cfg.llm.request_timeout_s
    )
    model_id = model_cfg.model or cfg.llm.model
    return ChatOpenAI(
        base_url=model_cfg.base_url,
        api_key=api_key,
        model=model_id,
        temperature=temp,
        timeout=timeout,
        max_retries=0,
        stream_usage=True,
    )


class ModelTable:
    """Holds per-model breakers, daily token counters, and profile-to-model lookup."""

    def __init__(
        self,
        cfg: Config,
        *,
        clock: Callable[[], float] = time.monotonic,
        date_clock: Callable[[], str] | None = None,
    ) -> None:
        """Initialise the model table with optional monotonic and date clocks for tests."""
        self.cfg = cfg
        self._clock = clock
        self._date_clock = date_clock or (
            lambda: datetime.now().astimezone().date().isoformat()
        )
        self._breakers: dict[str, Breaker] = {}
        self._daily_tokens: dict[tuple[str, str], int] = {}

    def model_for_profile(self, profile: str) -> tuple[str, ModelConfig]:
        """Return `(model_name, ModelConfig)` configured for `profile`."""
        prof = self.cfg.profiles.get(profile)
        mcfg = self.cfg.models.get(prof.model)
        if mcfg is None:
            raise RuntimeError(
                f"Profile {profile!r} references unknown model {prof.model!r}."
            )
        return prof.model, mcfg

    def breaker_for(self, model_name: str) -> Breaker:
        """Return the circuit `Breaker` for `model_name`, creating one on first access."""
        brk = self._breakers.get(model_name)
        if brk is None:
            brk = Breaker(clock=self._clock)
            self._breakers[model_name] = brk
        return brk

    def daily_tokens(self, model_name: str) -> int:
        """Return total tokens recorded today for `model_name`."""
        return self._daily_tokens.get((model_name, self._date_clock()), 0)

    def record_tokens(self, model_name: str, tokens: int) -> int:
        """Add `tokens` to today's counter for `model_name` and return the new total."""
        if tokens <= 0:
            return self.daily_tokens(model_name)
        key = (model_name, self._date_clock())
        total = self._daily_tokens.get(key, 0) + int(tokens)
        self._daily_tokens[key] = total
        return total

    def cap_reached(self, model_name: str) -> bool:
        """Return `True` when `model_name` has reached its configured `daily_token_cap`."""
        mcfg = self.cfg.models.get(model_name)
        if mcfg is None or mcfg.daily_token_cap is None:
            return False
        return self.daily_tokens(model_name) >= mcfg.daily_token_cap

    def allow_cloud(self, model_name: str) -> bool:
        """Return `True` if a call may go to cloud `model_name` (cap not hit and breaker allows)."""
        if self.cap_reached(model_name):
            return False
        return self.breaker_for(model_name).allow()


def _prepend_fallback_notice(text: str) -> str:
    body = text.strip()
    if not body:
        return f"{CLOUD_FALLBACK_NOTICE}."
    if CLOUD_FALLBACK_NOTICE in body.lower():
        return body
    return f"{CLOUD_FALLBACK_NOTICE.capitalize()}. {body}"


class ModelRoutingBackend(AgentBackend):
    """Routes turns to the profile's model with one-way cloud-to-local fallback."""

    def __init__(
        self,
        cfg: Config,
        local_backend: Any,
        *,
        cloud_backends: dict[str, Any] | None = None,
        table: ModelTable | None = None,
    ) -> None:
        """Initialise routing over `local_backend` and optional named `cloud_backends`."""
        self.cfg = cfg
        self.local_backend = local_backend
        self.cloud_backends: dict[str, Any] = dict(cloud_backends or {})
        self.table = table or ModelTable(cfg)
        self._active_backend: dict[str, Any] = {}

    def _backend_for(self, model_name: str) -> Any:
        if model_name == "local":
            return self.local_backend
        return self.cloud_backends.get(model_name)

    async def run(
        self,
        turn_id: str,
        user_text: str,
        *,
        session_id: str | None = None,
        turn: Turn | None = None,
    ) -> AsyncIterator[Event]:
        """Run a turn on the profile's model, falling back one-way to local on cloud outage."""
        active_turn = turn or Turn(id=turn_id, session_id=session_id or turn_id)
        profile_cfg = self.cfg.profiles.get(active_turn.profile)
        model_name, model_cfg = self.table.model_for_profile(active_turn.profile)
        local_cfg = self.cfg.models.local

        # One-way rule: a local-profile turn never escalates to the cloud.
        if not model_cfg.is_cloud:
            active_turn.model = model_name
            active_turn.is_cloud = False
            active_turn.deny_tools = effective_deny_tools(model_cfg, profile_cfg)
            self._active_backend[active_turn.session_id] = self.local_backend
            async for ev in self._run_on(
                self.local_backend,
                turn_id,
                user_text,
                session_id=session_id,
                turn=active_turn,
                model_name=model_name,
                is_cloud=False,
                notice=False,
            ):
                yield ev
            return

        cloud_backend = self._backend_for(model_name)
        if cloud_backend is None or not self.table.allow_cloud(model_name):
            active_turn.model = "local"
            active_turn.is_cloud = False
            active_turn.deny_tools = effective_deny_tools(local_cfg, profile_cfg)
            self._active_backend[active_turn.session_id] = self.local_backend
            async for ev in self._run_on(
                self.local_backend,
                turn_id,
                user_text,
                session_id=session_id,
                turn=active_turn,
                model_name="local",
                is_cloud=False,
                notice=True,
            ):
                yield ev
            return

        # Cloud path: never retry on cloud if it fails mid-turn; finish on local.
        active_turn.model = model_name
        active_turn.is_cloud = True
        active_turn.deny_tools = effective_deny_tools(model_cfg, profile_cfg)
        self._active_backend[active_turn.session_id] = cloud_backend
        breaker = self.table.breaker_for(model_name)
        before_tokens = self._trace_tokens(active_turn)
        completed_tools: list[tuple[str, bool, str]] = []
        try:
            async for ev in self._run_on(
                cloud_backend,
                turn_id,
                user_text,
                session_id=session_id,
                turn=active_turn,
                model_name=model_name,
                is_cloud=True,
                notice=False,
            ):
                if ev.type == EventType.TOOL_FINISHED:
                    completed_tools.append(
                        (
                            str(ev.data.get("tool", "")),
                            bool(ev.data.get("ok", False)),
                            str(ev.data.get("result_summary", "")),
                        )
                    )
                yield ev
        except Exception as exc:
            if not is_cloud_failure(exc):
                raise
            log.warning(
                "cloud model %r failed (%r); falling back to local model",
                model_name,
                exc,
            )
            breaker.failure()
            active_turn.model = "local"
            active_turn.is_cloud = False
            active_turn.deny_tools = effective_deny_tools(local_cfg, profile_cfg)
            self._active_backend[active_turn.session_id] = self.local_backend
            fallback_text = user_text
            if completed_tools:
                lines = [
                    f"- {tname}: ok={ok}, result={summary}"
                    for tname, ok, summary in completed_tools
                ]
                fallback_text = (
                    "The previous cloud attempt already ran these tools for the user's request:\n"
                    + "\n".join(lines)
                    + "\nDo not re-run already-completed actions. Reply concisely to the user "
                    f"using those completed results.\nOriginal request: {user_text}"
                )
            async for ev in self._run_on(
                self.local_backend,
                turn_id,
                fallback_text,
                session_id=session_id,
                turn=active_turn,
                model_name="local",
                is_cloud=False,
                notice=True,
            ):
                yield ev
            return

        breaker.success()
        after_tokens = self._trace_tokens(active_turn)
        if after_tokens > before_tokens:
            self.table.record_tokens(model_name, after_tokens - before_tokens)

    @staticmethod
    def _trace_tokens(turn: Turn) -> int:
        if turn.trace is None:
            return 0
        p = int(turn.trace.meta.get("prompt_tokens", 0) or 0)
        c = int(turn.trace.meta.get("completion_tokens", 0) or 0)
        return p + c

    async def _run_on(
        self,
        backend: Any,
        turn_id: str,
        user_text: str,
        *,
        session_id: str | None,
        turn: Turn,
        model_name: str,
        is_cloud: bool,
        notice: bool,
    ) -> AsyncIterator[Event]:
        noticed = False
        async for ev in backend.run(
            turn_id, user_text, session_id=session_id, turn=turn
        ):
            data = dict(ev.data)
            if ev.type in (
                EventType.ANSWER,
                EventType.TOKEN,
                EventType.TOOL_STARTED,
                EventType.TOOL_FINISHED,
                EventType.ASK_USER,
            ):
                data["model"] = model_name
                if is_cloud:
                    data["cloud"] = True
                else:
                    data.pop("cloud", None)
            if notice and not noticed and ev.type == EventType.ANSWER:
                data["text"] = _prepend_fallback_notice(str(data.get("text", "")))
                noticed = True
            yield Event(type=ev.type, data=data, turn_id=ev.turn_id)

    async def resume(
        self, turn_id: str, reply: str | None, *, session_id: str | None = None
    ) -> AsyncIterator[Event]:
        """Resume a paused turn on whichever backend owns `session_id` (default local)."""
        tid = session_id or turn_id
        backend = self._active_backend.get(tid, self.local_backend)
        async for ev in backend.resume(turn_id, reply, session_id=session_id):
            yield ev

    async def pending_question(self, turn_id: str) -> str | None:
        """Return any pending `ask_user` question on local or cloud backends."""
        q = await self.local_backend.pending_question(turn_id)
        if q is not None:
            return q
        for cb in self.cloud_backends.values():
            q = await cb.pending_question(turn_id)
            if q is not None:
                return q
        return None

    async def pending_threads(self) -> list[str]:
        """Return all thread IDs paused on `ask_user` across local and cloud backends."""
        seen: list[str] = list(await self.local_backend.pending_threads())
        for cb in self.cloud_backends.values():
            for tid in await cb.pending_threads():
                if tid not in seen:
                    seen.append(tid)
        return seen

    async def record_router_turn(
        self,
        session_id: str,
        user_text: str,
        assistant_summary: str,
    ) -> None:
        """Forward router-turn memory recording to the local backend."""
        fn = getattr(self.local_backend, "record_router_turn", None)
        if fn is not None:
            await fn(session_id, user_text, assistant_summary)

    def rebuild_tools(self, tools: Sequence[Any]) -> int:
        """Forward tool rebuild to the local backend."""
        return self.local_backend.rebuild_tools(tools)
