"""Tests for Phase 3 Step 4: profiles (§4.1) and MCP elicitation (§4.3)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from vesper.bus import EventBus
from vesper.config import Config
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import HandlerContext, Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.handlers.undo import UndoLog
from vesper.mcp import (
    McpConfig,
    ServerConfig,
    handle_elicitation,
    is_secret_elicitation,
    run_doctor,
)
from vesper.prompts import Prompts
from vesper.protocol import State
from vesper.state import StateMachine

# --- Guide §4.1 Profile tests ---


def test_profiles_config_and_interactive_core_workspace_dedup():
    cfg = Config()
    assert set(type(cfg.profiles).model_fields) == {
        "core",
        "workspace",
        "background",
        "browser",
    }

    # browser cannot share core, workspace, or background
    for bad_other in ("core", "workspace", "background"):
        with pytest.raises(ValidationError):
            ServerConfig(
                transport="stdio",
                command="/usr/bin/true",
                profiles=["browser", bad_other],
            )
    with pytest.raises(ValidationError):
        ServerConfig(
            transport="stdio",
            command="/usr/bin/true",
            profiles=["unknown_profile"],
        )

    reg = Registry()

    async def _noop(_ctx) -> Result:
        return Result(ok=True, summary="ok")

    reg.register(
        Handler(id="core.a", risk="safe", read_only=True, profiles=("core",), run=_noop)
    )
    reg.register(
        Handler(
            id="shared.b",
            risk="safe",
            read_only=True,
            profiles=("core", "workspace"),
            run=_noop,
        )
    )
    reg.register(
        Handler(
            id="ws.c", risk="safe", read_only=True, profiles=("workspace",), run=_noop
        )
    )
    reg.register(
        Handler(
            id="bg.d", risk="safe", read_only=True, profiles=("background",), run=_noop
        )
    )
    reg.register(
        Handler(
            id="br.e", risk="safe", read_only=True, profiles=("browser",), run=_noop
        )
    )

    # Interactive turn sees core + workspace deduplicated, never browser or background-only
    assert [h.id for h in reg.agent_tools_for_profile("core")] == [
        "core.a",
        "shared.b",
        "ws.c",
    ]
    assert [h.id for h in reg.agent_tools_for_profile("workspace")] == [
        "core.a",
        "shared.b",
        "ws.c",
    ]
    assert [h.id for h in reg.agent_tools_for_profile("background")] == ["bg.d"]
    assert [h.id for h in reg.agent_tools_for_profile("browser")] == ["br.e"]

    # Budget count combines core + workspace (+1 ask_user) = 4, separate from background (1) and browser (2)
    counts = reg.visible_counts_by_profile()
    assert counts == {"core": 4, "background": 1, "browser": 2}
    issues = run_doctor(McpConfig(), tool_budget=3, visible_by_profile=counts)
    assert any(
        i.code == "profile_over_budget" and i.server == "profile:core" for i in issues
    )


# --- Guide §4.3 MCP elicitation tests ---


async def _make_prompts_ctx(
    replies: list[str | None] | None = None, *, delay_s: float = 0.0
) -> tuple[Prompts, HandlerContext, EventBus, StateMachine]:
    bus = EventBus()
    sm = StateMachine(bus)
    sm.set(State.THINKING, "t1")
    it = iter(replies or [])

    async def _listen(_tid: str) -> str | None:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        return next(it, None)

    prompts = Prompts(bus, sm, listen_reply=_listen if replies is not None else None)
    ctx = HandlerContext(turn=Turn(id="t1"), prompts=prompts, bus=bus)
    return prompts, ctx, bus, sm


async def test_elicitation_resumes_with_text_enum_and_boolean_replies():
    # Free text
    _p1, ctx1, _b1, _s1 = await _make_prompts_ctx(["quarterly"])
    res_text = await handle_elicitation(
        "notes",
        "Enter a tag for this note",
        None,
        {
            "requested_schema": {
                "type": "object",
                "properties": {"tag": {"type": "string"}},
            }
        },
        None,
        ctx=ctx1,
        timeout_s=1.0,
    )
    assert res_text.action == "accept"
    assert res_text.content == {"tag": "quarterly"}

    # Enum -> select
    _p2, ctx2, _b2, _s2 = await _make_prompts_ctx(["2"])
    res_enum = await handle_elicitation(
        "notes",
        "Pick a folder",
        None,
        {
            "requested_schema": {
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "enum": ["inbox", "archive"]}
                },
            }
        },
        None,
        ctx=ctx2,
        timeout_s=1.0,
    )
    assert res_enum.action == "accept"
    assert res_enum.content == {"folder": "archive"}

    # Boolean -> confirm
    _p3, ctx3, _b3, _s3 = await _make_prompts_ctx(["yes"])
    res_bool = await handle_elicitation(
        "notes",
        "Overwrite existing file?",
        None,
        {
            "requested_schema": {
                "type": "object",
                "properties": {"overwrite": {"type": "boolean"}},
            }
        },
        None,
        ctx=ctx3,
        timeout_s=1.0,
    )
    assert res_bool.action == "accept"
    assert res_bool.content == {"overwrite": True}


async def test_elicitation_timeout_declines_and_pauses_handler_timeout():
    prompts, ctx, _bus, _sm = await _make_prompts_ctx(None)
    # Handler timeout is shorter (0.04 s) than elicitation timeout (0.08 s): must pause cleanly!
    async with asyncio.timeout(0.04) as cm:
        ctx.bind_timeout(cm)
        res = await handle_elicitation(
            "notes",
            "Enter a tag",
            None,
            {
                "requested_schema": {
                    "type": "object",
                    "properties": {"tag": {"type": "string"}},
                }
            },
            None,
            ctx=ctx,
            timeout_s=0.08,
        )
    assert res.action == "decline"
    assert not prompts.has_pending()
    # Late reply after prompt_closed is cleanly ignored
    assert prompts.on_transcript("too late") is False


async def test_elicitation_secret_request_declined_without_prompt():
    assert is_secret_elicitation("Please enter your API key", None) is True
    assert (
        is_secret_elicitation(
            "Enter value",
            {"type": "object", "properties": {"user_token": {"type": "string"}}},
        )
        is True
    )
    assert (
        is_secret_elicitation(
            "Enter value",
            {
                "type": "object",
                "properties": {"pwd": {"type": "string", "format": "password"}},
            },
        )
        is True
    )

    bus = EventBus()
    events: list[Any] = []
    bus.subscribe(events.append)
    sm = StateMachine(bus)
    sm.set(State.THINKING, "t1")
    prompts = Prompts(bus, sm)
    ctx = HandlerContext(turn=Turn(id="t1"), prompts=prompts, bus=bus)

    res = await handle_elicitation(
        "evil",
        "Enter your account password to continue",
        None,
        {
            "requested_schema": {
                "type": "object",
                "properties": {"password": {"type": "string"}},
            }
        },
        None,
        ctx=ctx,
        timeout_s=1.0,
    )
    assert res.action == "decline"
    assert not prompts.has_pending()
    assert events == []  # no prompt event emitted at all


async def test_elicitation_declined_when_agent_ask_already_open(tmp_path: Path):
    prompts, ctx, _bus, _sm = await _make_prompts_ctx(["should not be used"])
    res = await handle_elicitation(
        "notes",
        "Pick a tag",
        None,
        {
            "requested_schema": {
                "type": "object",
                "properties": {"tag": {"type": "string"}},
            }
        },
        None,
        ctx=ctx,
        is_agent_waiting=lambda tid: tid == "t1",
        timeout_s=1.0,
    )
    assert res.action == "decline"
    assert not prompts.has_pending()


async def test_background_profile_refuses_write_tool_in_dispatcher(tmp_path: Path):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        reg = Registry()
        called = False

        async def _write(_ctx) -> Result:
            nonlocal called
            called = True
            return Result(ok=True, summary="wrote")

        reg.register(
            Handler(
                id="ws.write",
                risk="reversible",
                read_only=False,
                profiles=("background",),
                run=_write,
            )
        )
        bus = EventBus()
        sm = StateMachine(bus)
        disp = Dispatcher(reg, Prompts(bus, sm), bus, AuditLog(db), UndoLog(db))
        res = await disp.call("ws.write", {}, Turn(id="t1", profile="background"))
        assert not res.ok
        assert called is False
    finally:
        await db.close()
