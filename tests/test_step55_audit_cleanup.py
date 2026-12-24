"""Tests for Phase 3 Step 5.5 audit cleanup items 1-10."""

from __future__ import annotations

import inspect
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import openai
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import Field, ValidationError

import vesper.router.tier1 as tier1_mod
from vesper.agent.adapters import tools_for_profile
from vesper.agent.langchain_backend import LangChainBackend
from vesper.agent.models import (
    CLOUD_FALLBACK_NOTICE,
    ModelRoutingBackend,
    ModelTable,
    blocked_model_tool_names,
)
from vesper.bus import EventBus
from vesper.config import (
    Config,
    ModelConfig,
    ModelsConfig,
    ProfileConfig,
    ProfilesConfig,
)
from vesper.db import Db
from vesper.eval.scripted import ScriptedModel
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.placeholders import register_placeholders
from vesper.handlers.registry import Handler, Registry, is_forbidden_agent_arg
from vesper.handlers.result import Result
from vesper.handlers.undo import UndoLog
from vesper.mcp.elicitation import is_secret_elicitation
from vesper.prompts import Prompts
from vesper.protocol import EventType as T
from vesper.router.intents import load_intents
from vesper.router.slots import Resolved, default_slot_registry
from vesper.router.tier1 import Tier1Router
from vesper.sched.timeparse import Unparseable, parse_when
from vesper.state import StateMachine


class _CapturingChatModel(BaseChatModel):
    """Test double that records every `messages` list sent to the model."""

    replies: list[AIMessage] = Field(default_factory=list)
    captured: list[list[BaseMessage]] = Field(default_factory=list)
    raise_after: int | None = None
    _idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "capturing-fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _CapturingChatModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.captured.append(list(messages))
        if self.raise_after is not None and self._idx >= self.raise_after:
            raise openai.APIConnectionError(
                request=httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
            )
        msg = (
            self.replies[self._idx]
            if self._idx < len(self.replies)
            else AIMessage(content="ok")
        )
        self._idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


# ---------------------------------------------------------------------------
# Item 1: Cloud turn must never receive local_only / deny_tools turns from memory
# ---------------------------------------------------------------------------


async def test_cloud_turn_redacts_prior_local_only_and_deny_tools_turns(tmp_path: Path):
    db = Db(tmp_path / "vesper.db")
    conn = await aiosqlite.connect(tmp_path / "agent.sqlite")
    try:
        await db.open()
        saver = AsyncSqliteSaver(conn)
        await saver.setup()

        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        reg = Registry()

        async def _clip_read(_ctx: Any) -> Result:
            return Result(ok=True, summary="TOP-SECRET-CLIPBOARD-42")

        async def _time_now(_ctx: Any) -> Result:
            return Result(ok=True, summary="10:15")

        reg.register(
            Handler(
                id="clipboard.read",
                risk="safe",
                read_only=True,
                untrusted_output=True,
                local_only=True,
                run=_clip_read,
            )
        )
        reg.register(
            Handler(
                id="time.now",
                risk="safe",
                read_only=True,
                run=_time_now,
            )
        )

        disp = Dispatcher(reg, prompts, bus, AuditLog(db), UndoLog(db))
        cloud_cfg = ModelConfig(
            kind="openai_compat",
            base_url="http://127.0.0.1:9/v1",
            model="fake-cloud",
        )
        cfg = Config(
            models=ModelsConfig(cloud=cloud_cfg),
            profiles=ProfilesConfig(core=ProfileConfig(model="cloud")),
        )

        local_tools = tools_for_profile(reg, disp, "core", model_cfg=cfg.models.local)
        cloud_tools = tools_for_profile(reg, disp, "core", model_cfg=cloud_cfg)

        local_llm = ScriptedModel(
            script=[
                "tool:clipboard_read:{}",
                "say:Your clipboard says TOP-SECRET-CLIPBOARD-42.",
                "tool:time_now:{}",
                "say:It is 10:15.",
            ]
        )
        cloud_llm = _CapturingChatModel(replies=[AIMessage(content="Cloud reply.")])

        local_backend = LangChainBackend(
            cfg, local_tools, saver, llm=local_llm, model_name="local", is_cloud=False
        )
        cloud_backend = LangChainBackend(
            cfg,
            cloud_tools,
            saver,
            llm=cloud_llm,
            model_name="cloud",
            is_cloud=True,
            blocked_tool_names=blocked_model_tool_names(reg, cloud_cfg),
        )

        sid = "shared-session-1"
        # Turn 1 (local): touches clipboard.read (local_only + deny_tools).
        _ = [
            ev
            async for ev in local_backend.run("t1", "read my clipboard", session_id=sid)
        ]
        # Turn 2 (local): safe turn touching time.now.
        _ = [
            ev
            async for ev in local_backend.run("t2", "what time is it", session_id=sid)
        ]
        # Turn 3 (cloud): shares session_id; must NOT see Turn 1 at all, but sees Turn 2.
        events = [
            ev
            async for ev in cloud_backend.run(
                "t3", "summarize our chat", session_id=sid
            )
        ]
        assert any(e.type is T.ANSWER for e in events)
        assert len(cloud_llm.captured) == 1

        sent_texts = [str(getattr(m, "content", "")) for m in cloud_llm.captured[0]]
        joined = "\n".join(sent_texts)
        assert "TOP-SECRET-CLIPBOARD-42" not in joined
        assert "read my clipboard" not in joined
        assert not any(
            getattr(m, "name", None) == "clipboard_read" for m in cloud_llm.captured[0]
        )
        # Non-blocked Turn 2 is preserved.
        assert "what time is it" in joined
        assert "10:15" in joined
    finally:
        await conn.close()
        await db.close()


