import asyncio
import contextlib
import json
from datetime import UTC

import aiosqlite
import httpx
import openai
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import Field

from vesper.agent.hitl import TIMEOUT_NOTE
from vesper.agent.langchain_backend import LangChainBackend
from vesper.config import Config
from vesper.protocol import EventType as T


class FakeModel(BaseChatModel):
    """Scripted chat model: hands out one prepared AIMessage per model call, and streams it
    (text word by word, tool calls as one chunk) so the `messages` stream mode is exercised."""

    script: list = Field(default_factory=list)
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools, **kw):
        return self

    def _next(self) -> AIMessage:
        msg = self.script[self.calls]  # an exhausted script is a test bug: fail loudly
        self.calls += 1
        return msg

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        return ChatResult(generations=[ChatGeneration(message=self._next())])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kw):
        return self._generate(messages)

    async def _astream(self, messages, stop=None, run_manager=None, **kw):
        msg = self._next()
        if msg.tool_calls:
            chunks = [
                {
                    "name": c["name"],
                    "args": json.dumps(c["args"]),
                    "id": c["id"],
                    "index": i,
                }
                for i, c in enumerate(msg.tool_calls)
            ]
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="", tool_call_chunks=chunks)
            )
        else:
            words = msg.content.split(" ")
            for i, w in enumerate(words):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content=w + (" " if i < len(words) - 1 else "")
                    )
                )


def call(name, args, id):
    return {"name": name, "args": args, "id": id, "type": "tool_call"}


def say(text):
    return AIMessage(content=text)


def tool_call(name, args=None, id="c1"):
    return AIMessage(content="", tool_calls=[call(name, args or {}, id)])


@tool
def get_time() -> str:
    """Current time."""
    return "10:00"


@tool
def boom() -> str:
    """Always fails."""
    raise ValueError("disk on fire")


@pytest.fixture
async def make(tmp_path):
    """make(script) -> (backend, conn). Every connection is closed at teardown, even when a test
    fails: an open aiosqlite connection keeps the whole test process alive."""
    conns = []

    async def _make(script, name="agent.sqlite", llm=None):
        conn = await aiosqlite.connect(tmp_path / name)
        conns.append(conn)
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        backend = LangChainBackend(
            Config(), [get_time, boom], saver, llm=llm or FakeModel(script=script)
        )
        return backend, conn

    yield _make
    for conn in conns:
        with contextlib.suppress(Exception):
            await conn.close()


async def collect(stream):
    return [ev async for ev in stream]


def types(events):
    return [e.type for e in events]


async def test_plain_answer_streams_tokens_then_answer(make):
    backend, _conn = await make([say("Hello there friend")])
    events = await collect(backend.run("t1", "hi"))
    assert T.TOKEN in types(events)
    assert (
        events[-1].type is T.ANSWER and events[-1].data["text"] == "Hello there friend"
    )


async def test_tool_call_events(make):
    backend, _conn = await make([tool_call("get_time"), say("It is 10:00.")])
    events = await collect(backend.run("t1", "what time is it"))
    started = [e for e in events if e.type is T.TOOL_STARTED]
    finished = [e for e in events if e.type is T.TOOL_FINISHED]
    assert started[0].data["tool"] == "get_time"
    assert finished[0].data == {
        "tool": "get_time",
        "ok": True,
        "result_summary": "10:00",
        "model": "local",
    }
    assert events[-1].type is T.ANSWER


async def test_ask_user_pauses_and_a_reply_resumes(make):
    backend, _conn = await make(
        [tool_call("ask_user", {"question": "When?"}), say("Set for nine.")]
    )
    events = await collect(backend.run("t1", "remind me"))
    assert events[-1].type is T.ASK_USER and events[-1].data["question"] == "When?"
    assert T.ANSWER not in types(events)  # paused, not finished
    assert await backend.pending_question("t1") == "When?"
    events = await collect(backend.resume("t1", "tomorrow at nine"))
    assert events[-1].type is T.ANSWER and events[-1].data["text"] == "Set for nine."
    assert await backend.pending_question("t1") is None  # nothing left parked


