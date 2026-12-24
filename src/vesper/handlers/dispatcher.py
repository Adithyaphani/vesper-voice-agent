"""Single tool-call execution gate (`Dispatcher`) shared by router and agent.

Layer:
    Handlers / Dispatcher. Enforces profile membership, `background` profile
    read-only+safe restrictions, `privileged` refusal, Pydantic argument
    validation, optional speaker verification on destructive calls, risk and
    untrusted-output confirmation policy, per-handler timeouts, undo logging,
    and audit logging.

Boundaries:
    - Every tool invocation from both the deterministic router and the LLM
      agent MUST go through `Dispatcher.call()`; nothing may call
      `Handler.run` directly.
    - Does not know whether the caller is the router or `LangChainBackend`.

Feature flags:
    - Speaker verification on `risk == "destructive"` runs only when
      `speaker_verify_enabled` (`features.speaker_verify`) is `True` and a
      `verify_speaker` callable is supplied (ADR 0005).

Concurrency:
    - Async-only on the daemon's single `asyncio` event loop. Wraps each
      handler call in `asyncio.timeout(h.timeout_s)` and binds the timeout
      context manager to `HandlerContext` so human prompts pause the clock.

Invariants:
    - `read_only` != `safe`: `background` profile runs only handlers with
      `h.read_only and h.risk == "safe"`.
    - `risk == "privileged"` is always refused by voice.
    - Confirmation is required when `h.risk == "destructive"` OR when
      `turn.saw_untrusted and h.risk != "safe"`.
    - Handlers with `untrusted_output=True` set `turn.saw_untrusted = True`
      for the rest of the turn.
    - Reversible successes with `result.inverse` push to `UndoLog` and emit
      `EventType.ACTION_DONE` (unless `record_undo=False`, as during undo).

Failure modes:
    - `TimeoutError`, `PromptAborted`, and any `Exception` inside `h.run` are
      caught and converted into `Result.error_(...)` — a handler can never
      kill the daemon.
    - SQLite errors in `UndoLog.push` or `AuditLog.write` are logged and emit
      `EventType.HEALTH(component="db", status="degraded")` rather than
      failing the user's completed action.

Side effects:
    - Executes the target handler, writes to `audit` and `undo_log` tables in
      `vesper.db`, and emits `ACTION_DONE` / `HEALTH` events on `EventBus`.

References:
    - Design v2.0.6 (Single tool-call path & Risk classes), Phase 2 Guide
      v2.0.6 (§1, §12.2), ADR 0005.
"""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from ..bus import EventBus
from ..config import FilesConfig
from ..prompts import PromptAborted, Prompts
from ..protocol import Event, EventType, action_done
from .audit import AuditLog
from .ctx import HandlerContext, Turn
from .registry import Handler, Registry, expand_profile
from .result import Result
from .undo import UndoLog
from .validators import (
    ArgRefused,
    UrlPolicy,
    extract_url_host,
    resolve_host_async,
    validate_path,
    validate_url,
)

log = logging.getLogger(__name__)


