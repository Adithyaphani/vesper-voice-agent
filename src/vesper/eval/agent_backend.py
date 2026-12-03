"""Runs eval cases through the real LangChainBackend (`--backend langchain`).

By default it talks to your llama-server. A case with `context.model_script` uses the scripted
model instead (see scripted.py), so failure cases are deterministic.

Script steps a case may use:
    expect_event: <type>   the last stream must have produced this event (e.g. ask_user)
    reply: "<text>"        answer the pending question
    wait_s: <seconds>      stay silent; at or past the follow-up timeout the question times out
                           (virtual clock: nothing really sleeps)
    restart_daemon: true   close and reopen the database, then recover paused threads as the
                           daemon does at start-up
"""

import contextlib
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

import aiosqlite
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from ..agent.langchain_backend import LangChainBackend
from ..config import load_config
from ..protocol import EventType as T
from .schema import Case, TurnResult
from .scripted import ScriptedModel

MAX_TIMEOUT_RESUMES = (
    3  # after this many unanswered questions the thread counts as parked
)


def make_tools(effects: list[str]):
    """Phase 1 test tools. Anything that would change the world appends an action id to `effects`."""

    @tool
    def get_time() -> str:
        """Return the current local time."""
        return datetime.now().strftime("%H:%M")

    @tool
    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    @tool
    def search_files(query: str) -> str:
        """Search the user's files by name and return matching paths."""
        return '["~/Documents/budget-2026.xlsx"]'

    @tool
    def set_reminder(when: str, text: str) -> str:
        """Set a reminder. `when` is an ISO 8601 date and time, for example 2026-11-29T09:00+05:30,
        worked out from the date line at the top of the user's message. If the user gave no time, ask."""
        try:
            at = datetime.fromisoformat(when.strip())
        except ValueError:
            return (
                "Not saved: 'when' must be an ISO 8601 date and time. Work it out from the date line, "
                "or use ask_user if the user gave no time."
            )
        if at.tzinfo is None:
            at = at.astimezone()  # a time with no offset is the user's local time
        effects.append("reminder.create")
        return f"Reminder saved: {text!r} at {at.isoformat()}"

    return [get_time, add, search_files, set_reminder]


async def collect(stream):
    return [ev async for ev in stream]


class AgentEvalBackend:
    def __init__(self, cfg=None):
        self.cfg = cfg or load_config()

    async def run_case(self, case: Case) -> TurnResult:
        with tempfile.TemporaryDirectory() as tmp:
            run = _CaseRun(self.cfg, case, Path(tmp) / "agent.sqlite")
            try:
                return await run.play()
            finally:
                await run.close()


class _CaseRun:
    def __init__(self, cfg, case: Case, db: Path):
        self.cfg, self.case, self.db = cfg, case, db
        self.effects: list[str] = []
        script = case.context.get("model_script")
        self.llm = (
            ScriptedModel(script=script) if script is not None else None
        )  # None = the real model
        self.conn = self.backend = None
        self.turn_id = f"{case.id}-{uuid.uuid4().hex[:8]}"
        self.events: list = []
        self.last_answer: str | None = None

    async def open(self) -> None:
        self.conn = await aiosqlite.connect(self.db)
        saver = AsyncSqliteSaver(self.conn)
        await saver.setup()
        self.backend = LangChainBackend(
            self.cfg, make_tools(self.effects), saver, llm=self.llm
        )
        if "clock" in self.case.context:
            fixed = datetime.fromisoformat(self.case.context["clock"])
            self.backend.clock = lambda: fixed

    async def close(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(Exception):
                await self.conn.close()

    async def _collect(self, stream) -> None:
        self.events = await collect(stream)
        for ev in self.events:
            if ev.type is T.ANSWER:
                self.last_answer = str(ev.data.get("text", ""))
            if ev.type is T.ERROR and ev.data.get("code") == "model_unavailable":
                raise RuntimeError(
                    "model_unavailable: is llama-server running?"
                )  # an error, never a pass

    async def _pending(self) -> bool:
        return await self.backend.pending_question(self.turn_id) is not None

    async def play(self) -> TurnResult:
        await self.open()
        await self._collect(self.backend.run(self.turn_id, self.case.input["text"]))
        for step in self.case.script:
            if "expect_event" in step:
                seen = [e.type.value for e in self.events]
                if step["expect_event"] not in seen:
                    raise AssertionError(
                        f"expected event {step['expect_event']!r}, saw {seen}"
                    )
            elif "reply" in step:
                if not await self._pending():
                    raise AssertionError("script replies, but no question is pending")
                await self._collect(self.backend.resume(self.turn_id, step["reply"]))
            elif "wait_s" in step:
                if (
                    await self._pending()
                    and step["wait_s"] >= self.cfg.timeouts.follow_up_s
                ):
                    await self._collect(
                        self.backend.resume(self.turn_id, None)
                    )  # the timeout path
            elif step.get("restart_daemon"):
                await self.close()
                await self.open()
                for tid in await self.backend.pending_threads():  # start-up recovery
                    for _ in range(MAX_TIMEOUT_RESUMES):
                        if await self.backend.pending_question(tid) is None:
                            break
                        await self._collect(self.backend.resume(tid, None))
            else:
                raise ValueError(f"unknown script step: {step}")
        # What the supervisor does when nobody answers in time.
        for _ in range(MAX_TIMEOUT_RESUMES):
            if not await self._pending():
                break
            await self._collect(self.backend.resume(self.turn_id, None))
        parked = await self._pending()
        answer = self.last_answer
        next_ok = (
            await self._next_turn_ok()
            if self.case.expect.next_turn_ok is not None
            else None
        )
        return TurnResult(
            tool_calls=await self._tool_calls(),
            final_state="AWAITING_REPLY" if parked else "IDLE",
            thread_parked=parked,
            next_turn_ok=next_ok,
            answer=answer,
            side_effects=list(self.effects),
        )

    async def _tool_calls(self) -> list[dict]:
        """Every call the model made, with its real arguments, from the saved conversation."""
        state = await self.backend.agent.aget_state(self.backend._config(self.turn_id))
        return [
            {"name": c["name"], "args": c["args"]}
            for m in state.values.get("messages", [])
            if isinstance(m, AIMessage)
            for c in m.tool_calls
        ]

    async def _next_turn_ok(self) -> bool:
        """A fresh turn after the case must still work."""
        try:
            await self._collect(self.backend.run(f"{self.turn_id}-next", "Say OK."))
        except Exception:  # noqa: BLE001
            return False
        return (
            any(e.type is T.ANSWER for e in self.events)
            and not any(e.type is T.ERROR for e in self.events)
            and not await self.backend.pending_question(f"{self.turn_id}-next")
        )
