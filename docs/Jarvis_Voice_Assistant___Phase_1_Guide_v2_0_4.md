# Jarvis Voice Assistant — Phase 1 Guide: Platform

Nov 28, 2026 · @Thomas

A step-by-step guide to Phase 1 of Implementation Plan v2.0.4. By the end, "hey vesper" (or push-to-talk) wakes a background daemon, the daemon listens through Sarvam, thinks with the local model through a fresh LangChain agent, and publishes every step as typed events that `jarvisctl tail` and a Textual TUI can show. It survives every fault in the injection table and always returns to idle. Nothing is copied from v1.

The package is `vesper` (`src/vesper/`), as in your repository. The Phase 0 guide's code samples said `jarvis`; use `vesper` everywhere. The systemd units and the CLI keep the product name `jarvis` where the plan does (`jarvisd`, `jarvisctl`); see step 1.

## Version history

| Version | Date | Change |
| --- | --- | --- |
| 1.0 | Nov 14, 2026 | First Phase 1 guide, written against Implementation Plan v2.0.3 and the Phase 0 report. |
| 1.1 | Nov 15, 2026 | Event, command and state names aligned with the Design v2.0.3 protocol table (`state_changed`, `transcript_partial`, `transcript_final`, `token`, `tool_started`, `tool_finished`, `ask_user`, `submit_text`, `push_to_talk`, `cancel_turn`); `TRANSCRIBING` and `ANSWERING` states removed; typed replies use `submit_text`. |
| 1.2 | Nov 28, 2026 | Step 7 rewritten from the first real-model run: it now points to the stand-alone Step 7 document (v1.2) for the code, and records what changed (HITL `respond` decision instead of `reject`, the date in the user message instead of a second system message, `ToolErrorMiddleware`, `llm_api_key`, the eval hook). Status table added. Finding recorded: Qwen3.5 asks in plain text instead of calling `ask_user`, which is open and blocks G1. G1 checklist, troubleshooting and "Things to verify" updated. |
| 1.3 | Nov 28, 2026 | Step 6: `SarvamStt._wait` fixed so that a failure in the sender, pinger or receiver ends the utterance at once as an error (and counts toward the breaker) instead of waiting out the 8 s no-speech timeout; new `_race` helper and a note on the 7 tests. Targets Implementation Plan v2.0.4. |

## 1. What Phase 1 is for

**Goal.** A stable foundation: the core loop (wake, listen, think, answer) as a background daemon with a typed event stream, a turn supervisor that always returns to idle, and first thin clients. No new capabilities (no file, media or web control yet); those arrive in Phase 2.

**In scope**

- Config loader, logging with `turn_id`, keyring secrets.
- Event protocol, event bus with sequence numbers, JSON schema export.
- Local API (WebSocket and `/health`) on `127.0.0.1` with a session token and an Origin check.
- State machine and turn supervisor with timeouts and catch-all handling.
- Mic thread, wake-word consumer with load handling, drain, push-to-talk.
- Sarvam STT component with circuit breaker, per-utterance connections, timeouts and audio replay.
- `AgentBackend` and `LangChainBackend` built fresh on `create_agent`.
- systemd user units, `jarvisctl`, `jarvisctl tail`, Textual TUI skeleton, tray icon, popup spike (decision D6).
- Wake-word logging (JSON line and clip per wake, near-miss clips).
- Fault-injection tests, the first latency baseline, and the G1 gate.

**Not in scope.** The router, intent YAML, entity indexes, handlers, scheduler, Workspace tools and spoken answers (TTS). If you feel the urge to build a new capability, you are in Phase 2. Do not build more clients before the protocol stops changing.

**Rules for the whole phase**

1. **Vertical slice first.** Get one fake turn flowing from supervisor to bus to `jarvisctl tail` (steps 2 to 4) before you touch audio. Then add the mic, then Sarvam, then the real agent, one at a time.
2. **Every blocking or slow call is bounded.** No `await` on the network or the model without a timeout, and every turn ends in `IDLE`.
3. **Async only** in the agent package. No sync `invoke` anywhere.
4. **One place per magic string.** Interrupt payload keys, event type names, state names and the wake result key each live in one constant.
5. **A failing test comes before the fix** for every fault in step 12.

## 2. Before you start

| Item | Value / note |
| --- | --- |
| G0 | Passed: report and ADR 0001 committed |
| Dev PC (Garuda) | Everything except real-microphone checks |
| Laptop (Kubuntu 26.04, Plasma, Wayland) | Real microphone, the popup spike, systemd autostart. Phase 0 timings were measured on the dev PC; re-measure on the laptop in step 13 |
| Python | 3.13 |
| New dependencies | `fastapi`, `uvicorn[standard]`, `websockets`, `httpx`, `textual`, `langchain`, `langchain-openai`, `langgraph`, `langgraph-checkpoint-sqlite`, `aiosqlite`, `pystray` or a Qt tray (see 10.3), `PySide6` (popup spike). Check each package's support for Python 3.13 before adding it |
| Values from Phase 0 | See the table below |

**Values carried from the Phase 0 report**

| Value | Use |
| --- | --- |
| `CAUGHT_UP_S` = 0.031 | Only for any path that reads PvRecorder directly (read-speed drain). The queue-based drain does not need it |
| Model: Qwen3.5-9B Q4_K_M, `--jinja -c 8192 --port 8080` | `llama-server.service`, `LangChainBackend` |
| Sarvam ping every 5 s | STT pinger. No pings means a 1008 close at 60 s |
| Sarvam `speech_end` fires after the 500 ms silence window; final follows by about 63 ms | Trace marks: `speech_end` is the VAD event, not the end of your voice |
| Sarvam misses about 5% of clips (very short words, dropped verbs) | Circuit breaker and the 8 s no-speech timeout; Phase 2's local grammar handles short commands |
| Wake: `WakeWordModel(models=[path])`, int16, 1280-sample frames, 25-frame window, result key `hey_vesper`, threshold 0.5, debounce 2.0 s | `wake.py` |
| `predict` p95: 70 / 85 / 104 ms (quiet / llama / stress) on the dev PC | `SLOW_MS` 65 / `FAST_MS` 50 as starting values |
| `multi-01` needs the current date | Put the date and time at the start of the **user** message on every turn (llama-server rejects a second system message). Confirmed through the agent loop: `agent-multi-01` passes |

## 3. Order of work

| Step | What | Done when |
| --- | --- | --- |
| 1 | Config, logging wiring, secrets | Config loads and validates; tests pass |
| 2 | Protocol and event bus | Schema exports; bus tests pass |
| 3 | State machine and turn supervisor (fake backend) | Every fault in the fake-backend tests ends in `IDLE` |
| 4 | Local API and `jarvisctl tail` | A fake turn shows in `tail`; bad token and bad Origin are refused |
| 5 | Mic thread, queue, wake consumer, drain | A recorded "hey vesper" wakes the daemon; load rules tested |
| 6 | Sarvam STT component | A spoken sentence becomes a `final_transcript`; breaker tested |
| 7 | `AgentBackend` and `LangChainBackend` (five stages; own document) | Agent eval cases pass. **Open:** `ask_user` is not called reliably (see step 7) |
| 8 | Wire the daemon: wake sequence, push-to-talk, hotkey spike | Voice in, answer text out, end to end |
| 9 | systemd units and `jarvisctl` | Daemon starts at login |
| 10 | Clients: TUI, tray, popup spike (D6) | All three show state changes |
| 11 | Wake-word logging | A JSON line and a clip per wake |
| 12 | Fault injection | Every fault passes |
| 13 | Latency baseline, idle CPU, G1 gate | Table recorded; checklist ticked |

Allow roughly two to three weeks of evenings. Steps 2 to 4 give you a working skeleton in a few days; do not skip ahead to audio.

---

## Step 1. Config, logging and secrets

### 1.1 Config

One TOML file, read at start-up and validated with pydantic, so a typo fails at launch and not in the middle of a turn. Defaults live in code; the file only overrides them.

```python
# src/vesper/config.py
import tomllib
from pathlib import Path
from pydantic import BaseModel, Field


class Timeouts(BaseModel):
    no_speech_s: float = 8.0  # nobody speaks after the cue
    follow_up_s: float = 15.0  # waiting for a reply to ask_user
    hard_cap_s: float = 30.0  # longest single utterance
    turn_s: float = 90.0  # whole turn, agent included


class Wakeword(BaseModel):
    model: Path = Path("~/.local/share/vesper/hey_vesper.onnx")
    threshold: float = 0.5
    debounce_s: float = 2.0
    slow_ms: float = 65.0
    fast_ms: float = 50.0
    save_clips: bool = True
    log_dir: Path = Path("~/.local/state/vesper/wake")


class Llm(BaseModel):
    base_url: str = "http://127.0.0.1:8080/v1"
    model: str = "qwen3.5-9b"  # the name llama-server reports; verify with /v1/models
    temperature: float = 0.2
    request_timeout_s: float = 60.0


class Api(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    token_file: Path = Path("~/.local/state/vesper/token")
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://127.0.0.1:8765"]
    )


class Config(BaseModel):
    timeouts: Timeouts = Timeouts()
    wakeword: Wakeword = Wakeword()
    llm: Llm = Llm()
    api: Api = Api()
    device_index: int = -1
    state_dir: Path = Path("~/.local/state/vesper")


def load_config(path: Path | None = None) -> Config:
    path = path or Path("~/.config/vesper/config.toml").expanduser()
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cfg = Config(**raw)
    for section in (cfg, cfg.wakeword, cfg.api):  # expand "~" once, here
        for name, value in section:
            if isinstance(value, Path):
                setattr(section, name, value.expanduser())
    return cfg
```

```python
# tests/test_config.py
import pytest
from pydantic import ValidationError
from vesper.config import load_config


def test_defaults_without_file(tmp_path):
    assert load_config(tmp_path / "none.toml").wakeword.threshold == 0.5


def test_override_and_typo(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[wakeword]\nthreshold = 0.6\n")
    assert load_config(p).wakeword.threshold == 0.6
    p.write_text("[wakeword]\nthreshold = 'high'\n")
    with pytest.raises(ValidationError):
        load_config(p)
```

### 1.2 Logging and secrets

`logging.py` and `trace.py` already exist from Phase 0. Wire them: the daemon calls `setup_logging(state_dir / "daemon.jsonl")` at start-up, and every turn calls `new_turn_id()` first. For secrets, keep the service name `jarvis` that you stored the key under in Phase 0 (`keyring.get_password("jarvis", "sarvam")`). Do not rename it; renaming silently loses the stored key.

Under systemd there is no environment variable fallback to rely on, so check that the keyring works from a user service in step 9 (a Secret Service provider such as KWallet must be unlocked at login).

**Done when:** `make test` passes with the config tests.

---

## Step 2. Protocol and event bus

The protocol is the contract between the daemon and every client, so settle it before building clients. Everything a client shows comes from events; everything a client does is a command.

### 2.1 Events and commands