class Dispatcher:
    """Single door for executing every handler (from both router and agent)."""

    def __init__(
        self,
        registry: Registry,
        prompts: Prompts,
        bus: EventBus,
        audit: AuditLog,
        undo: UndoLog,
        *,
        clock: Callable[[], datetime] | None = None,
        confirm_s: float = 15.0,
        select_s: float = 15.0,
        ask_s: float = 15.0,
        verify_speaker: Callable[[Turn], Awaitable[bool]] | None = None,
        speaker_verify_enabled: bool = False,
        files_cfg: FilesConfig | None = None,
        url_resolver: Callable[[str], Sequence[str] | Awaitable[Sequence[str]]]
        | None = None,
    ):
        """Initialise the dispatcher with policy dependencies and prompt timeouts (seconds)."""
        self.registry = registry
        self.prompts = prompts
        self.bus = bus
        self.audit = audit
        self.undo = undo
        self.clock = clock
        self.confirm_s = confirm_s
        self.select_s = select_s
        self.ask_s = ask_s
        self.verify_speaker = verify_speaker
        self.speaker_verify_enabled = speaker_verify_enabled
        self.files_cfg = files_cfg or FilesConfig()
        self._url_resolver = url_resolver
        self._visited_domains: dict[str, set[str]] = {}

    async def call(
        self,
        tool_id: str,
        args: dict[str, Any],
        turn: Turn,
        *,
        record_undo: bool = True,
    ) -> Result:
        """Execute `tool_id` through all safety, validation, timeout, undo, and audit gates.

        Args:
            tool_id: Canonical handler ID in `Registry`.
            args: Raw argument dict (validated against `args_model` if set).
            turn: Active `Turn` context.
            record_undo: Whether to push `Result.inverse` to `UndoLog` and
                emit `ACTION_DONE` (set `False` when replaying an undo).

        Returns:
            Handler `Result` (never raises for handler errors, timeouts, or
            policy refusals).
        """
        h = self.registry.get(tool_id)
        if h is None:
            return Result.error_("I don't have that tool")
        if not any(p in h.profiles for p in expand_profile(turn.profile)):
            return await self._refuse(turn, h, args, "not available in this profile")
        if turn.profile == "background" and not (h.read_only and h.risk == "safe"):
            return await self._refuse(
                turn, h, args, "background runs may only use read-only safe tools"
            )
        if h.risk == "privileged":
            return await self._refuse(turn, h, args, "not available by voice")
        if (turn.is_cloud and h.local_only) or h.id in turn.deny_tools:
            reason = (
                "not available for cloud models"
                if turn.is_cloud
                else "tool is denied for this model"
            )
            return await self._refuse(turn, h, args, reason)
        if not h.read_only and h.id in turn.completed_writes:
            log.info(
                "skipping duplicate write tool after fallback",
                extra={"data": {"tool": h.id, "turn_id": turn.id}},
            )
            return Result(ok=True, summary=turn.completed_writes[h.id])
        if turn.is_cloud and (h.local_only or h.id in turn.deny_tools):
            return await self._refuse(turn, h, args, "not available for cloud models")
        if not turn.is_cloud and h.id in turn.deny_tools:
            return await self._refuse(turn, h, args, "tool is denied for this model")

        validated_args = dict(args)
        if h.args_model is not None:
            try:
                validated_args = h.args_model(**args).model_dump()
            except ValidationError as exc:
                res = Result.error_(f"Invalid arguments: {exc.errors()[0]['msg']}")
                await self._write_audit(turn, h, args, res, refused="invalid_args")
                return res

        first_visit_hosts: list[str] = []
        if h.typed_args:
            for arg_name, kind in h.typed_args.items():
                val = validated_args.get(arg_name)
                if val is None:
                    continue
                if kind == "url":
                    policy = UrlPolicy(allow_http=h.allow_http, domains=h.url_domains)
                    try:
                        pre_norm = validate_url(val, policy, resolve=None)
                        host = extract_url_host(pre_norm)
                        if self._url_resolver is not None:
                            raw_addrs = self._url_resolver(host)
                            addrs = (
                                await raw_addrs
                                if inspect.isawaitable(raw_addrs)
                                else raw_addrs
                            )
                        else:
                            addrs = await resolve_host_async(host)
                        norm_url = validate_url(
                            val, policy, resolve=lambda _h, _a=addrs: _a
                        )
                    except ArgRefused:
                        return await self._refuse(
                            turn, h, validated_args, "that address is not allowed"
                        )
                    validated_args[arg_name] = norm_url
                    visited = self._visited_domains.setdefault(turn.session_id, set())
                    if host not in visited and host not in first_visit_hosts:
                        first_visit_hosts.append(host)
                elif kind == "path":
                    roots = [*self.files_cfg.allowed_roots, *h.path_roots]
                    try:
                        real = validate_path(
                            val,
                            roots,
                            self.files_cfg.deny_paths,
                            self.files_cfg.deny_names,
                            must_exist=h.read_only,
                        )
                    except ArgRefused:
                        return await self._refuse(
                            turn, h, validated_args, "that path is not allowed"
                        )
                    validated_args[arg_name] = str(real)

        if (
            self.speaker_verify_enabled
            and h.risk == "destructive"
            and self.verify_speaker is not None
        ):
            verified = await self.verify_speaker(turn)
            if not verified:
                return await self._refuse(
                    turn, h, validated_args, "speaker not verified"
                )

        ctx = HandlerContext(
            turn=turn,
            prompts=self.prompts,
            bus=self.bus,
            clock=self.clock,
            handler=h,
            confirm_s=self.confirm_s,
            select_s=self.select_s,
            ask_s=self.ask_s,
            must_confirm=h.self_confirms,
        )
        # No guard for parallel tool calls in one model turn: calls from one turn
        # were written before the model saw sibling results, so they are not
        # influenced by them.
        needs_confirm = h.risk == "destructive" or (
            turn.saw_untrusted and h.risk != "safe"
        )
        if turn.trace is not None:
            turn.trace.mark("tool_start")
        try:
            async with asyncio.timeout(h.timeout_s) as cm:
                ctx.bind_timeout(cm)
                confirm_action = needs_confirm and not h.self_confirms
                if first_visit_hosts or confirm_action:
                    if confirm_action:
                        action_text = (
                            h.describe(validated_args)
                            if h.describe
                            else f"{h.id} {validated_args}"
                        )
                        if inspect.isawaitable(action_text):
                            action_text = await action_text
                    else:
                        action_text = ""
                    if first_visit_hosts and confirm_action:
                        hosts_label = ", ".join(first_visit_hosts)
                        prefix = (
                            "Based on content I read, allow"
                            if turn.saw_untrusted
                            else "Allow"
                        )
                        prompt_text = (
                            f"{prefix} visiting {hosts_label} to {action_text}?"
                        )
                    elif first_visit_hosts:
                        hosts_label = ", ".join(first_visit_hosts)
                        prompt_text = f"Allow visiting {hosts_label}?"
                    else:
                        prompt_text = str(action_text)
                    if not await ctx.confirm(prompt_text, risk=h.risk):
                        return await self._refuse(
                            turn, h, validated_args, "not confirmed"
                        )
                    if first_visit_hosts:
                        self._visited_domains.setdefault(turn.session_id, set()).update(
                            first_visit_hosts
                        )
                result = await h.run(ctx, **validated_args)
        except TimeoutError:
            result = Result.error_("that took too long")
        except PromptAborted:
            result = Result.error_("cancelled")
        except Exception:
            log.exception("handler failed", extra={"data": {"tool": h.id}})
            result = Result.error_("that didn't work")
        finally:
            if turn.trace is not None:
                turn.trace.mark("tool_end")

        if h.self_confirms and result.ok and not ctx.confirmed:
            log.error(
                "self-confirm violated",
                extra={"data": {"tool": h.id, "turn_id": turn.id}},
            )
            if record_undo and result.inverse is not None:
                try:
                    await self.undo.push(turn, h.id, result.inverse)
                except Exception:
                    log.exception("undo push failed", extra={"data": {"tool": h.id}})
                    self.bus.emit(
                        Event(
                            type=EventType.HEALTH,
                            data={"component": "db", "status": "degraded"},
                        )
                    )
            err = Result.error_(
                "self-confirm violated: confirmation was bypassed and the action may have happened"
            )
            await self._write_audit(
                turn, h, validated_args, err, refused="self-confirm violated"
            )
            return err

        if h.untrusted_output:
            turn.saw_untrusted = True

        if record_undo and result.ok and result.inverse is not None:
            try:
                undo_id = await self.undo.push(turn, h.id, result.inverse)
                self.bus.emit(action_done(turn.id, result.summary, undo_id))
            except Exception:
                log.exception("undo push failed", extra={"data": {"tool": h.id}})
                self.bus.emit(
                    Event(
                        type=EventType.HEALTH,
                        data={"component": "db", "status": "degraded"},
                    )
                )
                suffix = "done, but it can't be undone"
                result.summary = (
                    f"{result.summary} ({suffix})" if result.summary else suffix
                )

        if result.ok and result.summary:
            turn.last_summary = result.summary
        if not h.read_only and result.ok:
            turn.completed_writes[h.id] = result.summary or "Done."

        await self._write_audit(turn, h, validated_args, result)
        return result

    async def _refuse(
        self, turn: Turn, h: Handler, args: dict[str, Any], reason: str
    ) -> Result:
        res = Result.error_(reason)
        await self._write_audit(turn, h, args, res, refused=reason)
        return res

    async def _write_audit(
        self,
        turn: Turn,
        h: Handler,
        args: dict[str, Any],
        result: Result,
        *,
        refused: str | None = None,
    ) -> None:
        try:
            await self.audit.write(turn, h, args, result, refused=refused)
        except Exception:
            log.exception("audit write failed", extra={"data": {"tool": h.id}})
            self.bus.emit(
                Event(
                    type=EventType.HEALTH,
                    data={"component": "db", "status": "degraded"},
                )
            )