# ---------------------------------------------------------------------------
# Item 2: Cloud mid-turn write-tool failure -> local fallback must NOT re-run write
# ---------------------------------------------------------------------------


async def test_cloud_write_tool_then_failure_does_not_rerun_write_on_local_fallback(
    tmp_path: Path,
):
    db = Db(tmp_path / "vesper.db")
    conn = await aiosqlite.connect(tmp_path / "agent.sqlite")
    try:
        await db.open()
        saver = AsyncSqliteSaver(conn)
        await saver.setup()

        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        reg = Registry()
        write_calls = {"count": 0}

        async def _create_note(_ctx: Any) -> Result:
            write_calls["count"] += 1
            return Result(ok=True, summary=f"Created note #{write_calls['count']}.")

        reg.register(
            Handler(
                id="notes.create",
                risk="reversible",
                read_only=False,
                run=_create_note,
            )
        )
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), UndoLog(db))

        cloud_cfg = ModelConfig(
            kind="openai_compat",
            base_url="http://127.0.0.1:9/v1",
            model="fake-cloud",
        )
        cfg = Config(
            models=ModelsConfig(cloud=cloud_cfg),
            profiles=ProfilesConfig(core=ProfileConfig(model="cloud")),
        )

        # Cloud executes write tool on step 1, then fails on step 2 (final answer).
        cloud_llm = _CapturingChatModel(
            replies=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "notes_create",
                            "args": {},
                            "id": "call_1",
                            "type": "tool_call",
                        }
                    ],
                )
            ],
            raise_after=1,
        )
        # Even if the local fallback tries to call notes_create again, dispatcher returns the cached result.
        local_llm = _CapturingChatModel(
            replies=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "notes_create",
                            "args": {},
                            "id": "call_2",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Your note was created."),
            ]
        )

        tools = tools_for_profile(reg, disp, "core")
        local_backend = LangChainBackend(
            cfg, tools, saver, llm=local_llm, model_name="local", is_cloud=False
        )
        cloud_backend = LangChainBackend(
            cfg,
            tools,
            saver,
            llm=cloud_llm,
            model_name="cloud",
            is_cloud=True,
            raise_on_unavailable=True,
        )
        routing = ModelRoutingBackend(
            cfg,
            local_backend,
            cloud_backends={"cloud": cloud_backend},
            table=ModelTable(cfg),
        )

        events = [
            ev async for ev in routing.run("t-write", "create a note", session_id="s-w")
        ]
        assert write_calls["count"] == 1
        # Local model was given the completed tool result in its handoff prompt.
        local_first_prompt = "\n".join(
            str(getattr(m, "content", "")) for m in local_llm.captured[0]
        )
        assert "Created note #1." in local_first_prompt
        answers = [e for e in events if e.type is T.ANSWER]
        assert len(answers) == 1
        assert CLOUD_FALLBACK_NOTICE in answers[0].data["text"].lower()
        assert not answers[0].data.get("cloud")
    finally:
        await conn.close()
        await db.close()


# ---------------------------------------------------------------------------
# Item 4 & 5: Unparseable.code + declarative YAML (no intent-id checks in tier1)
# ---------------------------------------------------------------------------