```python
# src/vesper/protocol.py
from enum import StrEnum
from typing import Any, Literal
from pydantic import BaseModel, Field

PROTOCOL_VERSION = 1


class State(StrEnum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    AWAITING_REPLY = "AWAITING_REPLY"  # ask_user is pending


class EventType(StrEnum):
    # Names follow the Design's protocol table. Phase 1 uses this subset.
    STATE = "state_changed"  # data: {state, reason}
    WAKE = "wake_detected"  # data: {score, threshold, source: "wake"|"ptt"|"hotkey"}
    PARTIAL = "transcript_partial"  # data: {text, source: "cloud"|"local"}
    FINAL = "transcript_final"  # data: {text, source}
    TOKEN = "token"  # data: {text}  streaming answer text
    TOOL_STARTED = "tool_started"  # data: {tool, args_summary}
    TOOL_FINISHED = "tool_finished"  # data: {tool, ok, result_summary}
    ASK_USER = "ask_user"  # data: {question, timeout}
    ANSWER = "answer"  # data: {text}
    ERROR = "error"  # data: {code, message, recoverable}
    HEALTH = "health"  # data: {component, status}
    TRACE = (
        "trace"  # data: {marks: {name: ms}}  (new in Phase 1, not in the Design table)
    )


class Event(BaseModel):
    v: int = PROTOCOL_VERSION
    seq: int = 0  # set by the bus
    type: EventType
    turn_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class CommandType(StrEnum):
    SUBMIT_TEXT = (
        "submit_text"  # data: {text}. Typed input; while AWAITING_REPLY it is the reply
    )
    PUSH_TO_TALK = "push_to_talk"  # data: {action: "start"|"stop"}
    CANCEL_TURN = "cancel_turn"  # abandon the current turn


class Command(BaseModel):
    v: int = PROTOCOL_VERSION
    type: CommandType
    data: dict[str, Any] = Field(default_factory=dict)


def error(
    turn_id: str | None, code: str, message: str = "", recoverable: bool = True
) -> Event:
    return Event(
        type=EventType.ERROR,
        turn_id=turn_id,
        data={"code": code, "message": message, "recoverable": recoverable},
    )


def state_event(state: State, turn_id: str | None = None, reason: str = "") -> Event:
    return Event(
        type=EventType.STATE,
        turn_id=turn_id,
        data={"state": state.value, "reason": reason},
    )
```

The event and command names match the Design's protocol table, so clients written against the Design (web UI, Android later) need no translation. Phase 1 uses a subset; the rest (`route_decision`, `candidates`, `confirm_request`, `action_done`, `reminder_fired`, `job_pending_approval`, and the commands `confirm`, `deny`, `select_candidate`, `undo`, `ack_reminder`, `snooze`, `mute`, `unmute`, `kill_switch`) arrive with the phases that need them. `trace` is the one addition. A typed reply to a question uses `submit_text`: while the state is `AWAITING_REPLY`, the daemon treats it as the answer.

Two rules for this file. First, adding an event type or a field is allowed; renaming or removing one means bumping `v`. Second, events carry only what a client needs to display: never raw audio, never secrets, and tool arguments only after the router/handler layer has had a chance to redact them (Phase 2). In Phase 1 the only tools are test tools.

Export the schema so non-Python clients (a web UI, Android later) can generate types:

```python
# scripts/export_schema.py
import json
from pydantic import TypeAdapter
from vesper.protocol import Event, Command

schema = {"event": Event.model_json_schema(), "command": Command.model_json_schema()}
open("docs/protocol.schema.json", "w").write(json.dumps(schema, indent=2))
```

### 2.2 The event bus

The bus gives every event a sequence number and keeps the last few hundred in memory, so a client that connects late, or reconnects, can ask for everything since a number and not miss a state change.

```python
# src/vesper/bus.py
import asyncio, collections
from .protocol import Event


class EventBus:
    def __init__(self, history: int = 500):
        self._seq = 0
        self._history: collections.deque[Event] = collections.deque(maxlen=history)
        self._subs: set[asyncio.Queue[Event]] = set()

    def emit(self, event: Event) -> Event:
        self._seq += 1
        event.seq = self._seq
        self._history.append(event)
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:  # a slow client must never block the daemon
                self._subs.discard(q)  # drop it; it can reconnect with `since`
        return event

    def subscribe(self, since: int | None = None, maxsize: int = 1000):
        """Returns (queue, backlog). Backlog is every retained event after `since`."""
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)
        backlog = [e for e in self._history if since is not None and e.seq > since]
        self._subs.add(q)
        return q, backlog

    def unsubscribe(self, q: asyncio.Queue[Event]) -> None:
        self._subs.discard(q)

    @property
    def last_seq(self) -> int:
        return self._seq
```

If a client asks for `since` older than the oldest retained event, send a `state` event with the current state first so it can resynchronise; the API in step 4 does this.

```python
# tests/test_bus.py
import asyncio
from vesper.bus import EventBus
from vesper.protocol import Event, EventType


def ev():
    return Event(type=EventType.STATE, data={"state": "IDLE"})


def test_sequence_and_backlog():
    bus = EventBus()
    for _ in range(3):
        bus.emit(ev())
    q, backlog = bus.subscribe(since=1)
    assert [e.seq for e in backlog] == [2, 3]


async def test_slow_subscriber_is_dropped_not_blocking():
    bus = EventBus()
    q, _ = bus.subscribe(maxsize=2)
    for _ in range(5):
        bus.emit(ev())  # must not raise or block
    assert q not in bus._subs
```

(`pytest-asyncio` is already set up; mark async tests with the mode you chose in `pyproject.toml`.)

**Done when:** the schema file is generated, committed under `docs/`, and `make test` is green.

---

## Step 3. State machine and turn supervisor (with a fake backend)

### 3.1 States and legal transitions

```
IDLE ──wake/ptt──▶ LISTENING ──final transcript──▶ THINKING ──answer──▶ IDLE      (typed text goes IDLE ──▶ THINKING)
                       │                              │
                       └──no speech / error──▶ IDLE    └──ask_user──▶ AWAITING_REPLY ──reply/timeout──▶ THINKING
```

Any state can go to `IDLE` on error, cancel or timeout. That is the one rule the supervisor enforces with `finally`. The Design also lists `COMMAND_SESSION` and `MUTED` states and a `DEGRADED` flag; they arrive with the features that need them (follow-up commands, the privacy mute, degraded-mode handling), and adding a state means adding its row to `LEGAL`. Phase 1 emits `health` events for the Sarvam breaker and the model check, which is the start of `DEGRADED`.

```python
# src/vesper/state.py
import asyncio
from .protocol import State, state_event

LEGAL = {
    State.IDLE: {State.LISTENING, State.THINKING},  # THINKING directly for typed text
    State.LISTENING: {
        State.THINKING,
        State.IDLE,
    },  # speech, transcription and hand-off all count as LISTENING
    State.THINKING: {State.AWAITING_REPLY, State.IDLE},
    State.AWAITING_REPLY: {State.THINKING, State.IDLE},
}


class StateMachine:
    def __init__(self, bus):
        self.bus, self._state = bus, State.IDLE

    def get(self) -> str:
        return self._state.value

    def set(self, new: State, turn_id: str | None = None, reason: str = "") -> None:
        if new == self._state:
            return
        if new is not State.IDLE and new not in LEGAL[self._state]:
            raise RuntimeError(f"illegal transition {self._state} -> {new}")
        self._state = new
        self.bus.emit(state_event(new, turn_id, reason))

    def force_idle(self, turn_id: str | None = None) -> None:
        """Always allowed. Used from `finally` blocks."""
        self.set(State.IDLE, turn_id)
```

`get()` returns a plain string so the wake consumer (which compares with `"IDLE"`) never needs to import the enum.

### 3.2 The agent backend interface (needed now so the fake backend can plug in)

```python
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

Both methods are async generators that yield protocol events (`tool_started`, `tool_finished`, `ask_user`, `token`, `answer`). The backend never touches the bus or the state machine; the supervisor does. A backend that raises is treated as an internal error.

### 3.3 The supervisor

```python
# src/vesper/supervisor.py
import asyncio, logging
from .logging import new_turn_id
from .protocol import Event, EventType, State, error
from .trace import Trace

log = logging.getLogger("vesper.supervisor")


class Supervisor:
    def __init__(self, cfg, bus, state, backend):
        self.cfg, self.bus, self.state, self.backend = cfg, bus, state, backend
        self._task: asyncio.Task | None = None
        self._reply: asyncio.Future[str] | None = None
        self.turn_id: str | None = None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def start_text_turn(self, text: str) -> bool:
        """Typed input or an STT result. Returns False if a turn is already running."""
        if self.busy:
            return False
        self.turn_id = new_turn_id()
        self._task = asyncio.create_task(self._run_turn(self.turn_id, text))
        return True

    def reply(self, text: str) -> None:
        if self._reply and not self._reply.done():
            self._reply.set_result(text)

    def cancel(self) -> None:
        if self._task:
            self._task.cancel()

    async def _run_turn(self, turn_id: str, text: str) -> None:
        trace = Trace(turn_id)
        try:
            async with asyncio.timeout(self.cfg.timeouts.turn_s):
                self.state.set(State.THINKING, turn_id)
                trace.mark("agent_start")
                stream = self.backend.run(turn_id, text)
                while True:
                    question = await self._drain(stream, turn_id, trace)
                    if question is None:
                        break
                    stream = await self._ask(turn_id, question)
        except asyncio.CancelledError:
            self.bus.emit(error(turn_id, "cancelled", recoverable=True))
            raise
        except TimeoutError:
            self.bus.emit(error(turn_id, "turn_timeout", recoverable=True))
        except Exception:
            log.exception(
                "turn failed"
            )  # the stack trace goes to the log, not the client
            self.bus.emit(error(turn_id, "internal", recoverable=True))
        finally:
            trace.mark("turn_end")
            self.bus.emit(
                Event(
                    type=EventType.TRACE, turn_id=turn_id, data={"marks": trace.marks}
                )
            )
            trace.dump(str(self.cfg.state_dir / "trace.jsonl"))
            self._reply = None
            self.state.force_idle(turn_id)  # always, whatever happened

    async def _drain(self, stream, turn_id, trace) -> str | None:
        """Forward events. Returns the question text if the agent paused for ask_user."""
        question = None
        async for ev in stream:
            ev.turn_id = turn_id
            if ev.type is EventType.TOKEN and "first_token" not in trace.marks:
                trace.mark("first_token")
            if ev.type is EventType.ASK_USER:
                question = ev.data["question"]
                ev.data.setdefault("timeout", self.cfg.timeouts.follow_up_s)
            self.bus.emit(ev)
        return question

    async def _ask(self, turn_id, question):
        """Wait for the user's reply, then resume. A timeout still resumes (v1's lesson)."""
        self.state.set(State.AWAITING_REPLY, turn_id)
        self._reply = asyncio.get_running_loop().create_future()
        try:
            reply = await asyncio.wait_for(self._reply, self.cfg.timeouts.follow_up_s)
        except TimeoutError:
            reply = None  # resume with the "user did not answer" note
        self.state.set(State.THINKING, turn_id)
        return self.backend.resume(turn_id, reply)
