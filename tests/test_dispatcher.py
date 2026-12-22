import asyncio

import pytest
from pydantic import BaseModel

from vesper.bus import EventBus
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import HandlerContext, Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Inverse, Result
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.protocol import EventType, State
from vesper.state import StateMachine
from vesper.trace import Trace


async def _make_env(tmp_path, *, listen_reply=None):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    bus = EventBus()
    state = StateMachine(bus)
    prompts = Prompts(bus, state, listen_reply=listen_reply)
    reg = Registry()
    audit = AuditLog(db)
    undo = UndoLog(db)
    disp = Dispatcher(
        reg,
        prompts,
        bus,
        audit,
        undo,
        confirm_s=0.15,
        select_s=0.15,
        ask_s=0.15,
    )
    return db, bus, state, prompts, reg, audit, undo, disp


async def test_profile_and_background_enforcement(tmp_path):
    db, _bus, _state, _prompts, reg, audit, _undo, disp = await _make_env(tmp_path)
    try:
        called = []

        async def run_h(ctx: HandlerContext) -> Result:
            called.append(ctx.handler.id)
            return Result(ok=True, summary="done")

        reg.register(
            Handler(
                id="safe.ro",
                risk="safe",
                read_only=True,
                profiles=("core", "background"),
                run=run_h,
            )
        )
        reg.register(
            Handler(
                id="safe.rw",
                risk="safe",
                read_only=False,
                profiles=("core", "background"),
                run=run_h,
            )
        )
        reg.register(
            Handler(
                id="rev.act",
                risk="reversible",
                read_only=False,
                profiles=("core", "background"),
                run=run_h,
            )
        )
        reg.register(
            Handler(
                id="priv.act",
                risk="privileged",
                profiles=("core",),
                run=run_h,
            )
        )
        reg.register(
            Handler(
                id="ws.only",
                risk="safe",
                read_only=True,
                profiles=("workspace",),
                run=run_h,
            )
        )
        reg.register(
            Handler(
                id="br.only",
                risk="safe",
                read_only=True,
                profiles=("browser",),
                run=run_h,
            )
        )

        bg = Turn(id="t-bg", profile="background")
        assert (await disp.call("safe.ro", {}, bg)).ok is True
        assert (await disp.call("safe.rw", {}, bg)).ok is False
        assert (await disp.call("rev.act", {}, bg)).ok is False
        assert (await disp.call("ws.only", {}, bg)).ok is False

        core = Turn(id="t-core", profile="core")
        assert (await disp.call("priv.act", {}, core)).ok is False
        # Step 4: interactive core turns see core + workspace together; browser stays separate.
        assert (await disp.call("ws.only", {}, core)).ok is True
        assert (await disp.call("br.only", {}, core)).ok is False
        assert (await disp.call("missing.tool", {}, core)).ok is False

        assert called == ["safe.ro", "ws.only"]
        rows = await audit.recent()
        # safe.ro and ws.only (on core) were NOT audited; the 5 refusals WERE audited
        refused_tools = {r["tool"] for r in rows if r["refused"]}
        assert refused_tools == {"safe.rw", "rev.act", "priv.act", "ws.only", "br.only"}
    finally:
        await db.close()


@pytest.mark.parametrize("reply_kind", ["no", "timeout", "gibberish", "abort", "yes"])
async def test_destructive_confirmation_outcomes(tmp_path, reply_kind: str):
    db, bus, state, prompts, reg, audit, _undo, disp = await _make_env(tmp_path)
    try:
        q, _ = bus.subscribe()
        ran = False

        async def destroy(ctx: HandlerContext) -> Result:
            nonlocal ran
            ran = True
            return Result(ok=True, summary="closed")

        reg.register(
            Handler(
                id="window.close",
                risk="destructive",
                describe=lambda _a: "Close Firefox?",
                run=destroy,
            )
        )
        state.set(State.THINKING, "t-1")
        turn = Turn(id="t-1", trace=Trace("t-1"))
        task = asyncio.create_task(disp.call("window.close", {}, turn))

        # Wait for confirm_request event
        ev = None
        while ev is None or ev.type is not EventType.CONFIRM_REQUEST:
            ev = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev.data["text"] == "Close Firefox?"
        assert ev.data["risk"] == "destructive"
        assert state.get() == State.AWAITING_REPLY.value

        if reply_kind == "yes":
            assert prompts.on_transcript("yes") is True
        elif reply_kind == "no":
            assert prompts.on_transcript("no") is True
        elif reply_kind == "gibberish":
            assert prompts.on_transcript("banana helicopter") is False
            # Falls through to timeout -> deny
        elif reply_kind == "abort":
            prompts.cancel_turn("t-1")
        elif reply_kind == "timeout":
            pass  # wait for 0.15 s timeout

        res = await task
        assert state.get() == State.THINKING.value
        assert "tool_start" in turn.trace.marks and "tool_end" in turn.trace.marks

        if reply_kind == "yes":
            assert res.ok is True and ran is True
        else:
            assert res.ok is False and ran is False
            rows = await audit.recent()
            assert rows and rows[0]["tool"] == "window.close"
    finally:
        await db.close()


