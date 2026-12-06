# Vesper

A voice-first executive assistant daemon (`vesperd`) that runs in the background on Linux/KDE. Say `"hey vesper"` (or use push-to-talk / typed input) to talk to a local LLM agent over a versioned event stream, with deterministic computer control, reminders, and Google Workspace coming in Phases 2–3.

> **Status: Phase 1 complete (Gate G1 passed); entering Phase 2.** v2 (`2.0` branch) is a ground-up rebuild—no v1 code is carried over, only its lessons. The core daemon, wake word, Sarvam realtime STT, local `llama-server` LangChain agent with HITL `ask_user`, systemd units, `vesperctl`, `vesper-tui`, and PySide6 tray/popup spike are implemented and tested. See [docs/phase1-report.md](docs/phase1-report.md) and the [roadmap](#roadmap).

## What it does (and will do)

- **Listen on demand (Phase 1 — live).** A custom `"hey vesper"` wake word (`livekit-wakeword` ONNX, threshold `0.5`, debounce `2.0 s`) or push-to-talk triggers a turn. Wake detection runs locally on a 1-thread ONNX executor; audio is sent to Sarvam only after a trigger, one utterance at a time, with wake-cue chime and queue draining.
- **Understand mixed Telugu-English (Phase 1 — live; Phase 2 hybrid).** Open-ended speech streams to Sarvam realtime (`saaras:v4`, `mode="translate"`). Phase 2 adds a local recognizer + VAD for fast offline commands.
- **Skip the LLM when it can (Phase 2).** A deterministic router matches commands by grammar, then by meaning, falling through to the local LLM only for open-ended requests.
- **Control your computer (Phase 2).** Open apps and sites, play media, manage windows, search and copy files by voice, with numbered choices on screen and an undo log for file operations.
- **Schedule and remind (Phase 2–3).** Reminders, preference-backed time words, scheduled messages, and recurring briefings. Unattended jobs run only content approved at scheduling time.
- **Work with Google Workspace & MCP tools (Phase 3).** Calendar, Gmail drafts, Drive, and custom MCP servers through a single daemon MCP host (`mcp.toml`) and tool dispatcher, with read-back and confirmation for writes.
- **Thin clients on one event stream (Phase 1 — live; Web/Android later).** `vesperctl`, Textual TUI (`vesper-tui`), PySide6 tray + frameless KWin popup (`spikes/popup.py`), plus planned web UI and Android client.

## How it works

```text
MicThread (PvRecorder, 80 ms frames) -> FrameHub
    -> wake_consumer ("hey vesper") / push-to-talk -> Cue + drain -> SarvamStt (5 s ping + breaker)
    -> [Phase 2: Router: exact -> semantic] -> Supervisor -> LangChainBackend (create_agent + SQLite checkpointer)
    -> StateMachine + EventBus (seq) -> FastAPI /ws & /health (127.0.0.1, token + Origin)
    -> vesperctl | vesper-tui | PySide6 tray/popup
```

- One **daemon** (`vesperd`) owns all state. Every interface is a thin client that renders events and sends commands.
- **No turn can kill the daemon.** `Supervisor` wraps every turn with timeouts and catch-all handling, always draining audio and returning to `IDLE`.
- The agent sits behind an `AgentBackend` Protocol, so the framework or model can change without touching audio, clients, or capabilities.

Details are in the [Design Document](docs/Jarvis_Voice_Assistant___Design_v2_0_6.md) and [Implementation Plan](docs/Jarvis_Voice_Assistant___Implementation_Plan_v2_0_6.md).

## Tech stack

| Part | Choice | Status |
| --- | --- | --- |
| Language and tooling | Python 3.13, `uv` (`uv.lock` committed), `ruff`, `pytest` | Implemented |
| Local model | `unsloth/Qwen3.5-9B-GGUF:Q4_K_M` via `llama-server` (ADR 0001) | Provisional |
| Agent | LangChain `create_agent` + `ToolErrorMiddleware`, `HumanInTheLoopMiddleware`, `ModelCallLimitMiddleware`, `AsyncSqliteSaver` | Implemented; ADK spike in Phase 3 |
| Speech to text | Sarvam realtime (`saaras:v4`, translate mode, `CircuitBreaker`) + local recognizer (Phase 2) | Sarvam implemented; local STT in Phase 2 |
| Wake word | `livekit-wakeword` ONNX model (`hey_vesper.onnx`), 25-frame window, 1-thread ONNX executor, off-thread `WakeLogger` | Implemented |
| Audio capture | PvRecorder, 16 kHz mono int16 (1280 samples / 80 ms), `FrameHub` | Implemented |
| Local API | FastAPI WebSocket (`/ws`) + `/health` on `127.0.0.1` with session token (`0600`) & Origin check | Implemented |
| Clients | `vesperctl`, `vesper-tui` (Textual), PySide6 tray + KWin popup (ADR 0002), web UI (Phase 3) | CLI, TUI & popup spike implemented |
| Storage | SQLite (`~/.local/state/vesper/checkpoints.sqlite`, plus Phase 2 undo/jobs/preferences) | Checkpointer implemented |
| Secrets | System keyring (service `"vesper"`, fallback `<NAME>_API_KEY` env var) | Implemented |

## Requirements

- Linux with KDE Plasma on Wayland (`echo $XDG_SESSION_TYPE` → `wayland`). Developed on Garuda (Arch-based) and targeted at Kubuntu 26.04.
- Python 3.13+, [`uv`](https://docs.astral.sh/uv/), `git`, PipeWire/PulseAudio (`pw-play`/`paplay`/`aplay`), a microphone.
- `llama-server` (installed automatically via `vesperctl setup --backend vulkan|cpu` or symlinked via `--from-local`).
- A Sarvam API subscription key stored in the system keyring.
- Your trained `hey_vesper.onnx` wake-word model (optional: without it, the daemon runs with wake-word disabled).

See [docs/setup.md](docs/setup.md) for distro package lists (Garuda/Arch and Kubuntu/Ubuntu), `vesperctl setup`, keyring setup, and the KDE KWin Window Rule for the popup.

## Quick start

```bash
git clone <your-repo-url> vesper-voice-agent
cd vesper-voice-agent
uv sync

# Run unit tests + deterministic HITL mechanics evals, and lint
make test
make lint
```

Bootstrap `llama-server`, wake assets, and systemd user units:

```bash
# Option A: download pinned llama.cpp release (vulkan or cpu)
uv run vesperctl setup --backend vulkan

# Option B: symlink an existing local llama-server build
uv run vesperctl setup --from-local /path/to/llama-server

# Store your Sarvam key in the system keyring once (hidden prompt)
uv run vesperctl secret set sarvam
uv run vesperctl secret check sarvam

# Start services and connect a client
uv run vesperctl start
uv run vesperctl status
uv run vesper-tui
# or: uv run vesperctl tail
# or: uv run python spikes/popup.py
```

Optional: copy [config.toml.example](config.toml.example) to `~/.config/vesper/config.toml` to override defaults.

## Repository layout

```text
vesper-voice-agent/
  pyproject.toml, uv.lock, makefile
  config.toml.example               # annotated defaults for ~/.config/vesper/config.toml
  deploy/systemd/                   # systemd user unit templates (vesperd, llama-server)
  docs/                             # design, implementation plans, setup.md, adr/, phase reports, protocol.schema.json
  fixtures/                         # command phrase lists & manifest (WAV audio is gitignored)
  models/                           # local ONNX/GGUF assets (gitignored)
  probes/                           # Phase 0 & Step 7 standalone probes and saved JSON results
  scripts/                          # latency_baseline, wake_review, export_schema, stride_check, etc.
  spikes/                           # PySide6 tray + frameless popup spike (ADR 0002)
  src/vesper/
    protocol.py, state.py, bus.py, api.py, supervisor.py, session.py
    config.py, secrets.py, setup.py, trace.py, logging.py
    daemon/                         # vesperd main loop, MicSupervisor, health loops, recovery
    audio/                          # MicThread, FrameHub, wake_consumer, Cue, WakeLogger
    stt/                            # SarvamStt, CircuitBreaker, SttResult
    agent/                          # AgentBackend Protocol, LangChainBackend, HITL, middleware
    clients/                        # vesperctl, vesper-tui
    eval/                           # YAML eval runner, ScriptedModel, AgentEvalBackend, cases/
    router/, handlers/, scheduler/  # Phase 2/3 packages (stubs)
  tests/                            # unit, integration, and 13 automated fault-injection tests
```

## Documentation

| Document | What it covers |
| --- | --- |
| [Setup Guide](docs/setup.md) | System packages (Arch/Garuda & Kubuntu), `vesperctl setup`, keyring, KWin rule, laptop verification |
| [Design v2.0.6](docs/Jarvis_Voice_Assistant___Design_v2_0_6.md) | Target architecture, event protocol, safety model, MCP/tools, and lessons from v1 |
| [Implementation Plan v2.0.6](docs/Jarvis_Voice_Assistant___Implementation_Plan_v2_0_6.md) | Six phases with tasks, how-tos, Phase 1 close-out, Track W, and gates |
| [Phase 1 Report](docs/phase1-report.md) | Gate G1 sign-off, root causes/fixes, and items carried into Phase 2 |
| [Phase 0 Report](docs/phase0-report.md) | Phase 0 probe results (recorder, model, Sarvam, wake word) |
| [Fault-Injection Checklist](docs/fault-injection.md) | 13 automated fault tests + live systemd `SIGKILL` verification |
| [Latency Baseline](docs/latency-baseline.md) | Stage-duration p50/p95 baseline and idle CPU measurements |
| [ADRs](docs/adr/) | Decision records ([0001 Local Model](docs/adr/0001-local-model.md), [0002 Popup](docs/adr/0002-popup.md)) |
| [Protocol Schema](docs/protocol.schema.json) | Exported JSON schema for `/ws` events and commands (`PROTOCOL_VERSION = 1`) |

## Roadmap

| Phase | Goal | Status | Gate |
| --- | --- | --- | --- |
| **0. Foundations and probes** | Repo skeleton, probes (model, Sarvam, wake), fixtures, eval harness | **Done** | G0 passed (D5 provisional) |
| **1. Platform** | Daemon, wake/STT pipeline, WS API, supervisor, `LangChainBackend` + HITL, systemd, CLI/TUI/popup | **Done** (laptop verification pending) | G1 passed |
| **2. Local assistant, no LLM** | Handler registry + dispatcher, router tiers 1–2, local STT/VAD, KDE adapters, files + undo, scheduler + preferences | **Next** | G2: offline demo, ≥90% audio fixtures, 0 wrong actions, <500 ms Tier-1 median |
| **3. Smart assistant** | MCP host (`mcp.toml`), Google Workspace, frozen scheduled sends, web UI, browser extension, ADK spike | Planned | G3: injection & MCP safety criteria, exact-once send, ADK ADR |
| **4. Everywhere** | Cloud scheduler & ADK service, device registry, FCM/SSE push, Android thin client | Planned | G4: cross-device reminder & kill switch |
| **5. Stretch** | On-device Android tier, TTS + barge-in, AT-SPI clicking, Windows backend, routines | Planned | Per item |

Track W (wake-word tuning from real-use `WakeLogger` clips) runs in parallel.

## Safety & Privacy

- **Local wake detection.** The mic stays open locally (`PvRecorder`); audio leaves the machine only after wake/PTT to Sarvam, one utterance at a time.
- **Local wake clips.** Wake and near-miss clips stay in `~/.local/state/vesper/wake/` with rolling retention (`max_clips = 300`, toggleable via `wakeword.save_clips`).
- **Loopback-only API & keyring secrets.** `/ws` binds only to `127.0.0.1` with a `0600` session token and Origin check; secrets live in the system keyring (`gitleaks` pre-commit hook enabled).
- **Phase 2–3 safety invariants.** Approval at scheduling time against frozen content; separate read/write tools; untrusted output blocks unconfirmed writes; file deletes go to trash with undo; no raw shell tool.

## Development

```bash
make test            # pytest + deterministic HITL mechanics evals (no llama-server required)
make lint            # ruff check + ruff format --check
make fmt             # ruff format
make eval-mechanics  # scripted HITL mechanics evals only
make eval-agent      # live repeated behaviour evals (requires running llama-server)
```

- Keep all `src/vesper/agent/` calls async-only (`.astream()` / `.ainvoke()` / `.aget_state()`).
- Do not commit audio fixtures, model files, or secrets; run `pre-commit install` so `gitleaks` checks every commit.

## License

Licensed under the [Apache License 2.0](LICENSE). Note that the wake-word training negative features (ACAV100M) carry a non-commercial restriction, so a wake model trained on them inherits that restriction.

## Acknowledgements

[llama.cpp](https://github.com/ggml-org/llama.cpp), [Qwen](https://github.com/QwenLM), [Sarvam AI](https://www.sarvam.ai/), [LangChain](https://www.langchain.com/), [livekit-wakeword](https://github.com/livekit), and [PvRecorder](https://github.com/Picovoice/pvrecorder).