```

Why it looks like this:

- `finally` is the only place that returns to `IDLE`, so no path (success, exception, timeout, cancel) can skip it.
- A `question` event pauses the loop in `_ask`. A timeout calls `resume(turn_id, None)`; it does not abandon the run. The backend turns `None` into the explicit "user did not answer" instruction. This is the v1 lesson about threads left parked.
- The outer `asyncio.timeout` caps the whole turn including waiting for a reply, so `follow_up_s` times the number of questions must fit inside `turn_s`. If you allow several questions, raise `turn_s` or reset the timer per question.
- A crash inside the backend becomes one `error` event with `recoverable=True`, and the next turn works.

### 3.4 A fake backend and the first fault tests

The fake backend is the test double for everything above the agent. It stays in the repository permanently (`tests/fakes.py`).

```python
# tests/fakes.py
import asyncio
from vesper.protocol import Event, EventType


class FakeBackend:
    """Scriptable: pass behaviour="answer" | "ask" | "raise" | "hang"."""

    def __init__(self, behaviour="answer"):
        self.behaviour, self.resumed_with = behaviour, "unset"

    async def run(self, turn_id, user_text):
        if self.behaviour == "raise":
            raise RuntimeError("boom")
        if self.behaviour == "hang":
            await asyncio.sleep(3600)
        if self.behaviour == "ask":
            yield Event(type=EventType.ASK_USER, data={"question": "Which one?"})
            return
        yield Event(type=EventType.TOKEN, data={"text": "ok"})
        yield Event(type=EventType.ANSWER, data={"text": "ok"})

    async def resume(self, turn_id, reply):
        self.resumed_with = reply
        yield Event(type=EventType.ANSWER, data={"text": f"got {reply}"})

    async def pending_question(self, turn_id):
        return None
```

```python
# tests/test_supervisor.py
import asyncio, pytest
from vesper.bus import EventBus
from vesper.config import Config
from vesper.state import StateMachine
from vesper.supervisor import Supervisor
from vesper.protocol import EventType
from tests.fakes import FakeBackend


def make(behaviour, tmp_path, **timeouts):
    cfg = Config(state_dir=tmp_path)
    for k, v in timeouts.items():
        setattr(cfg.timeouts, k, v)
    bus = EventBus()
    sm = StateMachine(bus)
    backend = FakeBackend(behaviour)
    return Supervisor(cfg, bus, sm, backend), bus, sm, backend


async def finish(sup):
    await asyncio.wait_for(sup._task, 5)


async def test_normal_turn_ends_idle(tmp_path):
    sup, bus, sm, _ = make("answer", tmp_path)
    sup.start_text_turn("hi")
    await finish(sup)
    assert sm.get() == "IDLE"
    assert [e.type for e in bus._history if e.type is EventType.ANSWER]


async def test_backend_crash_ends_idle_with_error(tmp_path):
    sup, bus, sm, _ = make("raise", tmp_path)
    sup.start_text_turn("hi")
    await finish(sup)
    assert sm.get() == "IDLE"
    assert any(
        e.type is EventType.ERROR and e.data["code"] == "internal" for e in bus._history
    )
    sup.backend.behaviour = "answer"  # the next turn must work
    assert sup.start_text_turn("again")
    await finish(sup)


async def test_turn_timeout(tmp_path):
    sup, bus, sm, _ = make("hang", tmp_path, turn_s=0.2)
    sup.start_text_turn("hi")
    await finish(sup)
    assert sm.get() == "IDLE"
    assert any(
        e.data.get("code") == "turn_timeout"
        for e in bus._history
        if e.type is EventType.ERROR
    )


async def test_unanswered_question_still_resumes(tmp_path):
    sup, bus, sm, backend = make("ask", tmp_path, follow_up_s=0.1)
    sup.start_text_turn("hi")
    await finish(sup)
    assert backend.resumed_with is None  # resumed with the timeout path
    assert sm.get() == "IDLE"


async def test_answered_question_resumes_with_reply(tmp_path):
    sup, bus, sm, backend = make("ask", tmp_path)
    sup.start_text_turn("hi")
    await asyncio.sleep(0.05)
    sup.reply("the second one")
    await finish(sup)
    assert backend.resumed_with == "the second one"


async def test_second_turn_refused_while_busy(tmp_path):
    sup, *_ = make("hang", tmp_path)
    assert sup.start_text_turn("a") and not sup.start_text_turn("b")
    sup.cancel()
```

**Done when:** these tests pass. You now have a supervisor you can trust before any audio exists.

---

## Step 4. Local API and `jarvisctl tail`

### 4.1 Session token and API

The daemon generates a random token at start-up and writes it to a file only your user can read (mode 0600). Clients read the file. The Origin check blocks a web page in your browser from talking to the daemon; the token blocks other local users and processes that cannot read your file.

```python
# src/vesper/api.py
import asyncio, json, os, secrets, logging
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, WebSocketException, status
from .protocol import Command, CommandType, Event, EventType, State

log = logging.getLogger("vesper.api")


def make_token(path: Path) -> str:
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    return token


def build_app(cfg, bus, state, supervisor, token: str, on_ptt) -> FastAPI:
    app = FastAPI(title="vesper", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health():
        return {"ok": True, "state": state.get(), "seq": bus.last_seq}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        origin = sock.headers.get("origin")
        if origin and origin not in cfg.api.allowed_origins:
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
        if not secrets.compare_digest(sock.query_params.get("token", ""), token):
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
        await sock.accept()

        since = sock.query_params.get("since")
        queue, backlog = bus.subscribe(
            int(since) if since and since.isdigit() else None
        )
        sender = asyncio.create_task(_send(sock, queue, backlog, state, bus))
        try:
            async for text in sock.iter_text():
                _handle(Command.model_validate_json(text), state, supervisor, on_ptt)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("client error")  # a bad client must never hurt the daemon
        finally:
            sender.cancel()
            bus.unsubscribe(queue)

    return app


async def _send(sock, queue, backlog, state, bus):
    # Always start with the current state so a client can resynchronise.
    await sock.send_text(
        Event(
            type=EventType.STATE,
            seq=bus.last_seq,
            data={"state": state.get(), "reason": "snapshot", "snapshot": True},
        ).model_dump_json()
    )
    for ev in backlog:
        await sock.send_text(ev.model_dump_json())
    while True:
        await sock.send_text((await queue.get()).model_dump_json())


def _handle(cmd: Command, state, supervisor, on_ptt) -> None:
    if cmd.type is CommandType.SUBMIT_TEXT:
        text = cmd.data.get("text", "")
        if state.get() == State.AWAITING_REPLY.value:
            supervisor.reply(text)  # a typed line answers the pending question
        else:
            supervisor.start_text_turn(text)
    elif cmd.type is CommandType.CANCEL_TURN:
        supervisor.cancel()
    elif cmd.type is CommandType.PUSH_TO_TALK:
        on_ptt(cmd.data.get("action", "toggle"))  # "start", "stop" or "toggle"
```

Run it with uvicorn programmatically (so the daemon owns the event loop):

```python
config = uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port, log_level="warning")
server = uvicorn.Server(config)
await server.serve()  # as one task among the daemon's tasks
```

Never bind to anything but `127.0.0.1`. The config accepts a host, but add a startup check that refuses to start if the host is not a loopback address.

### 4.2 `jarvisctl`

`jarvisctl` is a small client built on the same protocol. Start with `tail`, `say` (typed text) and `status`; add `ptt` in step 8. Typing a line with `say` while the daemon is waiting for an answer is the reply (the daemon decides from its state).

```python
# src/vesper/clients/ctl.py
import argparse, asyncio, json, sys
from pathlib import Path
import httpx, websockets
from ..config import load_config


def _cfg_token():
    cfg = load_config()
    return cfg, Path(cfg.api.token_file).read_text().strip()


async def tail(since: int | None):
    cfg, token = _cfg_token()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}" + (
        f"&since={since}" if since is not None else ""
    )
    async with websockets.connect(url) as ws:
        async for raw in ws:
            ev = json.loads(raw)
            print(
                f"{ev['seq']:>5} {ev['type']:<20} {ev.get('turn_id') or '-':<12} {json.dumps(ev['data'], ensure_ascii=False)}"
            )


async def say(text: str):
    cfg, token = _cfg_token()
    async with websockets.connect(
        f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    ) as ws:
        await ws.send(json.dumps({"type": "submit_text", "data": {"text": text}}))
        async for raw in ws:
            ev = json.loads(raw)
            if ev["type"] in ("answer", "error", "ask_user"):
                d = ev["data"]
                print(d.get("text") or d.get("question") or d)
                break


def status():
    cfg, _ = _cfg_token()
    print(httpx.get(f"http://{cfg.api.host}:{cfg.api.port}/health", timeout=2).json())


def main():
    ap = argparse.ArgumentParser(prog="jarvisctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tail")
    t.add_argument("--since", type=int)
    s = sub.add_parser("say")
    s.add_argument("text", nargs="+")
    sub.add_parser("status")
    a = ap.parse_args()
    if a.cmd == "tail":
        asyncio.run(tail(a.since))
    elif a.cmd == "say":
        asyncio.run(say(" ".join(a.text)))
    else:
        status()


if __name__ == "__main__":
    sys.exit(main())
```

Register it in `pyproject.toml` under `[project.scripts]` as `jarvisctl = "vesper.clients.ctl:main"`.

### 4.3 First end-to-end check

A minimal `daemon.py` for now, with the fake backend:

```python
# src/vesper/daemon/__main__.py  (first version)
import asyncio, uvicorn
from ..config import load_config
from ..logging import setup_logging
from ..bus import EventBus
from ..state import StateMachine
from ..supervisor import Supervisor
from ..api import build_app, make_token


async def main():
    cfg = load_config()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(str(cfg.state_dir / "daemon.jsonl"))
    bus = EventBus()
    state = StateMachine(bus)
    from tests.fakes import FakeBackend  # temporary; replaced in step 7

    sup = Supervisor(cfg, bus, state, FakeBackend())
    token = make_token(cfg.api.token_file)
    app = build_app(cfg, bus, state, sup, token, on_ptt=lambda c: None)
    await uvicorn.Server(
        uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port, log_level="warning")
    ).serve()


asyncio.run(main())
```

```bash
uv run python -m vesper.daemon &
uv run jarvisctl tail &          # in a second terminal is better
uv run jarvisctl say hello       # prints "ok"; tail shows state_changed, token, answer, trace
```

Tests for the API, using FastAPI's test client (it supports WebSockets):

```python
# tests/test_api.py
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from vesper.api import build_app
from vesper.bus import EventBus
from vesper.config import Config
from vesper.state import StateMachine
from vesper.supervisor import Supervisor
from tests.fakes import FakeBackend


