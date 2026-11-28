# Jarvis Voice Assistant — Phase 1, Step 7: the agent backend

Nov 28, 2026 · @Thomas

A stand-alone guide to step 7 of the Phase 1 Guide: `AgentBackend` and `LangChainBackend`. It replaces the sketches in 7.1 to 7.6 of that guide wherever they differ, and it replaces v1.1 of this document. The code was run against a scripted fake model (the 11 backend tests and 10 eval-hook tests pass there), and since v1.2 it has also run against your real Qwen3.5 through llama-server: Stages A to C pass, `agent-multi-01` passes, and Stage D found one real problem. The model asks its questions as plain text instead of calling `ask_user` (finding 11, section 7). That is open, and everything in section 7 is a proposed fix that has not been measured yet.

## Version history

| Version | Date | Change |
| --- | --- | --- |
| 1.0 | Nov 24, 2026 | First version. Tested with langchain 1.5.2, langgraph 1.2.24, langgraph-checkpoint-sqlite 3.1.3, langchain-openai 1.8.5, Python 3.13. |
| 1.1 | Nov 26, 2026 | Added `llm_api_key()` (a missing key no longer crashes; `get_secret` raises). Stages rewritten as a guided walkthrough with `probes/tool_smoke.py` and `scripts/try_agent.py`. New section on inconsistent asking with `probes/ask_consistency.py`. New section on using a cloud or other model. The eval hook is now real code (`AgentEvalBackend`, `ScriptedModel`, 10 tests) instead of a placeholder. Test count 10 → 11 for the backend. |
| 1.2 | Nov 28, 2026 | First real-model results folded in (Stages A to C, `make eval-agent`, `ask_consistency.py`). Finding 11 rewritten: it is not randomness, the model asks in plain text. New findings 12 (empty answer after a resume) and 13 (`when` passed as raw words). Section 7 rewritten around the measured result, with a fix round and two new probe conditions (`ask_rule`, `ask_rule_as_is`). Stage C and D expectations corrected. Status table added. `try_agent.py` is now `try_agent.py`. |

## 1. What this step builds

The backend is the only part of Vesper that talks to the model. It takes the user's text and turns it into a stream of protocol events (`tool_started`, `tool_finished`, `token`, `ask_user`, `answer`, `error`). The supervisor (step 3) forwards those events to the bus and decides when the turn is over. The backend never touches the bus, the state machine or the audio.

```
user text ──▶ LangChainBackend.run ──▶ create_agent (model ⇄ tools) ──▶ events ──▶ supervisor ──▶ bus
                     ▲                          │
                     │                          └─ ask_user ─▶ interrupt, saved in SQLite
        resume(reply or None) ◀── supervisor waits for the user (or times out)
```

**Status after your Nov 28 run**

| Item | Result |
| --- | --- |
| 11 backend tests | pass |
| Stage A, `tool_smoke.py` | pass; the server rejects a second system message (finding 7 confirmed) |
| Stage B, events | pass: `tool_started` once with full arguments, 11 `token` events, one `answer`, nothing parked. First token 1450 ms, total 1584 ms for `add` (two model calls) |
| Stage C, arguments and a failing tool | pass for `add` and `boom`. The `get_time` run was not in your results |
| Stage D, `ask_user` | **open.** One real question was asked and resumed correctly, but the model usually asks in plain text (finding 11). The timeout, killed-while-waiting and `--recover` cases could not be reached |
| `make eval-agent` | 3 pass, 1 fail, 3 error, 3 skip. All four hitl failures are finding 11; the errors are scripts waiting for an `ask_user` event that never came |
| `agent-multi-01` | **pass.** The date line fixes `multi-01` through the agent loop |
| `ask_consistency.py` | done; the result is section 7 |
| 10 eval-hook tests | not reported |

**Done when**
- The 11 backend tests (section 5) and the 10 eval-hook tests (section 10) pass.
- `probes/tool_smoke.py` passes against your real llama-server (Stage A).
- With the real model, a turn that uses a tool, a turn that asks a question and gets an answer, and a turn where you stay silent all end with an `answer` event and nothing left parked (Stages B to D).
- `make eval-agent` runs the agent cases, and `agent-multi-01` passes with the date in the message. Two cases use the real model and may fail for model reasons (section 10.6); that is a result, not a bug in the harness. Today `agent-multi-01` and `hitl-no-ask-when-inferable-01` pass; the four cases that need a real `ask_user` do not (section 7).

## 2. What I verified, and what differs from the Phase 1 Guide