async def test_untrusted_output_requires_confirm_for_reversible_only(tmp_path):
    db, bus, state, prompts, reg, _audit, _undo, disp = await _make_env(tmp_path)
    try:
        q, _ = bus.subscribe()

        async def read_untrusted(ctx: HandlerContext) -> Result:
            return Result(ok=True, summary="found 1 file", data=["a.txt"])

        async def safe_act(ctx: HandlerContext) -> Result:
            return Result(ok=True, summary="opened")

        async def rev_act(ctx: HandlerContext) -> Result:
            return Result(ok=True, summary="copied")

        reg.register(
            Handler(
                id="files.search",
                risk="safe",
                read_only=True,
                untrusted_output=True,
                run=read_untrusted,
            )
        )
        reg.register(Handler(id="app.open", risk="safe", read_only=False, run=safe_act))
        reg.register(Handler(id="files.copy", risk="reversible", run=rev_act))

        state.set(State.THINKING, "t-u1")
        turn1 = Turn(id="t-u1")
        assert (await disp.call("files.search", {}, turn1)).ok is True
        assert turn1.saw_untrusted is True

        # Safe call still runs without confirmation
        assert (await disp.call("app.open", {}, turn1)).ok is True

        # Reversible call now asks for confirmation
        task = asyncio.create_task(disp.call("files.copy", {}, turn1))
        ev = None
        while ev is None or ev.type is not EventType.CONFIRM_REQUEST:
            ev = await asyncio.wait_for(q.get(), timeout=1.0)
        prompts.resolve(ev.data["prompt_id"], False)
        assert (await task).ok is False

        # A fresh turn starts clean and runs reversible without confirmation
        turn2 = Turn(id="t-u2")
        assert (await disp.call("files.copy", {}, turn2)).ok is True
    finally:
        await db.close()


async def test_timeout_paused_during_prompt_and_enforced_after(tmp_path):
    db, bus, state, prompts, reg, _audit, _undo, disp = await _make_env(tmp_path)
    try:
        q, _ = bus.subscribe()

        async def slow_handler(ctx: HandlerContext) -> Result:
            await asyncio.sleep(0.3)
            return Result(ok=True, summary="late")

        async def prompt_then_fast(ctx: HandlerContext) -> Result:
            ans = await ctx.ask("Which time?", expires_s=1.0)
            await asyncio.sleep(0.05)
            return Result(ok=True, summary=f"got {ans}")

        async def prompt_then_slow(ctx: HandlerContext) -> Result:
            await ctx.ask("Which time?", expires_s=1.0)
            await asyncio.sleep(0.3)
            return Result(ok=True, summary="late")

        reg.register(Handler(id="t.slow", risk="safe", timeout_s=0.1, run=slow_handler))
        reg.register(
            Handler(id="t.pfast", risk="safe", timeout_s=0.15, run=prompt_then_fast)
        )
        reg.register(
            Handler(id="t.pslow", risk="safe", timeout_s=0.15, run=prompt_then_slow)
        )

        # 1. Slow handler times out
        state.set(State.THINKING, "t-1")
        res = await disp.call("t.slow", {}, Turn(id="t-1"))
        assert res.ok is False and "too long" in res.summary

        # 2. Prompt wait (0.25s) > handler timeout (0.15s) does NOT eat the handler clock
        task = asyncio.create_task(disp.call("t.pfast", {}, Turn(id="t-2")))
        while (
            await asyncio.wait_for(q.get(), timeout=1.0)
        ).type is not EventType.ASK_USER:
            pass
        await asyncio.sleep(0.25)
        assert prompts.on_transcript("8 am") is True
        res = await task
        assert res.ok is True and res.summary == "got 8 am"

        # 3. Overrun AFTER the prompt still times out
        task = asyncio.create_task(disp.call("t.pslow", {}, Turn(id="t-3")))
        while (
            await asyncio.wait_for(q.get(), timeout=1.0)
        ).type is not EventType.ASK_USER:
            pass
        assert prompts.on_transcript("8 am") is True
        res = await task
        assert res.ok is False and "too long" in res.summary
    finally:
        await db.close()


async def test_handler_exception_survives(tmp_path):
    db, _bus, _state, _prompts, reg, _audit, _undo, disp = await _make_env(tmp_path)
    try:

        async def boom(ctx: HandlerContext) -> Result:
            raise RuntimeError("boom")

        reg.register(Handler(id="bad.boom", risk="safe", run=boom))
        res = await disp.call("bad.boom", {}, Turn(id="t-1"))
        assert res.ok is False and res.error == "that didn't work"
    finally:
        await db.close()