def app(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    return TestClient(
        build_app(
            cfg, bus, sm, Supervisor(cfg, bus, sm, FakeBackend()), "tok", lambda c: None
        )
    )


def test_health(tmp_path):
    assert app(tmp_path).get("/health").json()["ok"] is True


def test_bad_token_refused(tmp_path):
    with pytest.raises(WebSocketDisconnect):
        with app(tmp_path).websocket_connect("/ws?token=wrong"):
            pass


def test_bad_origin_refused(tmp_path):
    with pytest.raises(WebSocketDisconnect):
        with app(tmp_path).websocket_connect(
            "/ws?token=tok", headers={"origin": "http://evil.example"}
        ):
            pass


def test_first_message_is_a_state_snapshot(tmp_path):
    with app(tmp_path).websocket_connect("/ws?token=tok") as ws:
        first = ws.receive_json()
        assert first["type"] == "state_changed" and first["data"]["snapshot"] is True
```

**Done when:** a typed turn shows in `jarvisctl tail`, the bad-token and bad-Origin tests pass, and killing `tail` does not disturb the daemon.

---

## Step 5. Mic thread, queue, wake consumer and drain

This step follows the plan's samples closely; they are built from the Phase 0 probes and your confirmed contract. Work on the laptop for anything that touches the real microphone.

### 5.1 Mic thread

Start the recorder once and never stop it. Consumers gate on state; audio is discarded unless a session is active. The OS microphone indicator will therefore stay on while the daemon runs. This is a deliberate trade for no start/stop glitches and a free pre-roll buffer; say so in the README's privacy section.

```python
# src/vesper/audio/mic.py
import asyncio, collections, logging, threading
from pvrecorder import PvRecorder

log = logging.getLogger("vesper.mic")


class MicThread(threading.Thread):
    """Reads 80 ms frames forever. Never blocks on the queue; never stops until shutdown."""

    def __init__(
        self,
        loop,
        queue,
        on_failure,
        device_index=-1,
        frame_length=1280,
        preroll_frames=13,
    ):
        super().__init__(daemon=True, name="mic")
        self.loop, self.queue, self.on_failure = loop, queue, on_failure
        self.ring = collections.deque(
            maxlen=preroll_frames
        )  # about 1 s, for push-to-talk only
        self.device_index, self.frame_length = device_index, frame_length
        self.stop_event = threading.Event()

    def run(self):
        rec = None
        try:
            rec = PvRecorder(
                frame_length=self.frame_length, device_index=self.device_index
            )
            rec.start()
            while not self.stop_event.is_set():
                frame = rec.read()  # blocks until a frame is ready
                self.ring.append(frame)
                self.loop.call_soon_threadsafe(self._put, frame)
        except Exception as exc:  # device unplugged, driver error
            log.exception("mic failed")
            self.loop.call_soon_threadsafe(self.on_failure, exc)
        finally:
            if rec is not None:
                try:
                    rec.stop()
                    rec.delete()
                except Exception:
                    pass

    def _put(self, frame):
        if self.queue.full():
            self.queue.get_nowait()  # drop the oldest
        self.queue.put_nowait(frame)

    def preroll(self) -> list:
        return list(self.ring)
```

`on_failure` is how the "mic read fails" fault in step 12 becomes an `error` event (`code="mic_failed"`, `recoverable=False`) and a retry loop in the daemon: wait 2 s, build a new `MicThread`, and stop after a handful of attempts with a visible error. Do not retry in a tight loop.

For now pass the thread a single bounded `asyncio.Queue(maxsize=50)` (4 seconds of audio). In step 8 this becomes a small fan-out hub, because the wake consumer and the STT sender must not share one queue. The consumer in 5.2 drains it; if it ever stays full, the daemon is stuck and the log line from the drop (add one rate-limited warning in `_put`) will show it.

**Check on the laptop.** Print the first few frames' dtype and length: `int16`, 1280 samples. The probes proved this; the unit test below guards it.

### 5.2 Wake consumer

This is the plan's sample, with the Phase 0 values and the confirmed constructor. The model is loaded once, at start-up.

```python
# src/vesper/audio/wake.py
import asyncio, logging, time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import numpy as np

log = logging.getLogger("vesper.wake")

WINDOW_FRAMES = 25  # 25 x 80 ms = 2.0 s = 32,000 samples
RESULT_KEY = "hey_vesper"  # the one place this key is spelled


def load_model(path):
    from livekit.wakeword import (
        WakeWordModel,
    )  # verify the import path against the installed package

    return WakeWordModel(
        models=[str(path)]
    )  # confirmed in Phase 0: keyword is `models`, a list


predict_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wake")


class WakeStats:
    """Read by the wake logger and the latency baseline."""

    def __init__(self):
        self.stride, self.avg_ms, self.skipped, self.scored = 1, 40.0, 0, 0


async def wake_consumer(
    queue, model, state, cfg, on_wake, stats: WakeStats | None = None
):
    stats = stats or WakeStats()
    loop = asyncio.get_running_loop()
    window, last_wake, tick = deque(maxlen=WINDOW_FRAMES), 0.0, 0
    while True:
        frame = await queue.get()
        if state.get() != "IDLE":  # not our turn: discard and keep the window empty
            window.clear()
            continue
        window.append(np.asarray(frame, dtype=np.int16))
        while (
            not queue.empty()
        ):  # fell behind: fold in what is waiting, score the newest
            window.append(np.asarray(queue.get_nowait(), dtype=np.int16))
            stats.skipped += 1
        if len(window) < WINDOW_FRAMES:
            continue
        tick = (tick + 1) % stats.stride  # stride 2 scores every second frame
        if tick:
            continue
        t0 = time.monotonic()
        scores = await loop.run_in_executor(
            predict_pool, model.predict, np.concatenate(window)
        )
        ms = (time.monotonic() - t0) * 1000
        stats.scored += 1
        stats.avg_ms = 0.9 * stats.avg_ms + 0.1 * ms
        if stats.stride == 1 and stats.avg_ms > cfg.slow_ms:
            stats.stride = 2
        elif stats.stride == 2 and stats.avg_ms < cfg.fast_ms:
            stats.stride = 1
        if state.get() != "IDLE":  # state changed while predict ran
            window.clear()
            continue
        score = float(scores[RESULT_KEY])
        now = time.monotonic()
        if score >= cfg.threshold and now - last_wake >= cfg.debounce_s:
            last_wake = now
            window.clear()
            on_wake(score)


def drain(queue, window=None):
    """Flush stale audio. Call after the wake cue, after the agent returns, after any spoken
    answer, and always before the state goes back to IDLE."""
    while not queue.empty():
        queue.get_nowait()
    if window is not None:
        window.clear()
```

Things to verify against the installed package (Phase 0 probes already did, so copy from `probes/wake_probe.py`, not from this guide): the import path, whether `predict` returns a dict keyed by `hey_vesper`, and that an `int16` array of 32,000 samples is accepted without scaling.

Why the three load rules matter, with your numbers: `predict` p95 is 85 ms while llama generates and 104 ms under CPU stress, both above the 80 ms frame period. Without the dedicated executor and skip-to-newest, the queue would grow without bound while llama answers.

### 5.3 Tests that need no microphone

Feed recorded fixtures through the consumer at faster-than-real-time speed with a fake clock-free model, and a second test with the real model on a real positive clip.

```python
# tests/test_wake_consumer.py
import asyncio, numpy as np
from types import SimpleNamespace
from vesper.audio.wake import wake_consumer, drain, WINDOW_FRAMES


class FakeModel:
    def __init__(self, hot_after: int):
        self.n, self.hot_after = 0, hot_after

    def predict(self, audio):
        assert audio.dtype == np.int16 and len(audio) == 1280 * WINDOW_FRAMES
        self.n += 1
        return {"hey_vesper": 0.9 if self.n >= self.hot_after else 0.0}


class State:
    def __init__(self, s="IDLE"):
        self.s = s

    def get(self):
        return self.s


CFG = SimpleNamespace(threshold=0.5, debounce_s=2.0, slow_ms=65, fast_ms=50)


async def run_frames(n, state, model):
    q, hits = asyncio.Queue(), []
    task = asyncio.create_task(wake_consumer(q, model, state, CFG, hits.append))
    for _ in range(n):
        q.put_nowait(np.zeros(1280, dtype=np.int16))
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    task.cancel()
    return hits


async def test_wake_fires_once_and_debounces():
    hits = await run_frames(WINDOW_FRAMES + 20, State(), FakeModel(hot_after=1))
    assert len(hits) == 1  # debounce stops repeats within 2 s


async def test_no_scoring_unless_idle():
    hits = await run_frames(
        WINDOW_FRAMES + 20, State("THINKING"), FakeModel(hot_after=1)
    )
    assert hits == []


def test_drain_empties_queue():
    q = asyncio.Queue()
    for _ in range(5):
        q.put_nowait(b"x")
    drain(q)
    assert q.empty()
```

Second test, with your real model and fixtures (skip if the ONNX file is missing):

```python
# tests/test_wake_fixtures.py   (marked slow; run with `make test-slow`)
import pytest, soundfile as sf, numpy as np
from pathlib import Path
from vesper.audio.wake import load_model, RESULT_KEY

MODEL = Path("~/.local/share/vesper/hey_vesper.onnx").expanduser()
pytestmark = pytest.mark.skipif(not MODEL.exists(), reason="no wake model installed")


def test_recorded_positive_scores_above_threshold():
    model = load_model(MODEL)
    clip = sorted(Path("fixtures/audio/thomas/wake-pos").glob("*.wav"))[
        0
    ]  # adjust to your layout
    audio, sr = sf.read(clip, dtype="int16")
    assert sr == 16000
    audio = np.pad(audio, (max(0, 32000 - len(audio)), 0))[-32000:]
    assert model.predict(audio)[RESULT_KEY] >= 0.5
```

### 5.4 Stride 2 safety check (from the plan)

Before relying on stride 2, check on your recorded positives that the score stays above the threshold for at least three consecutive frames. Write a small script that slides a 25-frame window across each positive clip one frame at a time, prints the scores, and counts the longest run at or above 0.5. If any positive has a run of one frame only, stride 2 could miss it; in that case, raise `slow_ms` so stride 2 engages less often, and record the finding.

**Done when:** the fake-model tests pass, the fixture test passes on the dev PC, and a quick script playing a positive fixture through the whole path (queue to consumer) fires `on_wake` once.

---

## Step 6. Sarvam STT component

One WebSocket connection per utterance, built from what your probe proved. Copy the calls (`AsyncSarvamAI`, `speech_to_text_realtime_streaming.connect`, `send_realtime_audio_input`, `send_realtime_ping`, the event names) from `probes/sarvam_probe.py`, not from memory.

### 6.1 Interface

```python
# src/vesper/stt/base.py
from dataclasses import dataclass
from typing import Protocol
import asyncio


@dataclass
class SttResult:
    text: str | None  # None means nothing usable was heard
    reason: str  # "final" | "no_speech" | "hard_cap" | "error" | "cancelled"


class Stt(Protocol):
    async def transcribe(
        self,
        frames: "asyncio.Queue[bytes]",
        on_partial,
        preroll: list[bytes] | None = None,
    ) -> SttResult: ...
```

The daemon holds an `Stt`. Tests use a `FakeStt`. This also keeps the door open for the local recogniser in Phase 2.

### 6.2 The Sarvam implementation

```python
# src/vesper/stt/sarvam.py
import asyncio, base64, logging, time
from sarvamai import AsyncSarvamAI
from sarvamai.types import RealtimeAudioInput, RealtimePing  # confirmed in Phase 0
from ..secrets import get_secret
from .base import SttResult
from .breaker import CircuitBreaker

log = logging.getLogger("vesper.stt")
b64 = lambda pcm: base64.b64encode(pcm).decode("utf-8")


class SarvamStt:
    def __init__(self, cfg, breaker: CircuitBreaker | None = None):
        self.cfg = cfg
        self.client = AsyncSarvamAI(api_subscription_key=get_secret("sarvam"))
        self.breaker = breaker or CircuitBreaker(failures=3, cool_off_s=60)

    def _open(self):
        return self.client.speech_to_text_realtime_streaming.connect(  # same arguments as the probe
            language_code="te-IN",
            model="saaras:v3-realtime",
            mode="translate",
            encoding="linear16",
            sample_rate=16000,
            silence_duration_ms=500,
        )

    async def transcribe(self, frames, on_partial, preroll=None) -> SttResult:
        if not self.breaker.allow():
            return SttResult(
                None, "error"
            )  # the caller shows "speech service unavailable"
        spoken = asyncio.Event()
        sent: list[bytes] = []  # buffered for replay (6.3)
        try:
            async with self._open() as ws:
                sender = asyncio.create_task(self._sender(ws, frames, preroll, sent))
                pinger = asyncio.create_task(self._pinger(ws))
                receiver = asyncio.create_task(self._receiver(ws, on_partial, spoken))
                tasks = [sender, pinger, receiver]
                try:
                    return await self._wait(tasks, receiver, spoken)
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(
                        *tasks, return_exceptions=True
                    )  # cancel all three together, always
        except asyncio.CancelledError:
            raise
        except Exception:
            self.breaker.record_failure()
            log.exception("stt failed")
            return SttResult(None, "error")

    async def _wait(self, tasks, receiver, spoken) -> SttResult:
        t = self.cfg.timeouts
        spoke = asyncio.create_task(spoken.wait())
        try:
            if not await self._race(
                {spoke, receiver}, tasks, t.no_speech_s
            ):  # 8 s for speech to start
                return SttResult(None, "no_speech")
            if not await self._race(
                {receiver}, tasks, t.hard_cap_s
            ):  # 30 s hard cap on the whole utterance
                return SttResult(None, "hard_cap")
        finally:
            spoke.cancel()
        text = receiver.result()
        self.breaker.record_success()
        return SttResult(text, "final" if text else "no_speech")

    async def _race(self, goals: set, tasks, timeout: float) -> bool:
        """Wait until one of `goals` finishes (True) or the timeout passes (False). If the sender,
        pinger or receiver fails first, raise its error now instead of waiting out the timeout."""
        done, _ = await asyncio.wait(
            {*goals, *tasks}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        for d in done:
            if not d.cancelled() and d.exception() is not None:
                raise d.exception()
        return bool(done & goals)

    async def _sender(self, ws, frames, preroll, sent):
        for pcm in preroll or []:  # push-to-talk pre-roll only
            sent.append(pcm)
            await ws.send_realtime_audio_input(RealtimeAudioInput(audio=b64(pcm)))
        while True:
            pcm = await frames.get()  # already drained of the wake cue
            sent.append(pcm)
            await ws.send_realtime_audio_input(RealtimeAudioInput(audio=b64(pcm)))

    async def _pinger(self, ws):
        while True:
            await asyncio.sleep(5)  # 5 s; no pings means a 1008 close at 60 s
            await ws.send_realtime_ping(RealtimePing())

    async def _receiver(self, ws, on_partial, spoken: asyncio.Event):
        async for ev in ws:
            if ev.event == "vad.speech_start":
                spoken.set()
            elif ev.event == "transcript.partial":
                on_partial(ev.text)
            elif ev.event == "transcript.final":
                return ev.text  # final-only: partials are display, not input
        return None
```

Points that came from Phase 0:

- **Real-time pacing.** The sender reads frames from the live queue, so audio goes out at real-time speed on its own. A test that feeds frames from a file must pace itself, as the probe did.
- **`speech_end` is not your voice stopping.** It fires after the 500 ms silence window, then the final arrives about 63 ms later. Mark `speech_end` from the event.
- **A 1008 close is a normal event** (the connection ended). It counts toward the breaker only if it happens during an active utterance.
- **Short words may never trigger VAD** (you saw "play" and "mute" fail). The 8 s no-speech timeout then ends the turn cleanly. Phase 2's local grammar is the real fix.
- **The agent sees text only**, never audio and never partials.
- **A broken sender, pinger or receiver ends the utterance now.** The first version waited only for the "speech started" event and then for the receiver, so a failed send (for example the socket dying mid-utterance) went unnoticed until the 8 s no-speech timeout, and the failure was never counted by the breaker. `_race` waits on the goal and on all three tasks together and raises the first task error, which `transcribe` turns into an `error` result and a breaker failure.

**Tests** (`tests/test_sarvam_stt.py`, no network: a fake WebSocket stands in for Sarvam): a normal final; no speech times out; the hard cap; a send failure is an error and counts toward the breaker; a receiver failure is an error; an open breaker skips the connection; a cancel leaves no tasks running. Seven tests, all passing against the fake.

### 6.3 Circuit breaker and replay

```python
# src/vesper/stt/breaker.py
import time


class CircuitBreaker:
    """Closed until `failures` in a row; then open for `cool_off_s`, then one trial."""

    def __init__(self, failures=3, cool_off_s=60.0):
        self.failures, self.cool_off_s = failures, cool_off_s
        self._count, self._opened_at = 0, None

    def allow(self) -> bool:
        if self._opened_at is None:
            return True
        if time.monotonic() - self._opened_at >= self.cool_off_s:
            return True  # half-open: allow one trial
        return False

    def record_failure(self):
        self._count += 1
        if self._count >= self.failures:
            self._opened_at = time.monotonic()

    def record_success(self):
        self._count, self._opened_at = 0, None
```

**Replay.** The plan asks for "replay of the utterance audio buffered since the trigger". With one connection per utterance this means: if the connection fails during the first second or two (before any `speech_start`), open a fresh connection once and resend the audio collected in `sent`, instead of asking you to repeat yourself. Implement it as one retry inside `transcribe`: on a connection error before `spoken` is set, reconnect, resend `sent` in order (at full speed, no pacing, since it is catching up), then continue with live frames. Cap it at one retry per utterance, and count both failures toward the breaker. If the second attempt also fails, return `SttResult(None, "error")`.

Tests (with a fake client; the real service is not called in `make test`):

```python
# tests/test_breaker.py
from vesper.stt.breaker import CircuitBreaker


def test_opens_after_n_failures_and_recovers(monkeypatch):
    b = CircuitBreaker(failures=2, cool_off_s=10)
    b.record_failure()
    assert b.allow()
    b.record_failure()
    assert not b.allow()
    import time

    t = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: t + 11)
    assert b.allow()  # half-open trial
    b.record_success()
    assert b.allow()
```

Write a second test with a `FakeWs` object that yields scripted events (`session.begin`, `vad.speech_start`, `transcript.final`) to cover: normal final, no speech until 8 s (use a short `no_speech_s`), hard cap, a connection that raises on `send`, and that all three tasks are cancelled on every exit path (check `asyncio.all_tasks()` after the call returns).

**Done when:** `jarvisctl`-free manual run: a short script that wires `MicThread`, a `SarvamStt` and prints `SttResult` for a spoken sentence, and the fake-ws tests pass. Check the real service once with a Telugu-English sentence.

---

## Step 7. `AgentBackend` and `LangChainBackend`

This step has its own document, **Phase 1, Step 7: the agent backend** (v1.2), because it is the riskiest step and the code is long. It holds the tested code (`backend.py`, `hitl.py`, `middleware.py`, `langchain_backend.py`), the tests, the stage walkthrough, the probes, the eval hook and the troubleshooting. This section keeps the order of work, the status, and what changed from the earlier version of this guide. **Where the two differ, the Step 7 document wins.**

All imports and payload shapes were checked against the installed packages (langchain 1.5.2, langgraph 1.2.24, langgraph-checkpoint-sqlite 3.1.3, langchain-openai 1.8.5, Python 3.13). Pin them in `uv.lock`, and re-run the tests after any upgrade.

### 7.1 Status after the first real-model run (Nov 28)

| Stage | What | Result |
| --- | --- | --- |
| A | `probes/tool_smoke.py`: structured and streamed tool calls, the agent loop, a second system message | Pass. The server rejects a second system message |
| B | `scripts/try_agent.py --once`: events from the real model | Pass: `tool_started` once with full arguments, tokens, one `answer`, nothing parked. First token 1450 ms, total 1584 ms for a one-tool turn |
| C | A tool with arguments, and a tool that raises | Pass for `add` and `boom` (a failed tool becomes `ok: false` and the turn still answers). `get_time` not yet seen |
| D | `ask_user`: answered, unanswered, killed while waiting | **Open.** The interrupt and the resume work, but the model usually asks in plain text instead of calling `ask_user` |
| E | Argument validation | Not started, on purpose: no schema-invalid calls so far |
| Eval | `make eval-agent` | 3 pass, 1 fail, 3 error, 3 skip. `agent-multi-01` passes (the date fix works). The four failing cases are the `ask_user` problem |

### 7.2 What changed from the earlier version of this step

- **Resume decision.** HITL has a `respond` decision that returns the user's text as the `ask_user` tool's normal result. The earlier text used `reject`, which marks the result as an error. Both the answer and the timeout note use `respond`.
- **The date goes in the user message**, as `[Saturday 14 November 2026, 03:21, TZ]` before the text, on every turn. A second system message is rejected by llama-server, and `create_agent(system_prompt=...)` already makes the first.
- **`ToolErrorMiddleware`.** A tool that raises ends the whole run by default. This middleware turns the exception into an error tool result. It logs the traceback, so you will see one in `try_agent.py`; that is expected.
- **`ModelCallLimitMiddleware(run_limit=8, exit_behavior="end")`** replaces the hand-written counter. A runaway loop ends the run without raising.
- **Interrupt payload:** `{"action_requests": [{name, args, description}], "review_configs": [...]}`, parsed in one place (`parse_interrupt`, key in `ACTION_REQUESTS`). Pending questions are read with `aget_state(config).tasks[].interrupts`, which survives a process restart on the same SQLite file; `pending_threads()` uses it at daemon start-up (step 8.4).
- **`AsyncSqliteSaver` keeps the process alive** until `await conn.close()`. Close it on shutdown and in test teardown.
- **`llm_api_key()`.** `get_secret` raises when no secret exists, so the backend wraps it and falls back to `"none"` for a local server. A hosted model needs `LLM_API_KEY` or the keyring entry `jarvis` / `llm`.
- **`ArgValidationMiddleware`** is a stub only (Stage E).
- **Eval hook.** `AgentEvalBackend` (`src/vesper/eval/agent_backend.py`) and `ScriptedModel` (`src/vesper/eval/scripted.py`) drive the real backend from each case's `script`. Register it as `BACKENDS["langchain"]`, add the `eval-agent` make target, and un-skip the `hitl` cases. Details are in section 10 of the Step 7 document.

### 7.3 Open problem: the model asks in plain text

On the real model, a request with a missing detail ("Remind me to call Ravi") usually gets a spoken question as a normal `answer`, not an `ask_user` call. Across 360 responses in `probes/ask_consistency.py`, `ask_user` was called twice. Temperature (0 and 0.2), the clock and the prompt cache made no difference, so it is a steady habit, not randomness. A question returned as an `answer` ends the turn, so the supervisor goes to `IDLE` and the user's reply starts a new turn with no memory of the question: the v1 lesson in the Design, reproduced.

When the details are present the model is fine: the right tool 180 of 180 times, and never over-asking.

The plan, in the Step 7 document, section 7.3: measure an explicit "ask only through `ask_user`" rule with the new `ask_rule` probe conditions; if it works, move it into `SYSTEM_PROMPT` and strengthen the `ask_user` docstring; if it is not enough, add a guard in the backend that turns a trailing question into an `ask_user` event. None of this has been run against the real model yet. Separately, make `set_reminder` take `when` as an ISO 8601 string and parse it in the tool, because the model passed `'tomorrow at nine'` raw, and find the cause of an empty `answer` after a resume.

**Why Phase 0 missed it.** The Phase 0 probe counted text ending in `?` as asking, so ADR 0001's "asks instead of guessing 9/9" may be plain-text questions. This does not change the model choice for Phase 1; it changes what that table cell means.

### 7.4 Done when

- The 11 backend tests and the 10 eval-hook tests pass.
- Stages A to C pass on the real model (done), and Stage D passes: an answered question, an unanswered one (timeout) and a killed-while-waiting one with `--recover` all end with an `answer` and nothing parked.
- `ask_consistency.py` shows `ask_user` on nearly every run of the should-ask prompts and on none of the should-not-ask ones.
- The agent and human-in-the-loop eval cases that belong to Phase 1 pass through the real backend, including `hitl-ask-when-missing-01`, the timeout, repeated pause and resume, and restart-while-waiting cases. `agent-multi-01` already passes.

---

## Step 8. Wire the daemon: wake sequence, push-to-talk, hotkey

Everything so far was tested alone. This step connects them. Keep the orchestration in one small class so the sequence is readable in one place.

### 8.1 Fan out the audio

Two things need the microphone frames: the wake consumer (while idle) and the STT sender (while listening). A single `asyncio.Queue` shared by both would split frames between them, because each `get()` removes a frame. Use a small hub that gives every consumer its own queue.

```python
# src/vesper/audio/hub.py
import asyncio


class FrameHub:
    """Copies every mic frame into each subscriber's own bounded queue."""

    def __init__(self):
        self._subs: dict[str, asyncio.Queue] = {}

    def subscribe(self, name: str, maxsize: int = 50) -> asyncio.Queue:
        q = self._subs[name] = asyncio.Queue(maxsize=maxsize)
        return q

    def unsubscribe(self, name: str) -> None:
        self._subs.pop(name, None)

    def publish(self, frame) -> None:  # called on the event loop by the mic thread
        for q in self._subs.values():
            if q.full():
                q.get_nowait()  # drop the oldest; never block
            q.put_nowait(frame)
```

Change `MicThread._put` to call `self.sink(frame)` where `sink` is `hub.publish`. The wake consumer subscribes once at start-up as `"wake"`. The STT queue is subscribed for the duration of one utterance (`hub.subscribe("stt")` after the drain, `unsubscribe` in a `finally`), so it contains only audio that arrived after the drain by construction.

### 8.2 The session controller

```python
# src/vesper/session.py
import asyncio, logging
from .protocol import CommandType, Event, EventType, State, error
from .audio.wake import drain
from .logging import new_turn_id

log = logging.getLogger("vesper.session")


class Session:
    """One listening session: trigger, cue, drain, STT, hand the text to the supervisor."""

    def __init__(self, cfg, bus, state, hub, mic, stt, supervisor, cue):
        self.cfg, self.bus, self.state, self.hub = cfg, bus, state, hub
        self.mic, self.stt, self.sup, self.cue = mic, stt, supervisor, cue
        self._task: asyncio.Task | None = None
        self._ptt_open: asyncio.Event | None = None

    # --- triggers -------------------------------------------------------
    def on_wake(self, score: float) -> None:
        self._begin("wake", {"score": round(score, 3)})

    def on_ptt(self, action: str) -> None:
        listening = (
            self._ptt_open is not None
            and not self._ptt_open.is_set()
            and self.state.get() == "LISTENING"
        )
        if action == "toggle":
            action = "stop" if listening else "start"
        if action == "start":
            self._ptt_open = asyncio.Event()
            self._begin("ptt", {})
        elif action == "stop" and self._ptt_open:
            self._ptt_open.set()  # releasing the key ends the utterance

    def _begin(self, source: str, data: dict) -> None:
        if self.state.get() != "IDLE" or (self._task and not self._task.done()):
            return  # a turn or session is already running
        turn_id = new_turn_id()
        self.state.set(State.LISTENING, turn_id)
        self.bus.emit(
            Event(
                type=EventType.WAKE,
                turn_id=turn_id,
                data={
                    "source": source,
                    "threshold": self.cfg.wakeword.threshold,
                    **data,
                },
            )
        )
        self._task = asyncio.create_task(self._listen(turn_id, source))

    # --- the sequence ---------------------------------------------------
    async def _listen(self, turn_id: str, source: str) -> None:
        q = None
        try:
            preroll = None
            if source == "wake":
                await (
                    self.cue.play()
                )  # chime ends first, so the cue is never transcribed
                drain(
                    self.hub._subs.get("wake")
                )  # and the wake phrase itself is never sent
            else:
                preroll = self.mic.preroll()  # push-to-talk keeps the first syllable
            q = self.hub.subscribe("stt")
            result = await self._transcribe(q, preroll, turn_id, source)
            if result.text:
                self.bus.emit(
                    Event(
                        type=EventType.FINAL,
                        turn_id=turn_id,
                        data={"text": result.text, "source": "cloud"},
                    )
                )
                self.sup.start_text_turn(
                    result.text
                )  # the supervisor moves LISTENING to THINKING
            else:
                self.bus.emit(
                    error(turn_id, result.reason, "no usable speech", recoverable=True)
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("session failed")
            self.bus.emit(error(turn_id, "internal", recoverable=True))
        finally:
            if q is not None:
                self.hub.unsubscribe("stt")
            drain(self.hub._subs.get("wake"))  # drain again before IDLE
            if not self.sup.busy:  # a turn only exists when we had text
                self.state.force_idle(turn_id)

    async def _transcribe(self, q, preroll, turn_id, source):
        on_partial = lambda t: self.bus.emit(
            Event(
                type=EventType.PARTIAL,
                turn_id=turn_id,
                data={"text": t, "source": "cloud"},
            )
        )
        task = asyncio.create_task(self.stt.transcribe(q, on_partial, preroll))
        if source == "ptt" and self._ptt_open:
            waiter = asyncio.create_task(self._ptt_open.wait())
            done, _ = await asyncio.wait(
                {task, waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done and not task.done():
                await asyncio.sleep(
                    0.6
                )  # let the final arrive after the key is released
            waiter.cancel()
        return await task
```

Details worth getting right:

- **The drain is on the wake queue and the new STT queue starts empty.** Because the STT queue is created after the drain, no stale audio can reach Sarvam; because the wake queue is drained at the end, the chime and any assistant sound are never scored.
- **A session ends in one of two ways.** Either there is text, so the supervisor owns the turn and its `finally` returns to `IDLE`, or there is not, so the session's own `finally` does. There is no path without one of them.
- **PTT end.** While the key is held the STT task runs; on release the controller gives the final a short grace period. Sarvam's own VAD still closes the utterance; PTT only guarantees it will not start late.

### 8.3 The wake cue

The cue must be short and finish before the drain.

```python
# src/vesper/audio/cue.py
import asyncio, shutil


class Cue:
    def __init__(self, wav_path, timeout_s=2.0):
        self.wav_path, self.timeout_s = wav_path, timeout_s
        self.player = (
            shutil.which("pw-play") or shutil.which("paplay") or shutil.which("aplay")
        )

    async def play(self) -> None:
        if not self.player:
            return
        proc = await asyncio.create_subprocess_exec(
            self.player,
            str(self.wav_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), self.timeout_s)
        except TimeoutError:
            proc.kill()
```

Record or generate a 200 to 300 ms chime (a `sox` command makes one: `sox -n -r 16000 cue.wav synth 0.25 sine 880 fade h 0.01 0.25 0.1`). Keep it away from the speech band's peak and quiet; it plays out of the speakers and will be heard by the microphone.

### 8.4 Daemon assembly, restart recovery and shutdown

Replace the first-version `daemon/__main__.py` with the full assembly. The order matters.

1. Load config, set up logging, create `state_dir`.
2. Create the bus, state machine and frame hub.
3. Open the checkpointer and build `LangChainBackend` (with a health check: call the model once with a tiny prompt; if it fails, still start, but emit an `error` event and retry in the background).
4. Create the supervisor, STT, cue and session.
5. Start the mic thread (sink is `hub.publish`) and the wake consumer.
6. **Recover pending questions.** Ask the backend for threads with an unanswered interrupt (`backend.pending_threads()`: read the checkpointer's state per thread; implement it against the installed API) and resume each with `None`, so the model gets the timeout instruction and the thread is closed. Emit an `error` event (`code="recovered_after_restart"`) for each. Nothing is spoken or done silently.
7. Create the API app and run uvicorn as a task.
8. On SIGTERM, cancel the session and the supervisor, stop the mic thread, close the checkpointer and the STT client, then exit. `systemctl stop` must finish in under a few seconds.

Use a single `asyncio.TaskGroup` for the long-running tasks so one failing task brings the daemon down loudly (and systemd restarts it) instead of dying silently. The mic thread's `on_failure` should emit an error event and retry as in 5.1.

Add `jarvisctl ptt` (sends `push_to_talk` with `action` start, waits for Enter, then sends stop; `jarvisctl ptt toggle` sends `toggle`, which the session resolves from its own state). On Plasma and Wayland there is no global key grab for ordinary apps; the dependable route is a KDE custom shortcut (System Settings, Shortcuts, Add Command) that runs `jarvisctl ptt toggle`. That is the hotkey spike: confirm a held-key or toggle works from a shortcut, and record the result for D6-adjacent notes.

### 8.5 Manual end-to-end test

```bash
uv run python -m vesper.daemon            # terminal 1
uv run jarvisctl tail                      # terminal 2
# say "hey vesper", wait for the chime, then: "what is two plus two"
```

You should see, in order: `state_changed` (LISTENING), `wake_detected`, `transcript_partial` events, `transcript_final`, `state_changed` (THINKING), `token` events, `answer`, `trace`, `state_changed` (IDLE). Repeat with push-to-talk, with typed text, and with a question that makes the agent ask you something (for example "set a reminder", which has no time). The agent's `ask_user` event shows in `tail`; answer by typing `jarvisctl say "tomorrow at nine"`, which sends `submit_text` (the daemon treats it as the reply because it is waiting for one).

**Done when:** all of those work, and a false wake (trigger, then stay silent) times out at 8 s, drains and returns to idle.

---

## Step 9. systemd user units and `jarvisctl`

Use the units from the plan, with two changes for your setup: your model and flags, and the right module and path.

```ini
# ~/.config/systemd/user/llama-server.service
[Unit]
Description=llama.cpp server for Vesper

[Service]
ExecStart=/usr/local/bin/llama-server -hf unsloth/Qwen3.5-9B-GGUF:Q4_K_M --jinja -c 8192 --host 127.0.0.1 --port 8080
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

```ini
# ~/.config/systemd/user/jarvisd.service
[Unit]
Description=Vesper voice assistant daemon
Wants=llama-server.service
After=llama-server.service

[Service]
ExecStart=%h/path/to/vesper/.venv/bin/python -m vesper.daemon
Restart=on-failure
RestartSec=2
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
```

Edit before use:

- Replace `/usr/local/bin/llama-server` with the real path (`which llama-server`; your Phase 0 notes show the command as `llama serve`, so use whichever form your install provides). With `-hf` the first start downloads the model into the llama.cpp cache; run the command once by hand first so the service does not time out downloading.
- Replace `%h/path/to/vesper` with the real repository path. Use the repository's virtual environment, not a global Python.
- Add `-ngl 99` or your GPU offload flags if you use them day to day, matching how you ran the probe.

```bash
systemctl --user daemon-reload
systemctl --user enable --now llama-server jarvisd
journalctl --user -u jarvisd -f
```

Checks that matter for a service, which the foreground run hides:

- **The keyring.** Run `systemctl --user restart jarvisd` and confirm that `get_secret("sarvam")` works from the service. If it fails, the Secret Service provider (KWallet) is not unlocked or not reachable from the service's environment; fix that before going further.
- **The microphone.** The service must see the same audio devices as your login session (PipeWire runs per user, so it normally does).
- **Startup order.** The daemon should start even if llama-server is slow; the model health check in 8.4 handles that.
- **Logs.** `journalctl --user -u jarvisd` shows stderr; the JSON log in `state_dir` has the structured lines.

Autostart for the popup and tray is by XDG entries in `~/.config/autostart/` (see step 10). If a later adapter needs `WAYLAND_DISPLAY` and the service does not see it, start the daemon from the graphical session instead.

Add `jarvisctl start | stop | restart | logs` as thin wrappers over `systemctl --user` and `journalctl --user`. Keep them dumb.

**Done when:** after a reboot and login, `jarvisctl status` answers without you starting anything, and "hey vesper" works.

---

## Step 10. First clients

Do not start this until the protocol has been stable for a few days. Each client is a thin reader of events and sender of commands; none contains logic.

### 10.1 `jarvisctl tail`

Already done in step 4. Add colour by event type and a `--turn ID` filter if you find yourself wanting them.

### 10.2 Textual TUI skeleton

```python
# src/vesper/clients/tui.py
import asyncio, json
from pathlib import Path
import websockets
from textual.app import App, ComposeResult
from textual.widgets import Footer, Header, Input, RichLog, Static
from ..config import load_config


class VesperTui(App):
    TITLE = "Vesper"
    BINDINGS = [("ctrl+c", "quit", "Quit")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("state: …", id="state")
        yield RichLog(id="log", wrap=True, markup=False)
        yield Input(placeholder="Type a command, or say 'hey vesper'", id="input")
        yield Footer()

    async def on_mount(self) -> None:
        self.cfg = load_config()
        self.token = Path(self.cfg.api.token_file).read_text().strip()
        self.last_seq = None
        self.state_name = "IDLE"
        self.ws = None
        self.run_worker(self._connect(), exclusive=True)

    async def _connect(self) -> None:
        while True:  # reconnect forever; the daemon may restart
            try:
                url = f"ws://{self.cfg.api.host}:{self.cfg.api.port}/ws?token={self.token}"
                if self.last_seq is not None:
                    url += f"&since={self.last_seq}"
                async with websockets.connect(url) as ws:
                    self.ws = ws
                    async for raw in ws:
                        self._show(json.loads(raw))
            except Exception:
                self.query_one("#state", Static).update("state: disconnected, retrying")
            self.ws = None
            await asyncio.sleep(1.5)

    def _show(self, ev: dict) -> None:
        self.last_seq = ev.get("seq", self.last_seq)
        t, d = ev["type"], ev["data"]
        log = self.query_one("#log", RichLog)
        if t == "state_changed":
            self.state_name = d["state"]
            self.query_one("#state", Static).update(f"state: {d['state']}")
        elif t == "transcript_final":
            log.write(f"you:    {d['text']}")
        elif t == "answer":
            log.write(f"vesper: {d['text']}")
        elif t == "ask_user":
            log.write(f"vesper asks: {d['question']}")
        elif t == "tool_started":
            log.write(f"  → {d['tool']} {d.get('args_summary', '')}")
        elif t == "error":
            log.write(f"! {d['code']}: {d.get('message', '')}")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text, event.input.value = event.value.strip(), ""
        if text and self.ws:
            # The daemon decides whether this answers a pending question or starts a new turn.
            await self.ws.send(
                json.dumps({"type": "submit_text", "data": {"text": text}})
            )


def main():
    VesperTui().run()
```

Register `vesper-tui` in `pyproject.toml` scripts. Test by killing the daemon while the TUI is open: it must show "disconnected, retrying" and recover when the daemon returns, without a crash.

### 10.3 Tray icon

A tray icon shows state (idle, listening, thinking) and offers Quit, Restart and Open TUI. On Plasma, Qt's `QSystemTrayIcon` uses the StatusNotifier protocol and works on Wayland. If you build the popup in Qt (10.4), put the tray in the same process to avoid a second Qt event loop. If you choose another popup technology, `pystray` is the lighter option, but check its behaviour on Plasma and Wayland before relying on it. The tray reads the same WebSocket stream and changes its icon on `state` events.

### 10.4 Popup spike and decision D6

D6 is "how does the Siri-style listening popup work on Plasma and Wayland". Settle it with a time-boxed spike (half a day per option, stop at the box), because Wayland restricts what ordinary windows may do. Candidates:

| Option | Idea | What to check |
| --- | --- | --- |
| A. Qt window with layer-shell | A PySide6 window turned into a layer-shell surface (overlay layer, top centre, no focus) | Whether a Python binding for layer-shell is available and works on KWin; this is the cleanest result if it does |
| B. Plain frameless Qt window plus a KWin rule | A frameless, always-on-top, non-focusable window; use a KWin window rule to place it and keep it above | Whether it stays above full-screen apps and does not steal focus; a KWin rule is a one-time setup step |
| C. A web page in a minimal browser window | The web UI (Phase later) shown in an app window | Probably the same focus and placement limits as B, with a browser's overhead |
| D. Desktop notifications | Native notifications with updating text | No custom visuals; likely the simplest fallback |

Minimal popup for options A and B, using Qt's own WebSocket client so there is no asyncio bridge:

```python
# spikes/popup.py
import json, sys
from pathlib import Path
from PySide6.QtCore import Qt, QUrl
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget
from PySide6.QtWebSockets import QWebSocket
from vesper.config import load_config


class Popup(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.label = QLabel("")
        self.label.setStyleSheet(
            "color:white;background:rgba(20,20,30,220);padding:14px;border-radius:14px;font-size:18px"
        )
        lay = QVBoxLayout(self)
        lay.addWidget(self.label)
        cfg = load_config()
        token = Path(cfg.api.token_file).read_text().strip()
        self.ws = QWebSocket()
        self.ws.textMessageReceived.connect(self.on_message)
        self.ws.open(QUrl(f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"))

    def on_message(self, raw: str):
        ev = json.loads(raw)
        t, d = ev["type"], ev["data"]
        if t == "state_changed":
            if d["state"] == "IDLE":
                self.hide()
            elif d["state"] == "LISTENING":
                self.show_text("Listening…")
            elif d["state"] == "THINKING":
                self.show_text("Thinking…")
        elif t == "transcript_partial":
            self.show_text(d["text"])
        elif t == "transcript_final":
            self.show_text(d["text"])
        elif t == "answer":
            self.show_text(d["text"])

    def show_text(self, text):
        self.label.setText(text)
        self.adjustSize()
        screen = self.screen().availableGeometry()
        self.move(
            screen.center().x() - self.width() // 2, screen.top() + 60
        )  # may be ignored on Wayland
        self.show()


app = QApplication(sys.argv)
p = Popup()
sys.exit(app.exec())
```

Measure for each option: time from `wake_detected` to the popup visible (target under 150 ms), whether it takes keyboard focus (it must not), whether it appears over a full-screen window, whether it sits where you asked, and whether it survives a daemon restart (reconnect logic is the same as the TUI's). Record the choice, the rejected options and the reason as `docs/adr/0002-popup.md`, and that closes D6. If all four options disappoint, fall back to D (notifications) for now and keep the protocol as is: the popup is a client, and a better one can replace it later without touching the daemon.

---

## Step 11. Wake-word logging

A JSON line per wake, a clip per wake, and rate-limited near-miss clips, all written off the audio path. Track W in the plan holds the review routine and the retention rules (a rolling week or a few hundred clips, local only, tell the household).

### 11.1 Record format

```json
{"ts": "2026-11-14T10:15:02+05:30", "turn_id": "a1b2c3d4e5f6", "score": 0.71, "threshold": 0.5,
 "stride": 1, "avg_ms": 44.2, "outcome": "transcript", "clip": "wake/20261114T101502.wav"}
```

`outcome` is `transcript`, `empty` or `timeout`; the session controller sets it when the session ends (a `final` text means `transcript`; the `no_speech` reason means `timeout`; an empty final means `empty`). Empty and timeout rows are the probable false wakes and the first thing to review.

### 11.2 What to write, and how

- **A clip per wake.** The wake consumer already has the 2 s window in memory when it fires. Copy it (a copy of the 25 frames) and hand it to a writer. Also keep about 1 s of audio that follows if you want to hear what came next; the STT queue sees that audio anyway.
- **Near-miss clips.** When the peak score in a window is between about 0.3 and the threshold, save the window, at most one per 10 s, with its score in the filename.
- **Off the audio path.** A single background writer thread, fed by a bounded `queue.Queue` with `put_nowait`; if it is full, drop the clip and count the drop. The wake consumer never writes a file itself.
- **Config.** `wakeword.save_clips` (default true), and a retention limit applied by the writer when it starts and once a day.
- **Weekly review.** A script, `scripts/wake_review.py`, that prints counts by outcome, lists the empty and timeout clips by score, and lists near-miss clips so you can listen to them. It is a Phase 1 deliverable only in its simplest form (a table to the terminal).

```python
# src/vesper/audio/wakelog.py
import json, queue, threading, time, wave
from pathlib import Path
import numpy as np


class WakeLogger(threading.Thread):
    def __init__(self, log_dir: Path, keep: int = 300):
        super().__init__(daemon=True, name="wakelog")
        self.dir, self.keep = Path(log_dir), keep
        (self.dir / "wake").mkdir(parents=True, exist_ok=True)
        self.q: queue.Queue = queue.Queue(maxsize=32)
        self.dropped = 0

    def submit(self, record: dict, audio: np.ndarray | None) -> None:
        try:
            self.q.put_nowait((record, audio))
        except queue.Full:
            self.dropped += 1

    def run(self):
        while True:
            record, audio = self.q.get()
            if audio is not None:
                name = (
                    f"wake/{time.strftime('%Y%m%dT%H%M%S')}-{record['score']:.2f}.wav"
                )
                with wave.open(str(self.dir / name), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(16000)
                    w.writeframes(audio.astype(np.int16).tobytes())
                record["clip"] = name
            with open(self.dir / "wake.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
            self._trim()

    def _trim(self):
        clips = sorted((self.dir / "wake").glob("*.wav"))
        for old in clips[: max(0, len(clips) - self.keep)]:
            old.unlink(missing_ok=True)
```

The `outcome` is only known at the end of the session, so write a second line, or hold the record until the session reports its outcome and then submit once. Pick one and keep it simple: the second option (hold, then submit) means a crash can lose a record, which is acceptable.

**Done when:** a wake produces a line and a clip; a quiet minute with nothing but near-miss phrases produces rate-limited near-miss clips; the audio path's timing does not change (compare the `predict` timings before and after).

---

## Step 12. Fault injection

Every fault must end with an `error` event, state `IDLE`, and a working next turn. Write each as a test first where it can be automated, and run the rest by hand and record the result.

| Fault | How to inject | Expected result |
| --- | --- | --- |
| llama-server dies mid-answer | `systemctl --user kill -s KILL llama-server` during a turn | `error` (`model_unavailable`), `IDLE`, next turn works after restart |
| Network lost during an STT session | Turn networking off for the test, or use a fake socket that closes | `error`, breaker counts a failure, `IDLE`; after three in a row the breaker opens and says so |
| Mic read fails | A test double whose `read()` raises | `error` (`mic_failed`), retry with backoff, no tight loop |
| Tool raises | A dummy tool that throws | The error returns to the model as a tool result; the turn finishes |
| `ask_user` unanswered | Leave it until the silence timeout | Resumes with the timeout instruction; `thread_parked` false |
| Daemon restarts while a question is pending | Kill `jarvisd` in `AWAITING_REPLY` | On restart the pending run resumes with the timeout note or expires; never left parked |
| False wake (nobody speaks) | Trigger the wake word and stay silent | Times out at 8 s, drains, returns to `IDLE` |
| Client disconnects | Kill the TUI | The daemon carries on; the client reconnects with `since` and gets what it missed |
| Wake while busy | Say "hey vesper" during a turn | Ignored; no second session |
| Two triggers at once | PTT and wake together | One session only |
| Slow client | A test client that never reads | Dropped by the bus; daemon unaffected |
| Garbage command | Send invalid JSON and unknown command types | Rejected; daemon unaffected |
| Model returns plain text for a tool | Point the agent at a server without `--jinja` | Clear error, no hang |

Automate the first seven rows with fakes in `tests/test_faults.py` (fake backend, fake STT, fake mic), and keep the real-process ones (kill llama-server, kill the daemon, network off) as a checklist in `docs/fault-injection.md` with the date and result of each run. Add the failing cases to `src/vesper/eval/cases/` so they stay in the harness.

**Done when:** every row passes, and the checklist file is committed.

---

## Step 13. Latency baseline, idle CPU and the G1 gate

### 13.1 The baseline table

Take at least 30 real turns across typed, push-to-talk and wake-word triggers, with the real model, on the laptop (and on the dev PC if both matter). Use the trace marks the supervisor already writes and add the audio-side ones:

| Mark | Meaning |
| --- | --- |
| `wake` | Wake detected |
| `cue_end` | Chime finished |
| `ws_open` | Sarvam connection open |
| `speech_start` | `vad.speech_start` |
| `speech_end` | `vad.speech_end` (after the 500 ms silence window) |
| `final_transcript` | Final text arrived |
| `agent_start` | Agent called |
| `first_token` | First answer token |
| `answer` | Full answer ready |
| `turn_end` | Back to `IDLE` |

Summarise with `vesper.trace.summarise("trace.jsonl")` and put p50 and p95 per mark in `docs/latency-baseline.md`, next to the Phase 0 numbers (Sarvam final about 63 ms after speech end; model p50 1.3 s, p95 4.1 s). Say what machine it ran on. The baseline's job is to be the number later phases are compared against, so also note the model flags and the context size.

### 13.2 Idle CPU, and under load

Measure the daemon's CPU use with every-frame wake scoring on a quiet machine, then while llama-server is generating:

```bash
pidstat -p $(systemctl --user show -p MainPID --value jarvisd) 5 12     # or: top -b -n 12 -d 5 -p <pid>
```

Record the figures. Then run the load test from the plan: while llama-server generates, or under `stress-ng --cpu 4 --timeout 60s`, play a recorded "hey vesper" fixture near the microphone (or inject it into the queue) and check that:

- The consumer keeps scoring (stride 2 is acceptable) and the wake queue never stays full.
- The wake still fires.
- `WakeStats` (average latency, stride, skipped frames) are logged once a minute; look at them afterwards and adjust `slow_ms` and `fast_ms` if stride 2 engages too often or not at all on the laptop.

### 13.3 G1 checklist

- [ ] Every fault in step 12 ends in `IDLE` with a working next turn; the automated ones are in `make test`, the manual ones recorded in `docs/fault-injection.md`.
- [ ] All agent and human-in-the-loop eval cases that belong to Phase 1 pass through the real backend (`make eval-agent`), including timeout, repeated pause and resume, restart while waiting, and `multi-01` with the date in the message (`agent-multi-01`, already passing).
- [ ] The agent asks through `ask_user`, not in plain text: `probes/ask_consistency.py` shows `ask_user` on the should-ask prompts and on none of the should-not-ask prompts. (Open as of Nov 28; step 7.3.)
- [ ] The wake sequence works end to end: cue, drain, Sarvam only after the drain, and a drain again before `IDLE`; false wake times out at 8 s.
- [ ] Load handling verified: dedicated executor, skip-to-newest, automatic stride; a positive fixture played during llama generation still wakes.
- [ ] Wake logging writes a line and a clip per wake, plus rate-limited near-miss clips.
- [ ] The daemon starts at login, `jarvisctl status` works, and `jarvisctl tail`, the TUI and the tray all show state changes.
- [ ] Latency baseline and idle CPU recorded in `docs/`, with the machine named.
- [ ] D6 recorded in `docs/adr/0002-popup.md`.
- [ ] Protocol schema exported to `docs/protocol.schema.json` and committed; `v` is 1.
- [ ] A short `docs/phase1-report.md` records surprises, changed values (`SLOW_MS`, `FAST_MS`, timeouts) and what Phase 2 takes from here.

**What Phase 2 takes from here.** The protocol and bus (the router and handlers emit the same events), the supervisor (the router calls it with a different backend for the exact and semantic routes), the agent's tool registry (handlers register once and both the router and the agent use them), the entity-index hooks in argument validation, the eval harness with its working backend, and the latency baseline to judge the "fast path" claim against.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Tool call comes back as plain text | No `--jinja`, or the model template has no tool support | Add `--jinja`; check the model card; look at the raw response from `/v1/chat/completions` |
| `KeyError: 'action_requests'` or similar on resume | Interrupt payload shape differs from the code | Print the real payload; fix `parse_interrupt` and `ACTION_REQUESTS` in one place; add the test |
| The model writes its question as a normal answer; no `ask_user` event | The prompt and tool wording let it ask in prose (Qwen3.5 does this by default) | Step 7.3 and section 7 of the Step 7 document: measure the `ask_rule` conditions, then change the prompt and the `ask_user` docstring |
| `answer` event with empty text | Cause unknown (seen once, after a resume) | Section 7.4 of the Step 7 document: diagnose before changing code |
| A run stays "parked" after a timeout | Timeout path abandons the run instead of resuming | Always call `resume(thread_id, None)`; check `thread_parked` in the eval case |
| Async errors from the checkpointer | Sync saver used with async calls | Use `AsyncSqliteSaver` and `await checkpointer.setup()` |
| Wake fires on the chime or on the assistant's own voice | Drain missing after the cue or after output | Drain after the cue, after the agent returns, and before `IDLE` |
| Wake queue grows and the daemon stalls while llama runs | `predict` on the event loop or a shared pool, no skip-to-newest | Dedicated one-thread executor; fold waiting frames into the window |
| Sarvam closes after about a minute | No pings | Pinger task, 5 s; check it is cancelled with the others on exit |
| Sarvam never answers for short words | VAD does not trigger | Expected for some clips; the 8 s no-speech timeout ends the turn; Phase 2's grammar handles short commands |
| Sockets or tasks leak after many turns | Sender, pinger and receiver not cancelled together | Cancel all three in `finally`; check `asyncio.all_tasks()` in a test |
| Client sees duplicate or missing events after reconnect | `since` not used or history too short | Reconnect with the last `seq`; raise the bus history if needed |
| Popup steals focus | Window flags not honoured by KWin | `WA_ShowWithoutActivating`, `WindowDoesNotAcceptFocus`, and a KWin window rule |
| Keyring fails under systemd | Secret Service not reachable from the service | Unlock KWallet at login; confirm `DBUS_SESSION_BUS_ADDRESS` is set in the service |
| `jarvisd` starts before llama-server is ready | Slow model load | Health check with background retry; `After=` only orders start, it does not wait for readiness |

## Things to verify

Everything below came from notes or memory and may be wrong for the versions you install. Check each against the installed package and write the answer in `docs/phase1-report.md`.

- Python 3.13 support for every new dependency, and the pinned versions in `uv.lock`.
- LangChain (all checked in step 7, with versions in the Step 7 document): `create_agent`, the `HumanInTheLoopMiddleware` decisions (use `respond`, not `reject`), the interrupt payload, the middleware hook names and `stream_mode` chunk shapes. Still to check: the middleware hook for Stage E argument validation, and whether thinking text ever arrives in `content`.
- `AsyncSqliteSaver` import path and `setup()` (checked); listing threads with a pending interrupt (checked: `alist(None)` plus `aget_state`).
- `livekit.wakeword` import path (copy from `probes/wake_probe.py`).
- `sarvamai` calls and event names (copy from `probes/sarvam_probe.py`).
- `PvRecorder` behaviour when the device disappears (does `read()` raise or block?).
- `QWebSocket` and layer-shell availability in the installed PySide6 on Plasma 6 and Wayland.
- `pw-play`, `paplay` or `aplay` is present on the laptop.