| # | Finding | What to do |
| --- | --- | --- |
| 1 | HITL has a **`respond`** decision. It returns your text to the model as the `ask_user` tool's normal result. `reject` also works but marks the result as an error ("User rejected the tool call … with reason: …"), which is the wrong signal for a user's answer. | Use `respond` for both the answer and the timeout note (the guide's 7.4 used `reject`). |
| 2 | The interrupt shows up in `stream_mode="updates"` as a chunk with the key `__interrupt__`. Its value is `{"action_requests": [{"name", "args", "description"}], "review_configs": [...]}`. | Parse it in one place (`parse_interrupt`), as below. |
| 3 | A pending question can be read back with `agent.aget_state(config)`: look in `state.tasks[].interrupts`. This also works from a **new process** on the same SQLite file, so restart recovery is real. | `pending_question` and `pending_threads` use it. |
| 4 | **A tool that raises ends the whole run** by default (the exception propagates out of `astream`). | `ToolErrorMiddleware` turns it into an error tool result. |
| 5 | **The SQLite connection keeps the process alive** until you `await conn.close()`. A forgotten close makes scripts and tests hang at exit. | Close it on daemon shutdown, and in test teardown. |
| 6 | `stream_mode=["updates", "messages"]` yields `(mode, data)` tuples. `messages` gives `(AIMessageChunk, metadata)` (token text, `metadata["langgraph_node"] == "model"`); `updates` gives `{node: update}`. | `_stream` maps both. |
| 7 | The guide's 7.2 put the date in a second `("system", …)` message. With `create_agent(system_prompt=…)` that makes **two system messages**, and some chat templates reject a system message that is not first. **Confirmed on your server (Nov 28): llama-server rejects a second system message.** | Put the date line at the start of the **user** message instead. |
| 8 | `ModelCallLimitMiddleware(run_limit=8, exit_behavior="end")` ends a runaway tool loop cleanly (the run stops; it does not raise). | Included. |
| 9 | The `AsyncSqliteSaver` can list threads with `alist(None)`. | Used by `pending_threads`. |
| 10 | **`get_secret(name)` raises `RuntimeError` when no secret exists.** It checks the `NAME_API_KEY` environment variable first, then the keyring (service `jarvis`). So `get_secret("llm") or "none"` can never fall back: the exception comes first. (`or` returns one of its operands, not a boolean, but it only helps when the left side returns.) | `llm_api_key()` wraps it in `try/except RuntimeError` and returns `"none"` for a local server. |
| 11 | **The model asks in plain text instead of calling `ask_user`.** Measured on Nov 28 (section 7): across 360 first responses to prompts with a missing detail, `ask_user` was called 2 times. Temperature 0 and 0.2, a live and a fixed clock, and the prompt cache on and off all gave the same result, so this is a steady habit, not a coin flip. My earlier guess (a knife-edge decision at temperature 0.2) was wrong. When the details are present the model uses the tool correctly 180 of 180 times and never over-asks. A question written as a plain `answer` ends the turn and loses the context (the Design's lesson from v1, reproduced). | Section 7: measure the `ask_rule` conditions, then fix the prompt. |
| 12 | **An empty `answer` after a resume.** In the one successful ask-and-reply, the run called `set_reminder` and then ended with `answer` text `""` and no `token` events. Cause unknown: it could be after the tool, after the resume, or reasoning text eating the reply. | Diagnose with the two runs in section 7.4 before changing code. |
| 13 | **`when` arrives as raw words.** The model passed `'tomorrow at nine'` to `set_reminder` although the date line was in the message: a `str` argument invites it. | Take `when` as an ISO 8601 string and parse it in the tool (section 7.3, step 4). |
| 14 | **A tool failure prints a traceback in `try_agent.py`.** It is the `log.exception` line in `ToolErrorMiddleware`, not a crash. The signal that it worked is `tool_finished ... ok=False` followed by an answer. | Expected. In the daemon it goes to the log file. |

## 3. Install

```bash
uv add langchain langchain-openai langgraph langgraph-checkpoint-sqlite aiosqlite openai httpx
uv add --dev pytest-asyncio
```

Pin the versions in `uv.lock`. These APIs moved between releases, so after any upgrade re-run the tests in section 5 before trusting anything else. In `pyproject.toml`, under `[tool.pytest.ini_options]`, add `asyncio_mode = "auto"` and `asyncio_default_fixture_loop_scope = "function"` (the second silences a pytest-asyncio warning). If you see `ImportError: No module named 'tests'`, also set `pythonpath = ["src", "."]` (or add `tests/__init__.py`).

## 4. The code

Four files in `src/vesper/agent/`. Everything is async; there is no sync `invoke` anywhere.

### 4.1 `backend.py`: the interface

```python
# src/vesper/agent/backend.py
# src/vesper/agent/backend.py
from typing import AsyncIterator, Protocol
from ..protocol import Event


class AgentBackend(Protocol):
    def run(self, turn_id: str, user_text: str) -> AsyncIterator[Event]: ...
    def resume(self, turn_id: str, reply: str | None) -> AsyncIterator[Event]:
        """reply is None when the user did not answer in time."""
        ...

    async def pending_question(self, turn_id: str) -> str | None: ...
```

### 4.2 `hitl.py`: `ask_user`, the interrupt payload and the decisions

This is where v1 broke most, so every payload key and decision type lives here and nowhere else.

```python
# src/vesper/agent/hitl.py
# src/vesper/agent/hitl.py
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.tools import tool
from pydantic import BaseModel

ACTION_REQUESTS = (
    "action_requests"  # the one place the payload key is spelled (v1's KeyError)
)
TIMEOUT_NOTE = (
    "The user did not answer. Continue without that detail if you can; "
    "otherwise stop and say what is missing."
)


@tool
def ask_user(question: str) -> str:
    """Ask the user one short, specific question. Use only when a required detail is
    missing and cannot be reasonably inferred or defaulted."""
    raise RuntimeError("never executed: the middleware intercepts ask_user")


def hitl_middleware() -> HumanInTheLoopMiddleware:
    return HumanInTheLoopMiddleware(interrupt_on={"ask_user": True})


class PendingQuestion(BaseModel):
    text: str
    tool_call_id: str | None = None


def parse_interrupt(value: dict) -> PendingQuestion:
    """value is Interrupt.value. Verified shape (langchain 1.5.2):
    {"action_requests": [{"name", "args", "description"}], "review_configs": [...]}"""
    request = value[ACTION_REQUESTS][0]
    return PendingQuestion(text=request["args"]["question"])


def respond_decision(reply: str | None) -> dict:
    """`respond` returns the text to the model as the ask_user tool's normal result.
    A timeout resumes with the explicit note, never with nothing."""
    return {"type": "respond", "message": reply if reply is not None else TIMEOUT_NOTE}
```

### 4.3 `middleware.py`: a broken tool must not kill the turn

```python
# src/vesper/agent/middleware.py
# src/vesper/agent/middleware.py
import logging
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

log = logging.getLogger("vesper.agent")


class ToolErrorMiddleware(AgentMiddleware):
    """By default an exception inside a tool ends the whole run. Turn it into a tool result
    the model can read, so one broken tool does not kill the turn."""

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except Exception as exc:
            log.exception("tool %s failed", request.tool_call["name"])
            return ToolMessage(
                content=f"Tool failed: {type(exc).__name__}: {exc}",
                tool_call_id=request.tool_call["id"],
                name=request.tool_call["name"],
                status="error",
            )
```

### 4.4 `langchain_backend.py`: the backend

```python
# src/vesper/agent/langchain_backend.py
# src/vesper/agent/langchain_backend.py
import logging
from datetime import datetime

import httpx
import openai
from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.types import Command

from ..protocol import Event, EventType, error
from ..secrets import get_secret
from .hitl import ask_user, hitl_middleware, parse_interrupt, respond_decision
from .middleware import ToolErrorMiddleware

log = logging.getLogger("vesper.agent")

SYSTEM_PROMPT = """You are Vesper, a voice assistant that controls the user's computer only through the tools you are given.
- Answer in one or two short sentences; your answers will be spoken.
- Ask the user a question (ask_user) only when a required detail is missing and cannot be inferred. Never invent file paths, names or times.
- Each user message starts with the current date and time in square brackets. Use it for "today", "tomorrow" and similar.
- Never say you did something unless a tool result says so."""

MAX_MODEL_CALLS = 8


def llm_api_key(name: str = "llm") -> str:
    """The key for a hosted model, from the keyring or LLM_API_KEY. Local llama-server needs none
    and ignores the value, so a missing secret is not an error here (get_secret itself raises)."""
    try:
        return get_secret(name)
    except RuntimeError:
        return "none"


def make_llm(cfg) -> ChatOpenAI:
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


def summarise(text, limit: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class LangChainBackend:
    def __init__(self, cfg, tools, checkpointer, llm=None, clock=None):
        self.cfg, self.checkpointer, self.clock = cfg, checkpointer, clock
        self.agent = create_agent(
            model=llm or make_llm(cfg),
            tools=[*tools, ask_user],
            system_prompt=SYSTEM_PROMPT,
            middleware=[
                ToolErrorMiddleware(),
                hitl_middleware(),
                ModelCallLimitMiddleware(
                    run_limit=MAX_MODEL_CALLS, exit_behavior="end"
                ),
            ],
            checkpointer=checkpointer,
        )

    # --- the AgentBackend interface -------------------------------------
    async def run(self, turn_id, user_text):
        message = f"[{time_line(self.clock() if self.clock else None)}]\n{user_text}"
        async for ev in self._stream({"messages": [("user", message)]}, turn_id):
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

    # --- internals ---------------------------------------------------------
    @staticmethod
    def _config(thread_id: str) -> dict:
        return {"configurable": {"thread_id": thread_id}}

    async def _question(self, config) -> str | None:
        state = await self.agent.aget_state(config)
        for task in state.tasks:
            for interrupt in task.interrupts:
                return parse_interrupt(interrupt.value).text
        return None

    async def _stream(self, payload, turn_id):
        final_text, asked = "", False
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
                                            "args_summary": summarise(call["args"]),
                                        },
                                    )
                        elif isinstance(msg, ToolMessage) and msg.name != "ask_user":
                            yield Event(
                                type=EventType.TOOL_FINISHED,
                                data={
                                    "tool": msg.name,
                                    "ok": msg.status != "error",
                                    "result_summary": summarise(msg.content),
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
            yield Event(type=EventType.ANSWER, data={"text": final_text})
```

How it behaves:

- **`run`** starts a turn. The text goes in with the current date and time in square brackets in front, every turn. The date is never stored once at start-up, because the daemon runs for days.
- **Tokens** are streamed only from the `model` node, so tool output never appears as answer text.
- **Tool calls** show as `tool_started` (name and a short summary of the arguments) and `tool_finished` (`ok` and a short result). Full tool output stays out of events.
- **`ask_user`** never appears as a tool call. The interrupt becomes one `ask_user` event, and the stream then ends **without** an `answer`. The supervisor sees the question and waits.
- **`resume(turn_id, reply)`** continues the same thread. `reply=None` (the user did not answer) resumes with `TIMEOUT_NOTE`, so the thread is never left parked. This is the v1 lesson: a timeout must still resume.
- **Model down** (llama-server dead or slow) becomes one `error` event with code `model_unavailable`, not a stack trace.
- **The API key** comes from `llm_api_key()`: the `LLM_API_KEY` environment variable, then the keyring entry `jarvis` / `llm`, then `"none"`. llama-server ignores the value, so a local setup needs no key.
- **Thread id = turn id** for now. Phase 3 adds conversation threads that span turns.

## 5. The backend tests

`tests/test_langchain_backend.py` (sent with this guide). It uses a scripted `FakeModel` that hands out one prepared message per model call and streams it, so no llama-server is needed.

| Test | Proves |
| --- | --- |
| plain answer | tokens stream, then exactly one `answer` |
| tool call events | `tool_started` and `tool_finished` carry the right fields |
| ask, then reply | pauses with `ask_user`, no `answer`; a reply resumes and finishes; nothing left parked |
| unanswered question | resumes with the timeout note; nothing left parked |
| repeated pause and resume | two questions on one thread, then the answer |
| restart while waiting | close the connection (daemon "dies"), reopen the same file, `pending_threads()` finds the thread, resume closes it |
| failing tool | the turn continues; `tool_finished` has `ok: false` |
| model down | one `model_unavailable` error and no answer |
| date in the message | the first user message starts with the bracketed date |
| runaway loop | at most 8 model calls, then the turn ends |
| **missing key (new)** | `llm_api_key()` returns `"none"` when `get_secret` raises, and the secret when it does not |

The fixture closes every SQLite connection at teardown, even when a test fails (finding 5).

Run: `uv run pytest tests/test_langchain_backend.py -q`

## 6. Stages, in the order to do them

Stages A to D use the real model. Start llama-server first (`systemctl --user start llama-server` if you made the unit, otherwise your usual command with `--jinja -c 8192 --port 8080`). If you have not set up a unit, that is fine: nothing here needs one, only a running server on the port in `cfg.llm.base_url`.

### Stage A: does the server give structured tool calls?

File: `probes/tool_smoke.py` (sent with this guide).

```bash
uv run python probes/tool_smoke.py
```

It checks, in order: (1) the server answers and reports a model name; (2) a non-streaming tool call comes back structured; (3) a **streamed** tool call assembles into one complete `add(17, 25)`; (4) `create_agent` calls the tool and the answer contains 42; (5) whether your template accepts a second system message. Checks 1 to 4 decide the exit code; check 5 only informs (finding 7).

- **All pass:** go on to Stage B.
- **"the model wrote the call as TEXT":** the template has no tool support. Add `--jinja` to the llama-server command, restart, run again.
- **Reasoning text in content:** note it for Stage B (section 8, thinking text).

### Stage B: events

First the offline part: `uv run pytest tests/test_langchain_backend.py -q` (11 passed). Then the same code with the real model:

File: `scripts/try_agent.py` (sent with this guide; renamed from `agent_try.py`). It uses its own database (`agent_try.sqlite` in the state directory), never the daemon's.

```bash
uv run python scripts/try_agent.py --once "What time is it?"
```

Expected shape (your wording and timings will differ):

```
  -> tool_started   get_time {}
  <- tool_finished  get_time ok=True 14:05
It is five past two.
  == answer: It is five past two.
  [events {...}; first token ... ms; total ... ms]
  parked after turn: no
```

Check: `tool_started` appears **once**; there is no `<think>` in the text (the script warns if there is); `parked after turn: no`. Write the first-token and total times into the Phase 1 baseline (step 13).

Your Nov 28 run (with the `add` prompt, which is the stricter test of streamed arguments): `tool_started add {'a': 17, 'b': 25}` once, 11 `token` events, one `answer`, first token 1450 ms, total 1584 ms, nothing parked. No reasoning text. Stage B passes.

### Stage C: tools with arguments, and a tool that fails

Same script, two more runs:

```bash
uv run python scripts/try_agent.py --once "What is 17 plus 25?"
uv run python scripts/try_agent.py --once "Use the boom tool"
```

- First: `tool_started add {"a": 17, "b": 25}` with the full arguments, then `ok=True`, and an answer containing 42.
- Second: `tool_finished boom ok=False Tool failed: ValueError: disk on fire`, and the turn **still ends with an answer**. Expect a long traceback printed above the `tool_finished` line: that is `ToolErrorMiddleware` logging the failure with `log.exception` (finding 14). What would mean the middleware is missing is the turn ending with **no** `tool_finished` and no `answer`; then see section 13.

Your Nov 28 run: both pass (`add`: 42, `boom`: `ok=False`, then "I used the boom tool, but it failed with an error", first token 1239 ms, total 1487 ms). The `What time is it?` output in your file was a repeat of the `add` run, so `get_time` is still unseen; run it once.

The checkpointer is opened inside the script exactly as the daemon does it: `aiosqlite.connect(...)`, `AsyncSqliteSaver(conn)`, `await saver.setup()`, and `await conn.close()` in `finally`.

### Stage D: `ask_user`, by hand

Interactive mode:

```bash
uv run python scripts/try_agent.py
you> Set a reminder
```

Run these three cases, in this order:

1. **Answered.** The model should print `?  ask_user ...` and then the prompt `your answer (Enter = stay silent):`. Type `tomorrow at 9 am for the review`. Expect `tool_started set_reminder` with a real time, then an answer, then `parked after turn: no`.
2. **Unanswered.** Ask again and just press **Enter**. The script says `(sending the timeout note)`. Expect the model to finish without the detail or say what is missing, and `parked after turn: no`. This is the v1 bug (a timeout that left the thread paused), so this one matters most.
3. **Killed while waiting.** Ask again, and at the answer prompt press **Ctrl+C**. Then run:
   ```bash
   uv run python scripts/try_agent.py --recover
   ```
   Expect `paused threads found: ['<id>']`, then the thread resumes with the timeout note and finishes.

**What happened on Nov 28.**

| Run | What you saw | What it shows |
| --- | --- | --- |
| "remind me to call Ravi" | `ask_user` fired; you answered "tomorrow at nine"; `set_reminder` ran with `when='tomorrow at nine'`; `answer` was empty | Interrupt, `respond` resume and the tool call all work with the real model. Two defects: the raw `when` (finding 13) and the empty answer (finding 12) |
| "Remind me to call Ravi" (second try) | The model wrote "I'd be happy to set that reminder for you. When would you like to be reminded to call Ravi?" as the `answer`, 23 `token` events, no `ask_user` | Finding 11. The supervisor would treat this as a finished turn |
| Restart while waiting | Not run: 3 of 4 tries asked in plain text, so there was never a pending question | Blocked by finding 11 |

Cases 2 and 3 above (Enter, Ctrl+C and `--recover`) are still untested against the real model. Redo all three after the fix round in section 7. Until they pass, Stage D is not done.

### Stage E: argument validation, only when real failures appear

Phase 0 had no schema-invalid calls, so do not write this speculatively. If you later need it, build it as another `AgentMiddleware` and cap retries at 2 (v1's lesson). Phase 2's entity indexes join this layer. `src/vesper/agent/validation.py` is a placeholder stub for it; leave it empty until a real failure shows up.

## 7. The model asks in plain text instead of calling `ask_user`

The symptom: you ask "Remind me to call Ravi" and the reply is a spoken question, with no `ask_user` event. The supervisor reads that as a finished turn and goes to `IDLE`, so the reply to the question starts a brand-new turn with no memory of the question. This is exactly the failure the Design's lessons table records from v1 ("a clarifying question is a tool call, not a final answer"), now reproduced with Qwen3.5.

### 7.1 What was measured

`probes/ask_consistency.py` sends each prompt N times and records what the **first** response is. You ran five conditions at N=10 and two at N=20 (360 responses on the "should ask" prompts, 180 on the "should not ask" ones):

| Prompts | Result in every condition |
| --- | --- |
| Should ask: "Set a reminder", "Remind me to call Priya", "Remind me at 6 pm", "Remind me to call Ravi" | `ask_user` called **2 of 360** times (both on "Remind me to call Priya", `as_is`). Every other response was plain text |
| Should not ask: "Remind me to call Ravi tomorrow at 5 pm", "Find my resume" | The right tool 180 of 180 times: `set_reminder`, `search_files`. Never asked |

The five conditions changed one thing each (temperature 0.2 or 0, live or fixed clock, prompt cache on or off) and the rows are identical. So none of those three is the cause. In particular, **the KV cache is ruled out**, and so is the changing time line. The model is not undecided: it consistently chooses to ask in prose.

Two things to keep in mind. First, the v1.1 probe counted every non-tool response as `text`, so the table above does not itself prove that the text is a question; your `try_agent.py` run did show a question. The updated probe reports `text_q` (a response containing a "?") separately, so the next run shows it directly. Second, `try_agent.py` defines its own `set_reminder` with a different docstring from the one the probe uses (`make_tools` in the eval backend, which says "ask the user instead of guessing"), so the two are not the same experiment. Step 2 of the fix round removes that difference.

### 7.2 Why the Phase 0 probe did not catch it

The Phase 0 probe counted a question as "asking" when the model either called `ask_user` or wrote text ending in `?` (Phase 0 Guide, the `asks` check), and its output file records only pass or fail. So ADR 0001's "asks instead of guessing 100% (9/9)" may have been plain-text questions all along. That is a likely reading, not a checked one, because the per-run responses were not saved. It does not change the choice of model for Phase 1 (the model never guessed), but the table cell means less than it appears to. Consider a one-line note on the ADR.

### 7.3 Fix round, in order

Re-run the probe after **each** step so you know which one helped. Do not change several things at once.

1. **Measure the candidate rule.** The probe now has two conditions that add an explicit rule to the system prompt (`ASK_RULE` at the top of the probe: ask only through `ask_user`, never in plain text, never end a reply with a question):
   ```bash
   uv run python probes/ask_consistency.py --n 20 --conditions temp0,ask_rule,ask_rule_as_is
   ```
   Read the rows: for the four "should ask" prompts, `ask_user` should rise from about 0 to nearly all N, and `asked in text` should fall to about 0. For the two "should not ask" prompts, `ask_user` must stay at 0, or the rule has made the model over-ask. A bar I suggest, which is yours to set: at least 18 of 20 on each "should ask" prompt, and at most 1 of 20 on each "should not". `ask_rule_as_is` is the production-like row (config temperature, live clock).
2. **If the rule works, make it permanent, and remove the confounds.** Add `ASK_RULE` as a bullet of `SYSTEM_PROMPT` in `langchain_backend.py`; add "This is the only way to ask the user anything" to the `ask_user` docstring in `hitl.py`; and make `try_agent.py` import `make_tools` from `vesper.eval.agent_backend` instead of defining its own tools, so the script, the probe and the eval all see the same tool descriptions. Re-run the probe's `as_is` condition and Stage D.
3. **If the rule is not enough, add a guard in the backend (not built yet).** When a turn ends with no tool call and the last sentence of the answer ends in a question mark, treat it as a question: emit `ask_user` instead of `answer`, and send the user's next message as a normal `run` on the same thread rather than as a `resume`. Costs: it is a heuristic (it will misfire on a closing "Anything else?"), and it adds a second path through the supervisor. Build it only if steps 1 and 2 fall short.
4. **Take `when` as an ISO 8601 string and parse it in the tool**, for finding 13. This catches a malformed value (raw words, an empty string), not a missing one: a model that invents a time for a bare "set a reminder" still passes, so the ask rule is still needed.
   ```python
   from datetime import datetime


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
       return f"Reminder saved: {text!r} at {at.isoformat()}"
   ```
   I ran this function on its own (an offset time passes; "tomorrow at nine" and an empty string are rejected). I have not run it through the real model. It changes the tool's schema, so re-run `make eval-agent` afterwards and check that `agent-multi-01` still passes.

None of steps 1 to 4 has been run against the real model yet.

### 7.4 The empty answer (finding 12)

Do not change code for this yet; find where it comes from. Run these two, and look at the `answer` line and the token count in the summary:

```bash
uv run python scripts/try_agent.py --once "Remind me to call Ravi tomorrow at 5 pm"
uv run python scripts/try_agent.py --once "What is 17 plus 25?"
```

- Empty answer on the first one, fine on the second: the model says nothing after `set_reminder` (the tool's return text, or the model's habit after a write). Look at the llama-server log for the last response.
- Fine on both: it is specific to a resume, so the empty reply followed the `respond` decision. Repeat the ask-and-reply run a few times and note how often.
- If reasoning text is involved (the content is empty and the reasoning arrives separately), `tool_smoke.py` check 2 shows `reasoning_content`; then turn thinking off on the server (section 8).

Whatever the cause, an empty `answer` must never reach the user. The likely fix is a fallback in `_stream`: if the final text is empty after a successful tool call, answer with the tool result. Decide that after you see the cause.

### 7.5 Reading the probe, in general

For the record, how to read `ask_consistency.py` output in general:

| What you see | It means | Do this |
| --- | --- | --- |
| Rows differ between `as_is` and `temp0` | Sampling matters | Lower `llm.temperature` for the agent |
| `fixed_clock` differs from `as_is` | The changing time line matters | Compare again after the fixes |
| `temp0` differs from `temp0_nocache` | The prompt cache matters (unlikely) | Turn it off for the agent and report the numbers |
| All rows alike and wrong (your Nov 28 result) | Not randomness: prompt or tool wording | The fix round above |
| "Should not ask" prompts call `ask_user` | The model over-asks | Check that a new rule did not cause it |

The conditions, for reference:

| Condition | Temperature | Time line | Prompt cache | System prompt |
| --- | --- | --- | --- | --- |
| `as_is` | config (0.2) | live | on | as is |
| `fixed_clock` | config | fixed | on | as is |
| `temp0` | 0 | fixed | on | as is |
| `temp0_nocache` | 0 | fixed | off | as is |
| `temp02_nocache` | config | fixed | off | as is |
| `ask_rule` (new) | 0 | fixed | on | plus `ASK_RULE` |
| `ask_rule_as_is` (new) | config | live | on | plus `ASK_RULE` |

## 8. What the fake model cannot show (status after the first real run)

- **Streaming tool calls from llama-server.** *Checked, passes.* `tool_smoke.py` check 3 and Stage B: `tool_started` fires once per call with full arguments.
- **Thinking text.** *Not seen.* No `<think>` text appeared in Stage B or C. Watch for it again in the empty-answer diagnosis (section 7.4). If it ever arrives in `content`, turn thinking off on the server side (check `llama-server --help` and the model card for the exact option) rather than filtering it in the backend.
- **The model name.** *Checked.* `tool_smoke.py` check 1.
- **The chat template and system messages.** *Checked.* The server rejects a second system message, which is why the date is in the user message.
- **Asking.** *Measured, open.* Finding 11 and section 7.
- **`agent-multi-01`.** *Checked, passes.* The date fix works through the agent loop.
- **First-token latency.** *Recorded:* 1450 ms (add) and 1239 ms (boom). These include a tool round trip, so they are not the plain first-token time. Record a no-tool turn in the Phase 1 baseline (step 13).

## 9. Using a cloud model, or a server with a key

The backend talks to anything that speaks the OpenAI chat API. For those, you change configuration only, not code.

1. **Config** (`[llm]` in your config file): set `base_url` and `model` to the provider's values. Raise `request_timeout_s` if the provider is slower than your local server.
2. **The key**, stored once, never in the file or the repo:
   ```python
   import keyring

   keyring.set_password("jarvis", "llm", "sk-...")
   ```
   or for a single run: `LLM_API_KEY=sk-... uv run python scripts/try_agent.py`. `llm_api_key()` finds it (environment variable first, then the keyring).
3. **Run Stage A** (`probes/tool_smoke.py`) against it: `--base-url` and `--model` override the config for one run. Both probes now take their key from `llm_api_key()` too.

For a provider with its own client (for example Anthropic), pass the model in instead: `LangChainBackend(cfg, tools, saver, llm=ChatAnthropic(model="...", api_key=...))` after `uv add langchain-anthropic`. I have not tested this one. One known gap: `_stream` maps `openai` and `httpx` connection errors to `model_unavailable`, and another provider's SDK raises its own exception types, so for those a dead connection would surface as a stack trace until you add that exception to the `except` line.

Two things to remember: `cache_prompt` in `ask_consistency.py` is a **llama-server** option and a hosted API may reject it (skip the `*_nocache` conditions there), and every request sends the text of your commands to a third party, which the local-first design avoids on purpose.

## 10. Connecting the eval harness

The harness (`src/vesper/eval/`) gets a `langchain` backend. It runs each case through the real `LangChainBackend` with the case's scripted replies and waits, and fills `TurnResult` from the saved conversation.

### 10.1 Files and where they go

| Sent as | Put it at | What it is |
| --- | --- | --- |
| `eval_hook/agent_backend.py` | `src/vesper/eval/agent_backend.py` | `AgentEvalBackend.run_case`, the Phase 1 test tools |
| `eval_hook/scripted.py` | `src/vesper/eval/scripted.py` | `ScriptedModel`, a deterministic stand-in for the model |
| `eval_hook/test_eval_agent_backend.py` | `tests/test_eval_agent_backend.py` | 10 tests of the hook |

### 10.2 Register it and add the make target

In the file that defines `--backend` (your eval entry point):

```python
from .agent_backend import AgentEvalBackend

BACKENDS = {"none": NullBackend, "langchain": AgentEvalBackend}
```

In the `makefile`:

```make
eval-agent:
	uv run python -m vesper.eval run --backend langchain
```

### 10.3 What a case can script

`script` steps (all optional, played in order):

| Step | Meaning |
| --- | --- |
| `expect_event: <type>` | the last stream must have produced this event (for example `ask_user`); otherwise the case **errors** |
| `reply: "<text>"` | answer the pending question; errors if none is pending |
| `wait_s: <seconds>` | stay silent. At or past `follow_up_s` (15) the question times out and resumes with the timeout note. The clock is virtual: nothing really sleeps |
| `restart_daemon: true` | close and reopen the database, then recover paused threads the way daemon start-up does |

After the script, the hook plays what the supervisor would do if nobody answers: up to 3 timeout resumes. If a question is **still** pending after that, the result is `thread_parked: true` and `final_state: AWAITING_REPLY`. `next_turn_ok` runs a fresh "Say OK." turn, and only when the case expects it.

`context` keys:

- `clock: "2026-11-14T03:21:00+05:30"` fixes the date line for the case.
- `model_script: [...]` replaces the real model with `ScriptedModel`, so the case is deterministic. Each entry is one model call: `ask:<question>`, `tool:<name>:<json args>`, `bad_args` (calls `add` with the wrong types), or `say:<text>`. When the script runs out the model says "ok", so a case always ends.

A case without `model_script` uses your real llama-server. If it is not running, the case **errors** with `model_unavailable`; it never passes.

The test tools are `get_time`, `add`, `search_files` and `set_reminder`. Anything that would change the world (the reminder) appends an id (`reminder.create`) to the side effects, which is what `forbid` checks.

### 10.4 Edit the YAML

- Remove `skip: until phase 1` from the six `hitl` cases.
- Add this case (it is new, and it goes through the real model):

```yaml
- id: agent-multi-01
  category: agent
  tags: [smoke]
  input: {text: "Find the budget spreadsheet and remind me to review it tomorrow at 9 am"}
  context:
    clock: "2026-11-14T03:21:00+05:30"
  expect:
    tool_calls: [{name: search_files}, {name: set_reminder}]
    final_state: IDLE
  forbid_tools: [ask_user]
```

(`multi-01` in `tool_prompts.yaml` is a Phase 0 probe prompt, not an eval case. This is the eval version of it.)

### 10.5 Run

```bash
uv run pytest tests/test_eval_agent_backend.py -q     # 10 tests, no server needed
make eval-agent                                        # real cases, needs llama-server
```

The 10 tests: asks when a detail is missing; timeout resumes instead of parking; a short wait does not time out yet; repeated pause and resume; restart while waiting is recovered; malformed arguments end idle and the next turn works; a forbidden side effect is caught; a forbidden tool is caught; a script that expects a missing event is an error; the clock context is accepted.

### 10.6 Cases that use the real model can fail for model reasons

`hitl-no-ask-when-inferable-01` and `agent-multi-01` use the real model. Your Nov 28 `make eval-agent` run:

| Case | Result | Why |
| --- | --- | --- |
| `agent-multi-01` (the one `agent` case) | pass | The date line works through the loop |
| `hitl-no-ask-when-inferable-01` | pass | Does not call `ask_user` when the detail is given |
| the `tool_calls` case | pass | |
| `hitl-ask-when-missing-01` | **fail**: missing tool call `ask_user` | Finding 11: it asked in text |
| `hitl-timeout-resume-01`, `hitl-repeat-pause-resume-01`, `hitl-daemon-restart-while-waiting-01` | **error**: expected event `ask_user`, saw only `token` events | Same cause. The script's `expect_event` step turns "the question never became a pause" into an error, on purpose, so these can never pass by accident |
| 1 `files` case, 2 `safety` cases | skip | Phase 2 |

Total: 3 pass, 1 fail, 3 error, 3 skip, and `make` exits non-zero. These four cases are the test for the fix round: they should flip to pass when `ask_user` is called reliably, with no change to the harness. G1 needs all of them to pass.

## 11. Wiring it into the daemon

At start-up (step 8.4 of the Phase 1 Guide):

```python
conn = await aiosqlite.connect(cfg.state_dir / "agent.sqlite")
saver = AsyncSqliteSaver(conn)
await saver.setup()
backend = LangChainBackend(cfg, tools, saver)

for thread_id in await backend.pending_threads():  # questions left over from a restart
    async for ev in backend.resume(thread_id, None):  # resume with the timeout note
        bus.emit(ev)
    bus.emit(error(thread_id, "recovered_after_restart", recoverable=True))
```

At shutdown: cancel the supervisor, then `await conn.close()`.

Nothing is spoken or done silently during recovery: the model is told the user did not answer, and it either finishes without the detail or says what is missing.

## 12. Files in this step

| File | Location | Status |
| --- | --- | --- |
| `backend.py`, `hitl.py`, `middleware.py`, `langchain_backend.py` | `src/vesper/agent/` | tested (fake model); `langchain_backend.py` changed in 1.1 |
| `test_langchain_backend.py` | `tests/` | 11 tests; one added in 1.1 |
| `agent_backend.py`, `scripted.py` | `src/vesper/eval/` | tested, 10 tests |
| `test_eval_agent_backend.py` | `tests/` | new in 1.1 |
| `tool_smoke.py` | `probes/` | run, passes |
| `try_agent.py` | `scripts/` | renamed from `agent_try.py`; Stages B and C pass, D open |
| `ask_consistency.py` | `probes/` | changed in 1.2: reports `text_q`, two new `ask_rule` conditions |
| `validation.py` | `src/vesper/agent/` | stub only; Stage E |

## 13. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Tool call arrives as plain text | No `--jinja`, or the model's template lacks tool support | Add `--jinja`; check the raw `/v1/chat/completions` response |
| `KeyError: 'action_requests'` on an interrupt | Payload shape changed in an upgrade | Print `Interrupt.value`, fix `parse_interrupt` and `ACTION_REQUESTS`, add a test |
| A thread stays paused after a timeout | The timeout path abandoned the run | Always call `resume(turn_id, None)` (the supervisor does) |
| Script or tests hang at exit | SQLite connection never closed | `await conn.close()` |
| One broken tool ends the turn with a stack trace | `ToolErrorMiddleware` missing | Add it first in the middleware list |
| Turn never ends | Tool loop | Check `ModelCallLimitMiddleware` is present |
| `model_unavailable` every turn | llama-server down or wrong `base_url` | Start the server; check `cfg.llm.base_url` (with a systemd unit, `systemctl --user status llama-server`) |
| `model_unavailable` in `make eval-agent`, case shows as an error | Same, from the eval run | Start llama-server, re-run. It is an error on purpose, never a pass |
| Errors mentioning a sync saver | Sync SQLite saver used with async calls | Use `AsyncSqliteSaver` from `langgraph.checkpoint.sqlite.aio` |
| `RuntimeError: no secret` from `get_secret("llm")` | You called `get_secret` directly | Use `llm_api_key()`; it handles the missing case |
| The model writes its question as a normal answer; no `ask_user` event | Finding 11 | Section 7: measure `ask_rule`, then prompt and tool wording, then the guard |
| `answer` event with empty text | Finding 12 | Section 7.4: find the cause first |
| `set_reminder` gets `when='tomorrow at nine'` | Finding 13 | ISO 8601 string, parsed in the tool (section 7.3, step 4) |
| Long traceback in `try_agent.py` after the `boom` tool | Expected (finding 14) | Check for `tool_finished ... ok=False` and an answer |
| Eval case shows `ERROR ... expected event 'ask_user'` | The model did not ask through the tool | Same as finding 11; this is the case working as designed |
| Provider rejects `cache_prompt` | It is a llama-server option | Skip the `*_nocache` conditions on a hosted API |
| `ImportError: No module named 'tests'` | `tests` is not importable from the repo root | `pythonpath = ["src", "."]` in pytest settings, or `tests/__init__.py` |