async def test_unanswered_question_resumes_with_the_timeout_note(make):
    backend, _conn = await make(
        [tool_call("ask_user", {"question": "When?"}), say("I need a time.")]
    )
    await collect(backend.run("t1", "remind me"))
    events = await collect(backend.resume("t1", None))
    assert events[-1].type is T.ANSWER
    state = await backend.agent.aget_state(backend._config("t1"))
    assert any(TIMEOUT_NOTE in str(m.content) for m in state.values["messages"])
    assert await backend.pending_question("t1") is None


async def test_repeated_pause_and_resume_on_one_thread(make):
    backend, _conn = await make(
        [
            tool_call("ask_user", {"question": "Which file?"}, "c1"),
            tool_call("ask_user", {"question": "Which folder?"}, "c2"),
            say("Done."),
        ]
    )
    assert (await collect(backend.run("t1", "move it")))[-1].data[
        "question"
    ] == "Which file?"
    assert (await collect(backend.resume("t1", "report.pdf")))[-1].data[
        "question"
    ] == "Which folder?"
    last = (await collect(backend.resume("t1", "Documents")))[-1]
    assert last.type is T.ANSWER and last.data["text"] == "Done."


async def test_restart_while_waiting_finds_and_closes_the_pending_thread(make):
    backend, conn = await make([tool_call("ask_user", {"question": "When?"})])
    await collect(backend.run("t1", "remind me"))
    await conn.close()  # the daemon "dies"
    backend2, _conn2 = await make([say("I need a time to set that.")])  # same file
    assert await backend2.pending_threads() == ["t1"]
    events = await collect(backend2.resume("t1", None))
    assert events[-1].type is T.ANSWER
    assert await backend2.pending_threads() == []


async def test_a_failing_tool_does_not_kill_the_turn(make):
    backend, _conn = await make([tool_call("boom"), say("The tool failed.")])
    events = await collect(backend.run("t1", "do it"))
    finished = next(e for e in events if e.type is T.TOOL_FINISHED)
    assert (
        finished.data["ok"] is False
        and "disk on fire" in finished.data["result_summary"]
    )
    assert events[-1].type is T.ANSWER


async def test_model_down_becomes_an_error_event(make):
    class Down(FakeModel):
        async def _astream(self, *a, **k):
            raise openai.APIConnectionError(
                request=httpx.Request("POST", "http://127.0.0.1:8080")
            )
            yield  # pragma: no cover  (makes this an async generator)

    backend, _ = await make([], llm=Down())
    events = await collect(backend.run("t1", "hi"))
    assert [e.data["code"] for e in events if e.type is T.ERROR] == [
        "model_unavailable"
    ]
    assert T.ANSWER not in types(events)


async def test_the_current_time_is_in_the_user_message(make):
    from datetime import datetime

    backend, _conn = await make([say("ok")])
    backend.clock = lambda: datetime(2026, 11, 14, 3, 21, tzinfo=UTC)
    await collect(backend.run("t1", "remind me tomorrow"))
    state = await backend.agent.aget_state(backend._config("t1"))
    first_user = state.values["messages"][0].content
    assert (
        first_user.startswith("[Saturday 14 November 2026, 03:21, UTC]")
        and "remind me tomorrow" in first_user
    )


async def test_model_call_limit_ends_a_runaway_loop(make):
    loop = [tool_call("get_time", id=f"c{i}") for i in range(12)]
    backend, _conn = await make(loop)
    events = await asyncio.wait_for(collect(backend.run("t1", "go")), 10)
    assert len([e for e in events if e.type is T.TOOL_STARTED]) <= 8
    assert events[-1].type is T.ANSWER  # ended, did not hang or raise


def test_a_missing_key_falls_back_to_none(monkeypatch):
    from vesper.agent import langchain_backend as lb

    def missing(name):
        raise RuntimeError("no secret")

    monkeypatch.setattr(lb, "get_secret", missing)
    assert lb.llm_api_key() == "none"
    monkeypatch.setattr(lb, "get_secret", lambda name: "sk-test")
    assert lb.llm_api_key() == "sk-test"


async def test_empty_answer_after_tool_falls_back_to_tool_result(make):
    backend, _conn = await make([tool_call("get_time"), say("")])
    events = await collect(backend.run("t1", "what time is it"))
    assert events[-1].type is T.ANSWER and events[-1].data["text"] == "10:00"