async def test_unparseable_code_and_bill_has_passed_reaches_agent():
    now = datetime.fromisoformat("2026-12-24T19:00:00+05:30")
    assert parse_when("", now, None, {}) == Unparseable("no time given", code="empty")
    past = parse_when("yesterday at 9 am", now, None, {})
    assert isinstance(past, Unparseable) and past.code == "past"
    inv = parse_when("at 25:99", now, None, {})
    assert isinstance(inv, Unparseable) and inv.code == "invalid"
    bill = parse_when("when the bill has passed", now, None, {})
    assert isinstance(bill, Unparseable) and bill.code == "unrecognized"

    # Tier 1 must have no hardcoded intent-id checks.
    src = inspect.getsource(tier1_mod)
    assert "reminder.create" not in src
    assert "files.search" not in src

    bus = EventBus()
    prompts = Prompts(bus, StateMachine(bus))
    reg = Registry()

    async def _noop(_ctx: Any, **_kw: Any) -> Result:
        return Result(ok=True, summary="ok")

    for hid, risk in (
        ("reminder.create", "reversible"),
        ("timer.set", "reversible"),
        ("reminder.list", "safe"),
        ("reminder.cancel", "reversible"),
        ("reminder.ack", "safe"),
        ("reminder.snooze", "reversible"),
    ):
        reg.register(Handler(id=hid, risk=risk, read_only=False, run=_noop))

    sreg = default_slot_registry()
    skip = frozenset(
        p.name for p in Path("intents").glob("*.yaml") if p.name != "reminders.yaml"
    )
    intents = load_intents(None, reg, sreg, skip_files=skip)
    router = Tier1Router(intents, sreg, prompts, bus, clock=lambda: now)

    dec = await router.route(
        Turn(id="t-bill", utterance="remind me when the bill has passed to celebrate")
    )
    assert dec.tier == 0 and dec.skip_tier2 is True


def test_intent_yaml_declares_allow_exact_file_and_parse_time():
    reg = Registry()

    async def _noop(_ctx: Any, **_kw: Any) -> Result:
        return Result(ok=True, summary="ok")

    for hid, risk in (
        ("files.search", "safe"),
        ("files.list", "safe"),
        ("files.open", "safe"),
        ("files.reveal", "safe"),
        ("files.copy", "reversible"),
        ("files.move", "reversible"),
        ("files.rename", "reversible"),
        ("files.trash", "reversible"),
        ("undo.last", "safe"),
        ("reminder.create", "reversible"),
        ("timer.set", "reversible"),
        ("reminder.list", "safe"),
        ("reminder.cancel", "reversible"),
        ("reminder.ack", "safe"),
        ("reminder.snooze", "reversible"),
    ):
        reg.register(Handler(id=hid, risk=risk, read_only=False, run=_noop))

    sreg = default_slot_registry()

    async def _id_slot(val: str, _spec: Any):
        return Resolved(val)

    sreg.register("file", _id_slot)
    sreg.register("file_write", _id_slot)
    sreg.register("folder", _id_slot)
    skip = frozenset(
        p.name
        for p in Path("intents").glob("*.yaml")
        if p.name not in ("files.yaml", "reminders.yaml")
    )
    intents = {
        ci.definition.id: ci for ci in load_intents(None, reg, sreg, skip_files=skip)
    }
    assert intents["files.search"].slots["query"].allow_exact_file is True
    assert intents["reminder.create"].slots["when"].parse_time is True


# ---------------------------------------------------------------------------
# Item 7: Unified forbidden-arg classifier
# ---------------------------------------------------------------------------


def test_unified_forbidden_arg_classifier():
    for bad in (
        "url",
        "target_url",
        "href",
        "endpoint",
        "file",
        "filename",
        "file_path",
        "directory",
        "cwd",
        "cmd",
    ):
        assert is_forbidden_agent_arg(bad, str) is True, bad
    assert is_forbidden_agent_arg("dest", Path) is True
    assert is_forbidden_agent_arg("target", str, schema_spec={"format": "uri"}) is True
    # Entity IDs stay allowed.
    for ok_id in ("file_id", "folder_id", "file_ids"):
        assert is_forbidden_agent_arg(ok_id, str) is False, ok_id


# ---------------------------------------------------------------------------
# Item 8: Elicitation secret filter (otp, 2fa, totp, verification/recovery code, cvc, seed phrase, _)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Enter your OTP",
        "user_otp",
        "Provide 2fa code",
        "2fa_token",
        "totp",
        "Enter your verification code",
        "verification_code",
        "Enter recovery code",
        "recovery_code",
        "Card CVC",
        "card_cvc",
        "Enter seed phrase",
        "wallet_seed_phrase",
    ],
)
def test_elicitation_secret_filter_expanded_and_underscore_boundary(text: str):
    assert is_secret_elicitation(text, None) is True
    assert is_secret_elicitation("Input needed", {"properties": {text: {}}}) is True


def test_elicitation_secret_filter_allows_benign():
    assert is_secret_elicitation("Choose a folder label", None) is False
    assert (
        is_secret_elicitation("Pick an option", {"properties": {"note_title": {}}})
        is False
    )


# ---------------------------------------------------------------------------
# Item 9 & 10: Default temperature 0.4, math.add deleted, escalate != "never" rejected
# ---------------------------------------------------------------------------


def test_default_temperature_04_math_add_deleted_and_escalate_rejected():
    assert Config().llm.temperature == 0.4

    reg = Registry()
    register_placeholders(reg)
    assert reg.get("math.add") is None

    assert ProfileConfig(escalate="never").escalate == "never"
    with pytest.raises(ValidationError):
        ProfileConfig(escalate="auto")  # type: ignore[arg-type]
