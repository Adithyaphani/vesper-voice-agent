import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from ..bus import EventBus
from ..prompts import PromptAborted, Prompts
from ..protocol import Event, EventType, action_done
from .audit import AuditLog
from .ctx import HandlerContext, Turn
from .registry import Handler, Registry
from .result import Result
from .undo import UndoLog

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
    ):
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

    async def call(
        self,
        tool_id: str,
        args: dict[str, Any],
        turn: Turn,
        *,
        record_undo: bool = True,
    ) -> Result:
        h = self.registry.get(tool_id)
        if h is None:
            return Result.error_("I don't have that tool")
        if turn.profile not in h.profiles:
            return await self._refuse(turn, h, args, "not available in this profile")
        if turn.profile == "background" and not (h.read_only and h.risk == "safe"):
            return await self._refuse(
                turn, h, args, "background runs may only use read-only safe tools"
            )
        if h.risk == "privileged":
            return await self._refuse(turn, h, args, "not available by voice")

        validated_args = args
        if h.args_model is not None:
            try:
                validated_args = h.args_model(**args).model_dump()
            except ValidationError as exc:
                res = Result.error_(f"Invalid arguments: {exc.errors()[0]['msg']}")
                await self._write_audit(turn, h, args, res, refused="invalid_args")
                return res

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
        )
        needs_confirm = h.risk == "destructive" or (
            turn.saw_untrusted and h.risk != "safe"
        )
        if turn.trace is not None:
            turn.trace.mark("tool_start")
        try:
            async with asyncio.timeout(h.timeout_s) as cm:
                ctx.bind_timeout(cm)
                if needs_confirm:
                    text = (
                        h.describe(validated_args)
                        if h.describe
                        else f"{h.id} {validated_args}"
                    )
                    if inspect.isawaitable(text):
                        text = await text
                    if not await ctx.confirm(text, risk=h.risk):
                        return await self._refuse(
                            turn, h, validated_args, "not confirmed"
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