async def test_undo_push_replay_and_failed_inverse(tmp_path):
    db, bus, _state, _prompts, reg, audit, undo, disp = await _make_env(tmp_path)
    try:
        q, _ = bus.subscribe()
        state_val = {"v": 10, "fail_restore": False}

        class SetArgs(BaseModel):
            value: int

        async def set_val(ctx: HandlerContext, value: int) -> Result:
            prev = state_val["v"]
            state_val["v"] = value
            return Result(
                ok=True,
                summary=f"Set to {value}",
                inverse=Inverse(handler_id="val.restore", args={"value": prev}),
            )

        async def restore_val(ctx: HandlerContext, value: int) -> Result:
            if state_val["fail_restore"]:
                return Result.error_("file moved since")
            state_val["v"] = value
            return Result(ok=True, summary=f"Restored to {value}")

        reg.register(
            Handler(id="val.set", risk="reversible", args_model=SetArgs, run=set_val)
        )
        reg.register(
            Handler(
                id="val.restore",
                risk="reversible",
                args_model=SetArgs,
                run=restore_val,
            )
        )

        turn1 = Turn(id="t-1", session_id="s-1")
        res = await disp.call("val.set", {"value": 42}, turn1)
        assert res.ok is True and state_val["v"] == 42

        # action_done emitted with undo_id
        ev = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev.type is EventType.ACTION_DONE and ev.data["undo_id"] == 1

        # Failed inverse leaves undo row unstamped
        state_val["fail_restore"] = True
        fail_res = await undo.last("s-1", disp, Turn(id="t-2", session_id="s-1"))
        assert fail_res.ok is False
        rows = await undo.rows("s-1")
        assert len(rows) == 1 and rows[0]["undone_utc"] is None

        # Successful inverse restores value, stamps row, and records NO nested undo row
        state_val["fail_restore"] = False
        ok_res = await undo.last("s-1", disp, Turn(id="t-3", session_id="s-1"))
        assert ok_res.ok is True and state_val["v"] == 10
        rows = await undo.rows("s-1")
        assert len(rows) == 1 and rows[0]["undone_utc"] is not None

        # Second undo finds nothing left
        empty = await undo.last("s-1", disp, Turn(id="t-4", session_id="s-1"))
        assert empty.ok is False

        # Both forward action and inverse were audited
        audit_tools = [r["tool"] for r in await audit.recent()]
        assert "val.set" in audit_tools and "val.restore" in audit_tools
    finally:
        await db.close()


async def test_select_prompt_voice_structured_and_stale_id(tmp_path):
    db, bus, state, prompts, _reg, _audit, _undo, _disp = await _make_env(tmp_path)
    try:
        q, _ = bus.subscribe()
        options = [
            {"n": 1, "id": "file:a", "label": "budget-2025.xlsx"},
            {"n": 2, "id": "file:b", "label": "budget-2026.xlsx"},
        ]

        state.set(State.THINKING, "t-s1")
        task = asyncio.create_task(
            prompts.open(
                "select", "t-s1", "Which budget file?", options=options, expires_s=1.0
            )
        )
        ev = None
        while ev is None or ev.type is not EventType.CANDIDATES:
            ev = await asyncio.wait_for(q.get(), timeout=1.0)
        pid = ev.data["prompt_id"]

        # Stale prompt id is ignored
        assert prompts.resolve("wrong-id", {"n": 1}) is False
        assert prompts.on_transcript("the second one") is True
        chosen = await task
        assert chosen == options[1]

        # Structured select by id
        task2 = asyncio.create_task(
            prompts.open("select", "t-s2", "Which?", options=options, expires_s=1.0)
        )
        ev2 = None
        while ev2 is None or ev2.type is not EventType.CANDIDATES:
            ev2 = await asyncio.wait_for(q.get(), timeout=1.0)
        assert prompts.resolve(ev2.data["prompt_id"], {"id": "file:a"}) is True
        assert await task2 == options[0]
        assert pid != ev2.data["prompt_id"]
    finally:
        await db.close()


async def test_voice_prompt_relistens_once_then_cancels(tmp_path):
    heard = iter(["um what", "still unclear"])

    async def fake_listen(_turn_id: str) -> str | None:
        return next(heard, None)

    db, _bus, state, prompts, _reg, _audit, _undo, _disp = await _make_env(
        tmp_path, listen_reply=fake_listen
    )
    try:
        state.set(State.THINKING, "t-v1")
        ans = await prompts.open("confirm", "t-v1", "Delete?", expires_s=1.0)
        assert ans is None  # never counts unrecognized speech as yes
    finally:
        await db.close()
