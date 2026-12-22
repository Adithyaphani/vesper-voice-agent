# Jarvis Voice Assistant — Design v2.0.7

Dec 18, 2026 · @Thomas

v2.0 is a ground-up rebuild of the assistant as an always-on daemon with a deterministic router, computer control, a scheduler and Workspace, on laptop and Android. No v1 code or files carry over; the lessons do, recorded in "Lessons from v1". The original v1 Architecture Plan stays unchanged for reference, and the wake-word and capture decisions finalized after v1 (the trained wake model, detection window, wake cue, drain rule, timeouts, logging) are folded in below. v2.0.7 describes what Phase 2 built and measured (Gate G2 passed on the dev PC), and sets the decisions Phase 3 starts from: MCP defaults and typed arguments, a tool budget, the cloud model provider and escalation, and the current model setup.

**Naming.** Jarvis is the project codename and stays in document titles. The code, services and paths use **vesper**: package `vesper`, daemon `vesperd` (`python -m vesper.daemon`), CLI `vesperctl`, `~/.config/vesper/`, `~/.local/share/vesper/`, `~/.local/state/vesper/`, keyring service `vesper`.

## Version history

| Version | Date | Area | Change |
| --- | --- | --- | --- |
| 2.0 | Nov 1, 2026 | All | Initial design: daemon, router, computer control, scheduler, Workspace, Android. |
| 2.0.1 | Nov 7, 2026 | Wake word | livekit-wakeword model for "hey vesper" replaces the openWakeWord route (D3 decided). New "Wake-word model and detection" section with the training summary, results and acceptance approach. |
| 2.0.1 | Nov 7, 2026 | Detection | 25-frame (2.0 s) window scored on every frame, threshold 0.6, debounce 2.0 s; `predict` runs off the event loop. |
| 2.0.1 | Nov 7, 2026 | Capture flow | Recorder starts once and never stops. Wake cue (chime and popup), and a drain before every resumption of consuming (after the cue, the graph and TTS). Pre-roll limited to push-to-talk and hotkey. |
| 2.0.1 | Nov 7, 2026 | Timeouts | 8 s no speech after a wake, 15 s for a follow-up reply, 30 s hard cap per utterance. |
| 2.0.1 | Nov 7, 2026 | Logging and privacy | Wake log, saved clips and near-miss clips, local, flag-controlled, rolling retention. Exception added to "audio is not stored by default". |
| 2.0.1 | Nov 7, 2026 | Performance | Idle CPU target replaced by a measured baseline (about 40 ms of `predict` per 80 ms frame on a quiet machine). |
| 2.0.1 | Nov 7, 2026 | Reference tables | New `wake_detected` event and settings entries; "locked in" wake and capture settings table; D3, risks, known gaps and sources updated. |
| 2.0.2 | Nov 7, 2026 | Wake word | Threshold lowered from 0.6 to 0.5 (the pipeline default). Missed wakes cost more than false wakes, which the 8 s no-speech timeout already bounds, so a higher false-wake rate is accepted. The false-accept budget is relaxed to match; the recall target stands. |
| 2.0.2 | Nov 7, 2026 | Detection | Wake consumer hardened for CPU load: `predict` runs on its own one-thread executor, the consumer skips to the newest window when it falls behind, and it switches between scoring every frame and every second frame from measured `predict` latency. |
| 2.0.2 | Nov 7, 2026 | Reference tables | "Locked in" settings, the idle CPU row and the known gaps updated to match. |
| 2.0.3 | Nov 7, 2026 | Scope | v2 is a ground-up rebuild: new repository, no v1 code or files copied, v1 archived as a reference. New "Lessons from v1" section records what carries over instead. |
| 2.0.3 | Nov 7, 2026 | Agent layer | `LangChainBackend` built fresh on `create_agent` with a middleware stack (human-in-the-loop for `ask_user`, argument validation, a model-call limit) replaces "the v1 graph kept as is". Concept table and adoption gate updated. |
| 2.0.3 | Nov 7, 2026 | Reference tables | v1 comparison table, risks, known gaps (LangChain API questions left open in v1) and sources updated. |
| 2.0.4 | Nov 28, 2026 | Agent layer | Resuming a paused `ask_user` uses the human-in-the-loop middleware's `respond` decision (the user's text becomes the tool's normal result), not `reject`, which marks the result as an error. A timeout resumes with `respond` carrying the instruction. Lessons table and concept table updated. Verified against langchain 1.5.2 and langgraph 1.2.24. |
| 2.0.4 | Nov 28, 2026 | Agent layer | The current date and time go at the start of every user message, not in a second system message (llama-server rejects a second system message). Verified: `multi-01` passes through the agent loop. A tool-error middleware is added to the stack, because a tool that raises otherwise ends the whole run. |
| 2.0.4 | Nov 28, 2026 | Agent layer | New measured lesson: Qwen3.5-9B writes its clarifying question as a plain answer instead of calling `ask_user` (2 of 360 responses used the tool), regardless of temperature, clock or prompt cache. The design rule stands; the prompt and tool wording are being fixed and measured. New risk, known gaps and eval-row wording. |
| 2.0.4 | Nov 28, 2026 | Model | D5 updated from Qwen2.5 14B to Qwen3.5-9B Q4_K_M, provisional (ADR 0001, Phase 0 results). Qwen2.5 14B stays the comparison baseline. |
| 2.0.4 | Nov 28, 2026 | Reference tables | `trace` event added to the protocol table (stage timestamps for the latency baseline); it was introduced in Phase 1. |
| 2.0.5 | Dec 3, 2026 | Naming | Code, service and path names changed from jarvis to vesper to match the build (`vesperd`, `vesperctl`, `~/.config/vesper/` and so on). Jarvis stays as the project codename. |
| 2.0.5 | Dec 3, 2026 | Agent layer | Phase 1 results: with the ask rule as the last system-prompt bullet, Qwen3.5-9B calls `ask_user` in 95% (76/80) of probe runs with no over-asks, and 10/10 in the live eval. An empty answer after a resumed write is handled by falling back to the last tool result. The backend guard is not needed; the Phase 2 router removes the risk for common intents. Lessons table, risks and known gaps updated. |
| 2.0.5 | Dec 3, 2026 | Wake word | ONNX Runtime pinned to one intra-op and one inter-op thread with spinning off: idle CPU fell from about 14 cores to 0.21 cores, and `predict` p50 from about 52 ms to about 23 ms. Stride marks still need recalibrating on the laptop. "Hey Jasper" is in the training negatives but still scores 0.71 to 0.87, recorded as a model gap. |
| 2.0.5 | Dec 3, 2026 | Performance | Latency baseline recorded on the dev PC (Phase 1) and LLM-turn targets set from it. |
| 2.0.5 | Dec 3, 2026 | Model | llama-server runs with a 131,072-token context and q8_0 KV cache (decided; laptop fit to be checked). |
| 2.0.5 | Dec 3, 2026 | Decisions | D6 decided: frameless PySide6 window plus a KWin window rule (ADR 0002). |
| 2.0.5 | Dec 3, 2026 | Evaluation | Human-in-the-loop cases split into mechanics cases (scripted model, must pass every run) and behaviour cases (real model, repeated, pass threshold). The eval set grows with each phase instead of starting at a fixed 50 cases. |
| 2.0.6 | Dec 5, 2026 | Tools | New section "MCP and custom tools": every tool (Python handler, MCP server, own script) is a registry entry and runs through one tool dispatcher; the daemon's MCP host owns all MCP connections; `mcp.toml` is the single source of truth, with transport and launch kept separate. |
| 2.0.6 | Dec 5, 2026 | Tools | Safety rules: risk, visibility and profiles come from your config, never from the server. Unlisted tools are discovered automatically but start unreviewed (hidden, untrusted output, never in `background` or the router). Adding or editing servers is never available by voice or the agent. |
| 2.0.6 | Dec 5, 2026 | Router and handlers | Handler fields added (`description`, `args_model`, `source`, `profiles`, `read_only`, `untrusted_output`) and the dispatcher steps defined, including spoken summaries. `read_only` is separate from `safe`, because opening an app is safe but not read-only. |
| 2.0.6 | Dec 5, 2026 | Agent layer | Backends get tools through thin adapters (`to_langchain`, later `to_adk`) that call the dispatcher. A `background` run executes only handlers that are both `read_only` and `safe`. New `browser` profile. |
| 2.0.6 | Dec 5, 2026 | Workspace | Workspace servers are entries in `mcp.toml` behind the MCP host with `google_oauth` auth, replacing the direct adapter route. |
| 2.0.6 | Dec 5, 2026 | Computer control | Adapters are chosen by desktop (`XDG_CURRENT_DESKTOP`, config override); KDE is the only backend built, and a missing backend turns its intents off instead of guessing. |
| 2.0.6 | Dec 5, 2026 | Sessions | Memory follows a session id (one session until about 10 minutes idle or "new conversation"), which becomes the LangGraph `thread_id`; Phase 1 used the turn id. Conversation mode (follow-ups without the wake word) is designed, built later. |
| 2.0.6 | Dec 5, 2026 | Scheduler | Time words come from a preference store: a stored answer is used, otherwise the user is asked once and the confirmed answer is remembered. The model never supplies the hour. |
| 2.0.6 | Dec 5, 2026 | Scope | New "v1 features not yet in v2" table; skills designed and planned after G3. |
| 2.0.6 | Dec 5, 2026 | Reference tables | New `mcp_*` commands and `mcp_tools_changed` event; settings, files, exception policy, security, evaluation and known gaps updated. |
| 2.0.7 | Dec 18, 2026 | Phase 2 | Phase 2 built; Gate G2 passed on the dev PC (laptop checks still open): registry and tool dispatcher with 67 handlers, Tier-1 and Tier-2 routers, entity indexes, windows, files with undo, scheduler core, hybrid STT with offline fallback, command session, and the input-injection and speaker-verification spikes (ADRs 0003 to 0006). Sections now describe what was built. |
| 2.0.7 | Dec 18, 2026 | Tools | The name the model sees is `model_name`: the handler id with dots replaced by underscores, validated as `[a-zA-Z0-9_-]{1,64}`. Handler fields `model_name`, `describe`, `needs` and `local_only` added; `run(ctx, **args)`. |
| 2.0.7 | Dec 18, 2026 | Tools | Unreviewed MCP tools are now visible but treated as destructive by default (`tools_default = "confirm"`). Provisional (D9): go back to hidden if the ask eval fails at the real tool count or confirmations become a burden. New rule M11: `url` and `path` arguments are declared in config and validated by the dispatcher. Principle 5 now says "unvalidated addresses". |
| 2.0.7 | Dec 18, 2026 | Agent layer | New tool budget: the largest visible-tool count at which the ask eval still passes, recorded per model. 13 tools broke the 9B (0/10 until `ask_user` moved to the front of the list); 55 tools pass 10/10 on the current model. |
| 2.0.7 | Dec 18, 2026 | Models | New section "Models and escalation": a model table, per-profile model choice with local as default, Gemini through ADK for cloud runs (D8, provisional), a cloud circuit breaker, `local_only` tools and `deny_tools`, and escalation, which is designed but built only if a hard-case eval shows a gap. |
| 2.0.7 | Dec 18, 2026 | Model | Current setup recorded: Qwen4-35B-A3B Q4_K_M (UD) with expert layers on the CPU (`--cpu-moe`) at `-c 65536`; the 100K target is not measured. Typed-turn latency is about 3.6 times the 9B's, so LLM-turn targets are provisional. |
| 2.0.7 | Dec 18, 2026 | Router | Tier 2 has a compound-utterance guard (a connector word, a comma between clauses or an over-long utterance falls through to the agent), thresholds `accept 0.89` and `ask 0.81`, and an embedding cache keyed by CPU fingerprint. Exit phrases end a command session. |
| 2.0.7 | Dec 18, 2026 | Voice front-end | As built: soft AGC and Silero VAD, Vosk closed grammar, early Sarvam socket with burst replay and `RealtimeEnd()`, offline faster-whisper. Live use kept 38.5% of commands local, against 28% on the fixtures; fixtures overstate the local recognizer. |
| 2.0.7 | Dec 18, 2026 | Performance | Measured per path. Tier-1 commands: about 30 ms after `speech_end` on a local hit, about 280 to 300 ms through the cloud; add the 300 ms hangover for time from the true end of speech. Voice agent turns are slow (p50 9.5 s) and are being broken down. |
| 2.0.7 | Dec 18, 2026 | Security | Speaker verification (opt-in, off) gates destructive calls only (D10, provisional); a replayed recording of your voice is not stopped. Input injection uses `wdotool` through the RemoteDesktop portal; its saved token is readable by any process you run, so the dispatcher rules are the protection. |
| 2.0.7 | Dec 18, 2026 | Scheduler, protocol | Notify jobs gain `awaiting_ack`. Protocol `v = 2`: `prompt_closed` event; `new_session`, `start_command_session` and `end_command_session` commands; the supervisor returns to a rest state (IDLE or COMMAND_SESSION). |
| 2.0.7 | Dec 18, 2026 | Reference tables | Known gaps, risks, decisions (D5 updated, D8 to D10 added), evaluation counts, security rows and sources updated. |

## At a glance

&#91;embedded content: system overview · daemon, clients, cloud, Android\]

One daemon owns state and runs the voice front-end, router, agent and capabilities. Clients, the cloud agent and the phone all plug into it, and the router with its shared handler registry is the core.

## What changed from v1

v1 was a foreground loop around one agent. v2 is a ground-up rebuild in a new repository: no v1 code or files are copied, but v1's lessons are (next section). It is built as a daemon with three capability layers: computer control, scheduling and Workspace.

**Goals**

- Control the computer by voice for basic, repetitive work (files, media, web, windows) at keyboard-and-mouse ease.
- Schedule reminders and actions, and run them safely when nobody is watching.
- Work with Gmail, Calendar and Drive, drafting by default and confirming every write.
- Run in the background with a visible listening state, like Siri.
- Keep basic commands working offline and fast, without the LLM.
- Reach Android through a shared agent and shared definitions.

**Non-goals for v2.0**

- A vision-based GUI agent, an always-on wake word on Android, a Windows backend, and spoken replies (TTS stays a later add-on).
- Automating WhatsApp or other personal-account messengers.
- Multi-user or commercial use; this changes licensing and OAuth verification and is tracked as an open decision.

| Area | v1 | v2 |
| --- | --- | --- |
| Codebase | One repository grown step by step | New repository built from the ground up; v1 archived read-only; lessons carried over, no code copied |
| Process model | Sync foreground loop; asyncio only per utterance | Long-lived daemon; mic thread feeds a queue; one event loop |
| Interfaces | Text output only | Typed event stream; popup, TUI, web and tray clients; typed input is first-class |
| Triggers | openWakeWord only | Wake word (livekit-wakeword, "hey vesper"), push-to-talk, global hotkey, command session mode |
| Speech to text | Sarvam realtime, one connection per utterance | Sarvam for open speech; local VAD plus local recognizer for commands and offline fallback |
| Routing | Every utterance goes to the LLM graph | Tiered router: exact match, semantic match, then LLM |
| Agent | LangGraph + LangChain, Qwen2.5 14B Q4 | Rebuilt on LangChain `create_agent` with middleware, behind an `AgentBackend` interface; ADK spike; local model re-benchmarked in Phase 0 (Qwen3.5-9B Q4_K_M, provisional) |
| Capabilities | Search tools | Computer control, scheduler, Google Workspace |
| Failure handling | HITL timeout only | Per-layer policy, turn supervisor, circuit breakers, health checks |
| Reach | Laptop | Laptop, cloud agent, Android |
| Quality | Manual testing | Regression eval set and per-stage latency logging |

## Design principles

Every later decision is checked against these. When two conflict, the lower number wins.

1. **Wrong action is worse than no action.** Track wrong-action rate beside success rate; fail loudly and safely.
2. **Cheapest reliable mechanism first.** Router before agent; API or D-Bus before keyboard simulation; simulation before accessibility tree; vision last.
3. **Approval happens at scheduling time against frozen content.** Nothing unattended improvises.
4. **Reads and writes are separate tools.** Writes are always gated; any run that touches untrusted text has no write tools.
5. **The model never writes raw paths, shell commands or unvalidated addresses.** Tools take IDs from search results and typed arguments checked against allowlists. Where a tool must take a URL or a path (a browser or fetch server, say), the argument is declared with that kind in config and validated by the dispatcher before the call.
6. **One implementation per capability.** The router and the agent call the same handler registry; the laptop and phone share intent data, not code.
7. **Every client is a subscriber.** The daemon owns state; UIs only render events and send input.
8. **No turn can kill the daemon.** A supervisor wraps each turn and always returns to its rest state (IDLE, or COMMAND_SESSION during a command session).
9. **Measure before optimizing.** Instrument latency per stage first; the eval set gates every swap (model, framework, router change).
10. **Local by default, cloud by need.** Audio, wake word, device control and basic commands stay on the device; Workspace and shared scheduling use the cloud. A cloud model is opt-in per profile, receives text only, and never sees tools marked `local_only`.

## Lessons from v1

Nothing from v1 is copied into the new repository, but every lesson below is built in from the start. Each one cost real debugging time in v1.

| Lesson | What happened in v1 | How v2 applies it |
| --- | --- | --- |
| Prove the riskiest piece first | Tool-call quality of a Q4 local model was the biggest unknown, so v1 tested llama.cpp directly before building the graph | Phase 0 probes the model, Sarvam and the wake model in isolation before any platform code |
| Do not hand-write graph nodes for one model with many tools | v1 started with a hand-written `StateGraph` and moved to `create_agent` with middleware | The agent is built on `create_agent`; tool-error handling, `ask_user` handling, validation and limits are middleware |
| A clarifying question is a tool call, not a final answer | A question returned as normal text looks the same as a finished answer, so the loop cannot tell "stay engaged" from "go idle" | `ask_user` is a tool whose call pauses the run; clients receive an `ask_user` event, never an `answer`. **Measured in Phase 1:** Qwen3.5-9B asks in plain text unless told otherwise (`ask_user` called 2 of 360 times in the probe, with no effect from temperature, clock or prompt cache), so the system prompt says outright that questions go through `ask_user`. Placement matters: as the last bullet of the system prompt the rule gave 76/80 tool calls, in the middle 42/80. The probe and eval cases check it (10/10 in the live eval) |
| `ask_user`'s body never runs | The middleware intercepts the call and returns the human's reply as the tool result; the docstring does the real work | Stub body that raises if ever executed. Docstring limits it to when a required detail is missing and cannot be inferred or defaulted, as one short, specific question |
| A timed-out question must still resume | Breaking out of a pending interrupt left the run parked on its `thread_id` | A timeout always resumes with a `respond` decision carrying an explicit instruction (a `reject` decision also resumes, but marks the tool result as an error); an eval case covers it |
| A tool that raises ends the whole run | By default the exception propagates out of the agent stream and the turn dies | A tool-error middleware turns the exception into an error tool result the model can read; an eval case uses a tool that raises |
| A relative date needs the current date | `multi-01` ("remind me tomorrow") failed because the model could not resolve "tomorrow" | The date and time are put at the start of every user message, not once at start-up and not in a second system message; `multi-01` is checked through the agent loop |
| A resumed write can end with an empty answer | Measured in Phase 1: after a resumed write tool call the model often returns an empty final message (4 of 5 times) | The backend falls back to the last tool result as the answer; Phase 2 handlers return a short spoken summary for this |
| Interrupt payloads are typed | A singular/plural key typo (`action_request` vs `action_requests`) raised a `KeyError` when an interrupt fired | Payload keys come from one constant and are parsed into a typed model; a unit test fires a real interrupt |
| One async API end to end | Mixing `.ainvoke()` for first calls with sync `.invoke()` for resumes | The daemon and backend use async calls only, for first calls and resumes alike |
| The checkpointer is load-bearing | Multi-turn memory and interrupts both depend on it | An SQLite checkpointer from the first agent commit; a test resumes a run after a daemon restart |
| Validation is reactive and capped | Added because a Q4 model emits malformed calls; uncapped retries could loop | Validation middleware with a retry cap; rules added only for failures actually observed |
| The agent sees text only | Audio, wake word and language handling stayed outside the graph | Same boundary: capture and STT never enter `AgentBackend` |
| Gate cloud audio on the wake word | Sarvam bills per second of audio sent, silence included | Connections open per utterance; local-first commands; an 8 s no-speech timeout bounds a false wake |
| Keep every Sarvam connection alive | An inactivity close (code 1008) was observed after about 60 to 70 s; the ping interval is undocumented | Each connection runs a ping task; sender, pinger and receiver are cancelled together |
| Translation is final-only | Partial transcripts arrive in the source language | Captions show partials as they are; only the final English transcript reaches the router and agent |
| Never stop the recorder; drain before reading again | Stale audio (the chime, the assistant's own voice) piles up whenever reading pauses; a fixed-size drop swallowed the start of commands | Recorder starts once; drain after the cue, the agent turn and TTS |
| Train the wake word with a full pipeline | The openWakeWord notebook model underperformed; livekit-wakeword's default pipeline worked | The "hey vesper" livekit-wakeword model, scored by our own ring buffer calling `predict` (not `WakeWordListener`, which opens its own microphone), with the input length confirmed from the library code |
| Flag unconfirmed APIs instead of asserting them | Interrupt shapes and SDK import paths shifted between versions | Every unverified API is marked "verify" and listed under known gaps |
| The number of visible tools changes model behaviour | Phase 2: with 13 tools the 9B's `ask_user` rate fell from 10/10 to 0/10. Moving `ask_user` to the first position and adding one general example under the ask rule restored 10/10. On the current model the ask eval passes at 55 tools | Each model has a tool budget (the largest tool count at which the ask eval passes); `ask_user` stays first; the ask eval runs at the full tool list on every model or tool-list change |
| A whole-utterance semantic match swallows compound commands | "What is the time and what's today's day" ran only `time.now`; the second request vanished | Tier 2 falls through to the agent on a connector word, a clause comma or an over-long utterance; Tier 1 needs a full-utterance match |
| Quantized ONNX output differs between CPUs | A cache built on the laptop moved a dev-PC utterance across the accept threshold (cosine drift up to 0.012) | Embedding caches are keyed by model, text and CPU fingerprint; thresholds are calibrated on the machine that runs them |
| Fixtures are not live use | The local recognizer scored 100% routed on the 67 fixtures and kept 38.5% of live commands local, with garbled transcripts such as "fifty my me one number to ten quieter" | Calibrate and judge from logged live turns, and keep adding them to the fixtures |
| A launched GUI app dies with its launcher | `systemd-run --user --collect` alone let systemd remove the transient cgroup when `gio launch` exited | `--property=ExitType=cgroup`; verified that apps survive a daemon restart |

## v1 features not yet in v2

Nothing is copied from v1, but v1 users would notice these gaps, so each is assigned or dropped on purpose.

| v1 feature | v2 plan |
| --- | --- |
| MCP servers from `mcp_servers.json` (filesystem, web search, Playwright) | `mcp.toml` with the MCP host (Phase 3); see "MCP and custom tools" |
| Web search | Done in Phase 2: `web.search`, `web.open_site` and `web.open_url` (router only). Phase 3: answers from the web through a pinned fetch or search MCP server, marked `untrusted_output` |
| Browser control (Playwright MCP) | The tier-2 browser extension first (Phase 3); a Playwright server on the `browser` profile is optional |
| Filesystem tools (MCP filesystem server) | Vesper's own file handlers (done in Phase 2): allowed roots, deny list, trash, undo. A filesystem MCP server is discouraged |
| `execute_shell_command` | Dropped: principle 5 (no raw commands from the model) |
| Barge-in with a cancel intent | `cancel_turn` command now; spoken "stop" phrase with TTS in Phase 5 |
| Conversation summarization | A rollover guard at `session.max_session_tokens` (about 70% of the context); summarization only if overflow is seen |
| z.ai GLM cloud model | Replaced by the model table and Gemini through ADK (see "Models and escalation") |
| Skills | v1 had none; planned after G3 |

## Process model and event protocol

The daemon (`vesperd`) owns all state and runs one asyncio event loop. Everything else is a client or a supervised sidecar.

**Processes**

- `vesperd`: capture, wake word, STT sessions, router, agent backend, scheduler, dispatcher, event bus, local API.
- `llama-server`: a separate systemd user unit, so the model can restart without taking the daemon down.
- Clients: popup overlay, TUI, web UI (served by the daemon), tray icon. Each connects to the daemon's WebSocket.

**Inside the daemon**

- A dedicated **mic thread** does the blocking `PvRecorder.read()` and writes frames to a ring buffer and an asyncio queue. This replaces v1's per-utterance capture: the wake word, a \~1 second pre-roll, STT sessions and barge-in detection all need the same audio. The recorder is started once and never stopped; because the mic thread reads continuously, PvRecorder's own buffer never backs up with stale audio.
- Consumers on the queue: wake-word detector, local VAD, active STT session.
- The **wake-word consumer** keeps its own 25-frame window (2.0 s) and scores it on every frame while it keeps up (load rules in the detection contract). `predict` takes about 40 ms (60 ms worst case on a quiet machine), so it runs on a dedicated one-thread executor, not on the event loop.
- Stale audio can only sit in the bounded asyncio queue. The daemon therefore **flushes the queue and clears the wake window** before consuming again after any step during which nobody was consuming (see the drain rule in the wake-word section).
- A **turn supervisor** wraps each turn: it assigns a `turn_id`, applies timeouts, catches everything, and always returns to the rest state (IDLE, or COMMAND_SESSION while a command session is active; ending the session returns to IDLE).

**States:** `IDLE` → `LISTENING` → `THINKING` → rest state, plus `AWAITING_REPLY` (a prompt or an agent question is waiting; 15 s no-speech timeout), `SPEAKING` (reserved for TTS), `COMMAND_SESSION` (follow-up commands without the wake word until an idle timeout of 20 s, "that's all", "exit", "quit", "done", "finish", "I'm done" or "that's it", or a ten-minute cap), `CONVERSATION` (built behind a flag, off: follow-ups without the wake word for a short window after an answer), `MUTED`, and a `DEGRADED` flag (cloud STT or model unavailable).

**Protocol.** JSON over a WebSocket on `127.0.0.1`. Every message carries `v` (protocol version), `seq` (monotonic, so a reconnecting client can resync) and `turn_id` where relevant. Non-loopback access requires a token. As built the protocol is at `v = 2` and its JSON schema is committed as `docs/protocol.schema.json`; a test locks the schema and every tool description.

| Event (daemon to client) | Payload | Used for |
| --- | --- | --- |
| `state_changed` | state, reason | Popup, tray, privacy indicator |
| `wake_detected` | score, threshold | Wake cue, wake log |
| `transcript_partial` / `transcript_final` | text, source (cloud or local) | Live captions |
| `route_decision` | tier, intent, confidence, guard (when Tier 2 fell through on the compound guard) | Debugging, eval logs |
| `token` | text | Streaming answers |
| `tool_started` / `tool_finished` | tool, arguments summary, result summary, risk class | Tool log |
| `candidates` | numbered items | Numbered file or app choices on screen |
| `ask_user` | question, timeout | Agent clarification |
| `confirm_request` | action summary, risk class, timeout | Read-back before writes |
| `prompt_closed` | prompt id, outcome (answered, denied, timed out, cancelled) | Clients remove a stale prompt; a late reply to a closed prompt is ignored |
| `answer` | text | Final reply |
| `action_done` | summary, undo id | Undo support |
| `reminder_fired` | job id, text | Reminder popup and acknowledgement |
| `job_pending_approval` | job id, summary | Approval inbox |
| `error` | code, user message, recoverable | Friendly errors; details go to logs |
| `health` | component, status | Tray and TUI status |
| `trace` | marks (stage name to milliseconds) | Latency baseline, one per turn |
| `mcp_tools_changed` | server, added, removed, unreviewed count | Tools page and `health` badge. Server state travels in `health` (`component = "mcp:<name>"`: starting, ready, degraded, failed, disabled) |

| Command (client to daemon) | Meaning |
| --- | --- |
| `submit_text` | Typed input through the same router and agent as speech |
| `push_to_talk` (start, stop) | Manual trigger |
| `confirm` / `deny`, `select_candidate` | Answer a confirmation or pick a numbered item |
| `undo`, `cancel_turn` | Reverse the last action or abort the current turn |
| `ack_reminder`, `snooze` | Reminder handling |
| `new_session`, `start_command_session`, `end_command_session` | Start a fresh conversation; enter or leave a command session |
| `mute`, `unmute`, `kill_switch` | Privacy and emergency stop |
| `mcp_list`, `mcp_test`, `mcp_reload`, `mcp_restart`, `mcp_enable`, `mcp_disable`, `mcp_update` | MCP server management; all need the session token and none is reachable from the agent |

## Voice front-end

Capture settings are the ones v1 validated: PvRecorder at 16 kHz, mono, 16-bit, frame length 1280 (80 ms), which is the hop the wake-word model is scored at (its 2.0 s detection window is 25 of these frames). What changes is who consumes the audio and which recognizer hears it.

**Triggers.** Wake word (a livekit-wakeword model for "hey vesper"), push-to-talk (button or global hotkey), and the tray or UI microphone button. Push-to-talk and the hotkey stay first-class alongside the wake word and are the fallback if the wake word misbehaves in a given room.

**Pre-roll (push-to-talk and hotkey only).** A ring buffer keeps about 1 second of audio before a manual trigger, and it is replayed into whichever recognizer opens next, so the first word spoken as the key is pressed is not clipped. Wake-word triggers do not use pre-roll: the audio just before the trigger is the wake phrase itself. They use the wake cue and drain instead (see the wake-word section), and only audio read after the drain is ever sent to a recognizer.

**Speech-to-text tiers**

| Tier | Engine | Used when | Trade-off |
| --- | --- | --- | --- |
| Cloud open speech | Sarvam realtime, translate mode, one connection per utterance with keepalive pings (the pattern v1 validated) | Agent turns, dictation, mixed Telugu-English | Billed per second of audio sent; needs network |
| Local command recognition | Closed-grammar recognizer with a dynamic phrase list (for example Vosk), or a small Whisper model | Command sessions, offline mode | Fast and cheap; limited to known phrases, so file and app names come from the entity indexes |
| Local open fallback | whisper.cpp or faster-whisper | Circuit breaker on Sarvam is open | Noticeably weaker on mixed Telugu-English; the UI says only basic commands are reliable |

**Local-first, cloud on miss.** After a trigger, the local recognizer tries the command grammar first. A confident match executes immediately. A miss replays the utterance audio buffered since the trigger (never the wake phrase or the cue) into a Sarvam session. This keeps simple commands fast and free, and reserves cloud audio for open requests.

**As built (Phase 2).** Frames pass through a zero-lookahead soft AGC (desk microphones recorded at -30 to -42 dBFS; loud microphones pass through unchanged) and Silero VAD (threshold 0.4, 300 ms hangover, which counts against the 500 ms budget). The local recognizer is Vosk with a closed grammar (`vosk-model-small-en-us-0.15`) built from the intent templates and real names from the indexes, at most 800 phrases. A result is accepted only if it has no `[unk]`, every word has at least 0.7 confidence, and it matches a Tier-1 template with every slot resolved; anything else is a miss, never an error. The Sarvam socket opens when the wake cue starts and carries no audio unless the local recognizer misses. On a miss the buffered utterance is replayed in one burst followed by `RealtimeEnd()` (a flush is ignored on replay), which finalized in 424 ms p50 and 647 ms p95 against 720 ms and 1,237 ms for streaming at real time, with identical transcripts. One reconnect and replay is allowed after a mid-utterance drop. With the breaker open, a local `faster-whisper` base (int8) handles open speech (about 21% word error rate on the English fixtures, unusable on mixed Telugu-English) and the clients show "Offline: basic commands only".

Measured live (52 voice turns, dev PC), 38.5% of commands stayed local: media 80%, reminders 50%, system 47%, files 17%, apps 14%. The rest went to Sarvam, so cloud audio is the common case for app and file names. Local misses were low word confidence (56%), no Tier-1 match (28%), an ambiguous slot (6%), empty (6%) and `[unk]` (3%), and several live transcripts were badly garbled. The fixtures (100% routed, zero wrong actions) therefore overstate the local recognizer; a speech-improvement spike (a larger Vosk model, Whisper small) is planned after the agent-latency work.

**Session modes**

- **Single shot:** trigger, wake cue, one utterance (8 s no-speech timeout, 30 s hard cap), back to IDLE.
- **Awaiting reply:** after `ask_user`, no wake word needed; the question is shown or spoken, the queue is drained, and a 15 s no-speech timeout returns to IDLE.
- **Command session:** trigger once, then follow-up commands on the local recognizer until an idle timeout (configurable; start at 20 seconds).
- **Conversation (planned):** after an answer, a short listening window for a follow-up without the wake word, with VAD-gated Sarvam audio and the same session. It ends on silence or "that's all". It extends the command session and is built behind a flag once that works.

**Sessions.** Memory follows the agent's `thread_id`, so who chooses the session id has to be decided on purpose. One session continues until about 10 minutes of idle time or the command "new conversation"; `turn.session_id` becomes the `thread_id`. Phase 1 used the turn id, so memory did not carry across turns. A paused `ask_user` still resumes on its own session thread. A conversation history page (titles, reopen, delete) in the web UI is planned. A rollover guard (`session.max_session_tokens`, about 70% of the model's context) starts a new session before the context fills; summarizing old turns is added only if overflow is seen.

**Privacy and safety.** The popup is visible whenever audio leaves the device. Audio is not stored by default, with one flagged exception: short wake-word clips kept locally for tuning (see Wake-word logging). An opt-in speaker-verification step (ADR 0005, off by default) gates destructive actions, so a TV or a guest cannot trigger one; it measures voice similarity, not liveness, so a replayed recording of your voice still passes, and destructive confirmation always stays. When TTS arrives, wake detection is suppressed during playback, and the wake window is cleared and the queue drained when playback ends; barge-in uses a dedicated "stop" phrase.

### Wake-word model and detection

**Model.** The wake phrase is "hey vesper" (decision D3). The model was trained with livekit-wakeword's default pipeline, replacing the earlier openWakeWord notebook route, which the project found weaker. Configuration lives in `training/wakeword/prod.yaml`:

- 25,000 samples per class, 2.0 s clips, three augmentation rounds, a conv-attention head (medium), `target_fp_per_hour: 0.1`.
- 45 custom adversarial negatives in four groups: close sound-alikes ("hey whisper", "hey Jasper", "hey Vespa", "hey Hesper"), the "hey" half with other assistants and openers ("hey Siri", "hey there"), the "vesper" half without "hey", and plausible household names. Bare "vesper" negatives are kept on purpose: they force the model to require "hey", at the cost that "vesper" alone never wakes the assistant.
- Positives are synthetic (Piper multi-speaker voices; no accent-specific voices) and no real recordings were made, so real-world recall is unmeasured.

**Results** (the pipeline's own synthetic validation set, 25.88 h, 15,000 positives):

| Threshold | False positives per hour | Recall |
| --- | --- | --- |
| 0.50 (default) | 0.27 | 92.6% |
| 0.84 (pipeline optimum for the 0.1 target) | 0.077 | 84.2% |

The area under the DET curve is 0.0016, which means the model separates wake from non-wake audio very cleanly. These are rough numbers: a handful of false triggers sits behind each rate. The deployed starter threshold is 0.5, the first row above. An informal test with the library's own listener, including noisy conditions, performed well.

**Detection contract.** Copied from the library's listener, which is what was tested. The listener itself is not used, because it opens its own microphone and would compete with PvRecorder.

- Input is int16 at 16 kHz. The window is the last 25 frames of 1,280 samples, which is 32,000 samples or 2.0 s, concatenated in time order with the newest frame last. It is a `deque` with `maxlen=25`, and nothing is scored until it is full.
- Score on every frame while keeping up, so the window slides by 80 ms per call. `predict` is stateless, so the deque is the only state.
- A wake fires when the score is at least 0.5 and at least 2.0 s have passed since the last wake (debounce).
- Cost: about 40 ms typical, at most 60 ms, per call on a quiet machine, against an 80 ms frame period. Not yet measured under CPU or GPU load.
- Under load, three rules keep scoring live. `predict` runs on its own one-thread executor, so it never queues behind other jobs and only one call runs at a time. If frames arrive while a call is running, the consumer folds them all into the window and scores only the newest one; consecutive windows share 24 of 25 frames, so a skipped window loses almost nothing. A rolling average of `predict` latency switches scoring to every second frame above a high mark (starting guess 65 ms) and back to every frame below a low mark (starting guess 50 ms). Both marks need calibrating on the laptop, and stride 2 is relied on only after recorded "hey vesper" fixtures show the score staying above the threshold for at least three consecutive frames.
- After any clear, the window needs 2 s to refill, so the assistant cannot re-wake within about 2 s of returning to IDLE. This is acceptable for the intended flow.

**Wake sequence.**

1. The wake consumer fires. The daemon clears the window and emits `wake_detected`.
2. The wake cue plays: a chime plus the popup. The loop waits for the chime to finish.
3. Drain (see below), so the chime and anything captured during it are discarded.
4. Open the STT session and send only audio read after the drain. The wake phrase is never translated, billed or passed to the model.
5. After the answer (and any TTS), drain again, clear the window, and return to IDLE.

**Drain rule.** Whenever nobody is consuming audio (the cue is playing, the graph is running, TTS is speaking), audio keeps arriving and goes stale: the chime, the assistant's own voice, room conversation. Stale audio must never be scored or sent. The rule is to drain immediately before every resumption of consuming, and to clear the wake window before re-entering IDLE.

- In the daemon the mic thread reads continuously, so PvRecorder's buffer does not back up. The drain is a flush of the bounded asyncio queue plus a window clear.
- In any single-threaded path (spikes, single-threaded tests) PvRecorder's own buffer (`buffered_frames_count`, 50 by default, about 4 s) does back up. There the drain reads and discards frames until a read takes about one frame period, which means the loop has caught up to live audio. It is capped at `buffered_frames_count` reads. The cutoff (starting guess about 40 ms) needs calibrating on the real machine.
- A fixed "drop 50 frames" was rejected for the post-wake drain: after a short chime the backlog is only a few frames, so a fixed drop would block for seconds on live audio and swallow the start of the command.

**Timeouts** (starter values, tune from logs): 8 s with no speech after a wake, then return to IDLE; 15 s for a follow-up reply after `ask_user`; a hard 30 s cap on any single utterance. The 8 s limit bounds the cost of a false wake to roughly 0.07 rupees at Sarvam's per-minute rate.

**Wake-word logging.** Kept off the audio path (writes go to a small worker). Clip saving is controlled by a flag and enabled during the tuning period.

- One JSON line per wake: time, score, threshold, and outcome (transcript, empty transcript, or timeout). An empty transcript or silence after a wake is a free label for "probably a false wake".
- A saved clip per wake: the 2 s detection window plus the speech that followed.
- Near-miss clips: windows whose peak score falls between about 0.3 and the threshold, rate-limited to about one per 10 s. These show what almost fires and approximate missed wakes.
- Local only, rolling retention (about a week or a few hundred clips). The clips contain other people in the household.

**Acceptance and tuning.** Missed wakes cost more than false wakes: a false wake is bounded by the 8 s no-speech timeout, while a missed wake is an annoyance on every use. The threshold is therefore 0.5 and a higher false-wake rate is accepted. The false-accept budget is relaxed accordingly: start from the synthetic estimate at 0.5 (0.27 per hour, about one per 3.7 hours) and set the real budget from the three-day log. The recall target of at least 90 percent at 1 to 3 metres stands. Neither is measured on real audio yet. The check is three consecutive days of real use with the daemon running, counting false wakes from the log and reviewing near-miss clips for missed wakes. Tune the threshold from those logs, not from the synthetic validation set. A retraining round that adds logged false wakes as negatives is deferred until the logs justify it. A speaker verifier remains a second stage if other voices trigger it.

Licensing note: the negative-feature source (ACAV100M) is CC-BY-NC-SA, so the trained model inherits a non-commercial restriction.

## Router and deterministic handlers

The router decides, per utterance, whether the LLM is needed at all. It is the biggest single performance and reliability gain in v2, and it is also the offline mode.

| Tier | Mechanism | Falls through when |
| --- | --- | --- |
| 1. Exact | Grammar or regex built from the intent files; slot values resolved against entity indexes | No pattern matches, or a slot cannot be resolved |
| 2. Semantic | Small embedding model (`bge-small-en-v1.5`, int8 ONNX); nearest neighbour over example utterances per intent; only for eligible intents | Confidence below the accept threshold, an eligibility or compound-guard rule, or a near-tie. A middle band asks a numbered disambiguation instead of guessing |
| 3. Agent | LLM through `AgentBackend` | Never; this is the last tier |

Every decision is logged with tier, intent and confidence, so the eval set can measure routing errors directly.

**Tier 1 as built.** The intent files (14 YAML files) are compiled into a token-based grammar over normalized text (number words become digits, trailing sentence periods are dropped). Templates support `{slot}`, `[optional]` and `(a|b)`; a template must match the whole utterance, and a slot must resolve to exactly one entity or the router asks. Connectors inside a slot ("find salt and pepper") are fine.

**Tier 2 as built.** `bge-small-en-v1.5` (int8 ONNX, CLS pooling, 3.9 ms p50 and 4.6 ms p95 per query on the laptop, one thread, no spinning) scores the whole utterance against the examples of intents marked `semantic: true`. Only safe or reversible intents whose required slots are values the router can extract itself (number, percent, duration, ordinal, enum) are eligible; destructive intents and entity slots (app, file, folder, window, URL) never are.

- **Thresholds:** `accept = 0.89` with a 0.05 margin to the runner-up, `ask = 0.81` for a numbered "did you mean" with the top three intents, and fall-through below that. Calibrated on 259 calibration utterances; checked once on 40 untouched ones: zero wrong actions and zero false asks, and of the 28 positives 32% ran directly, 46% asked with the right option among the choices and the rest fell through. Fixtures hold 91 negatives in all, so the zero is weakly supported, and the live `route_decision` log is the data to recalibrate from. An ask-band margin rule was tried and rejected (it halved useful asks).
- **Compound guard:** a connector (`and`, `then`, `also`, `and then`, `after that`, `afterwards`, `plus`), a comma between two clauses, or an utterance more than 3 tokens longer than the candidate intent's longest example makes Tier 2 fall through to the agent without acting or asking. Before this, "what is the time and what's today's day" ran only `time.now` and the second request vanished. A designed follow-up (a compound splitter) would run each clause locally when every clause is safe and read-only, and send anything that writes or depends on an earlier clause to the agent.
- **Cache:** example embeddings are cached in SQLite keyed by model, text hash and a CPU fingerprint (CPU model, ONNX Runtime version, provider), because int8 results differed by up to 0.012 in cosine between two CPUs and moved a held-out utterance across the accept threshold. A cold rebuild of 209 examples takes about 240 ms.
- A first calibration put one held-out utterance ("stop the audio player entirely") on `volume.mute` above the accept threshold; the cause was a missing `media.stop` example, fixed by adding one example, not by raising the threshold.

**Handler registry.** One registry feeds both the router and the agent, so no capability has two implementations. Each handler declares:

- `id` and a plain-language description (the agent sees this as a tool description)
- example utterances and typed **slots** (app, file, URL, window, time, contact, number)
- `risk_class`: safe, reversible, destructive or privileged (see Computer control)
- `confirm` policy, `timeout`, and an `undo` function where the action is reversible
- per-OS backends, so Linux, Windows and Android can differ underneath one interface
- `agent_visible`: whether the agent may call it
- `description` and `args_model`: the agent's tool description and argument schema (docstring and type hints for Python; copied from the server for MCP)
- `source`: `python` or `mcp`. For MCP, `server` and `tool_name` say where the host sends the call, and the registry id is `mcp.<server>.<tool>`
- `profiles`: which tool profiles may include it
- `read_only`: it changes nothing (a search, a read). This is not the same as `safe`: opening an app is safe but not read-only
- `untrusted_output`: its result is untrusted text (web pages, mail, documents)
- `model_name`: the name the model sees. Default: the id with `.` replaced by `_`; it must match `[a-zA-Z0-9_-]{1,64}` because cloud providers reject anything else, and registration fails on an invalid name or a collision
- `describe`: builds the read-back text for confirmations from the arguments
- `needs`: the desktop adapters it requires; without them the handler becomes a stub that says it is not supported on this desktop
- `local_only`: never offered to a cloud model (for example `clipboard.read`)
- `run(ctx, **args)` takes a handler context whose `ask`, `confirm` and `select` raise prompts; the handler's timeout clock is paused while a prompt waits

**Tool dispatcher.** The only way a tool runs, from the router or the agent. It is separate from the scheduler's job dispatcher.

1. Look up the handler and validate the arguments against `args_model`; arguments declared as `url` or `path` kinds go through the shared validators (see "Typed arguments").
2. Profile check: the run's profile must be in the handler's `profiles`. A `background` run executes only handlers that are both `read_only` and `safe`, whatever the config says.
3. Untrusted-output rule: once any tool with `untrusted_output` has returned in a turn, every later call above `safe` needs confirmation for the rest of the turn.
4. Risk policy: safe runs; reversible runs and logs its inverse; destructive emits `confirm_request` (preceded by speaker verification when `speaker_verify` is on); privileged is refused by voice.
5. Run with the handler's timeout (paused while a prompt waits for you); cancel on `cancel_turn` or turn timeout.
6. Write the audit record (tool, arguments summary, result summary, risk, turn id, utterance).
7. Return a short spoken summary with the raw result. Python handlers supply it; router intents may carry a summary template (how a router-triggered MCP tool gets one without the model); otherwise the first lines of the result text are used. When the agent's final message comes back empty after a resumed write, the backend speaks this summary.

**Shared intent data.** Intents, examples, slot types and risk classes live in YAML files, not Python. The laptop daemon and the Android app load the same files; only the handlers are platform-specific.

**Entity indexes.** Local indexes of installed apps, files, music tags, bookmarks, contacts, open windows and recent items do three jobs: they resolve slots, they bias the local recognizer's phrase list toward real names, and they validate agent tool arguments (a path must exist in an index before a handler touches it).

As built, one SQLite file (`vesper.db`, schema version 5) holds the file index (`files`, with an FTS5 table), recents, preferences, jobs, the audit and undo logs, and the embedding cache; app, music and bookmark indexes are in memory (bookmarks are off by default). Entity ids are stable (a hash of the real path or desktop id) and are re-validated when used. One pick rule ranks names (accept at 90 with a margin of 10, floor 60); writes need an exact unique match or an explicit numbered selection. The file index walks the allowed roots on a low-priority thread and refreshes by directory modification time (an external edit can take up to five minutes to appear); Vesper's own file handlers update it directly. Refresh order is apps, bookmarks, recents, files, music, because scanning files first starved the app index for minutes on a large home directory (ADR 0003: 5,002 files indexed in 2.4 s, search p95 25 ms, wake `predict` p95 25 ms during scans; measured on a synthetic tree).

**Working set.** The daemon remembers the last candidates, the active window and the last file, with a short time-to-live. Follow-ups such as "the second one", "copy it to Documents" or "open that" resolve against it. Ambiguity is always shown as a numbered `candidates` list rather than guessed.

**Initial handler set (v2.0):** time and date, timers, reminders, volume and mute, brightness, media transport (play, pause, next, volume), open app, open URL and web search, window management, screenshot, lock, system stats, calculator and unit conversion, clipboard, Wi-Fi and Bluetooth toggles, and file search, copy, move, rename and trash.

**As built (Phase 2):** 67 handlers across 14 intent files. Time, date, calculator, units and system stats; volume, brightness and media (including `now_playing` and `play_file`); app open and app search; web search, site open and URL open (`web.open_url` is router-only); Wi-Fi and Bluetooth; screenshot with undo; clipboard read (untrusted output) and copy (no undo entry, because clipboard contents can be secrets); lock; windows (list, focus, minimize, maximize, restore, fullscreen, tile, move to desktop, close with confirmation); files (search, open, reveal, copy, move, rename, trash, trash many) with undo; reminders and timers; session control. Missing: `files.list` ("what's in Downloads" currently becomes a filename search).

## Agent layer

The agent stays text-in, events-out, and now sits behind an interface so the framework can change without touching capture, UIs or capabilities.

**`AgentBackend`.** `run(turn)` takes text, a session id, a device context and a tool profile, and yields protocol events (`token`, `tool_started`, `ask_user`, `confirm_request`, `answer`, `error`). `resume(turn_id, reply)` continues a paused turn. The daemon never sees framework types.

**Tool profiles** limit what each run can call, which also keeps prompts short on the local model:

- `core`: general tools and the agent-visible handlers.
- `workspace`: Gmail, Calendar, Drive and People tools, on a separate agent so their schemas do not bloat every prompt.
- `background`: read-only tools only, used by unattended scheduled runs. The tool dispatcher enforces it: a background run executes only handlers that are both `read_only` and `safe`.
- `browser`: browser-automation MCP servers (page reads plus clicks), kept apart from `core` because they read untrusted pages and act on them.

**Tools reach a backend through adapters.** The backend builds its tool list from the registry for the run's profile and wraps each entry in a thin adapter (`to_langchain` now, `to_adk` for the spike). The adapter calls the tool dispatcher, so switching framework changes only the adapter, and the model cannot tell a Python handler from an MCP tool. `ask_user` stays a LangChain `@tool` that the human-in-the-loop middleware intercepts, and it is placed first in the tool list (placement mattered: see the lessons table). The tool name the model sees is the handler's `model_name`.

**Tool budget.** Each model has a tool budget: the largest number of visible tools at which the ask eval (`hitl-ask-when-missing-01`, 10 runs) still passes at its threshold. It is recorded in the model's ADR and in `[models.<name>].tool_budget`. The backend refuses to build a run above the budget, which means unreviewed MCP tools under `tools_default = "confirm"` count against it, and adding tools means re-running the ask eval at the new total. Measured: the 9B failed at 13 tools until the fix above; the current model passes at 55 (`ask_user` 10/10, `agent-multi-01` 9/10 once the eval fixture matched the real file search).

**Backends**

- `LangChainBackend`: built fresh on LangChain's `create_agent` with a middleware stack (tool-error handling, human-in-the-loop for `ask_user`, argument validation with a retry cap, a model-call limit) and an SQLite checkpointer. This is the pattern v1 converged on, rebuilt cleanly with the lessons above. It is the default until the ADK spike passes.
- `AdkBackend` (spike in Phase 3): an ADK `LlmAgent` for Gemini, the cloud model (see "Models and escalation"). The local model stays on `LangChainBackend`; ADK through LiteLLM to llama.cpp is optional and only compared, because of the issues below.

| Concept | LangChain `create_agent` (v2 default) | ADK |
| --- | --- | --- |
| `ask_user` pause and resume | Human-in-the-loop middleware intercepts `ask_user`; the reply becomes the tool result when the run resumes with `Command(resume=...)` on the same `thread_id`; a timeout resumes with a `respond` decision carrying an instruction | Long-running function tool, or a human-input node in a graph workflow |
| Argument validation | Validation middleware with a retry cap | Before-tool callback or plugin |
| Session memory | SQLite checkpointer | ADK session service |
| Step cap | Model-call limit middleware, or the recursion limit | Run-config limit on model calls |
| Write confirmation | Handler layer (backend-independent) | Handler layer (backend-independent) |

**Write confirmation lives in the handler and dispatcher layer, not in the agent framework.** A handler marked destructive or outbound always emits `confirm_request` whatever backend called it, so swapping frameworks cannot weaken the safety model.

**ADK adoption gate.** ADK becomes the backend for cloud-model runs (and a default candidate for local ones) only if it passes the same eval set as `LangChainBackend`, including the HITL timeout path and repeated pause/resume in one session. Known risks to test:

- LiteLLM's path to llama.cpp-family servers has [an open issue](https://github.com/google/adk-python/issues/6482) about a rejected message role.
- A [reported bug](https://github.com/google/adk-python/issues/5349) where a second long-running-tool resume fails.
- LiteLLM had a [supply-chain compromise](https://adk.dev/agents/models/litellm/) in specific PyPI versions; pin exact versions with hashes.

**Model.** Current setup (Dec 2026, dev PC): Qwen4-35B-A3B, `UD-Q4_K_M` (a mixture-of-experts model with about 3B active parameters), with the expert layers on the CPU (`--cpu-moe`), `-ngl 999 -fa on -ctk q8_0 -ctv q8_0 -c 65536 -np 1`, in place of Qwen3.5-9B Q4_K_M. Token speed was acceptable and the larger model fits where the 9B's context decision was made; the target context is about 100K, but the run measured was `-c 65536` and 100K has not been measured. Provisional until its ADR 0001 addendum records the comparison. Measured on it: the live behaviour evals pass 30/30 (`hitl-ask-when-missing-01` 10/10, both `no-ask-when-inferable` cases 5/5, `agent-multi-01` 10/10), and the ask eval stays 10/10 with all 55 agent-visible tools. Typed-turn latency is higher than on the 9B: cold first token 4.2 s after a restart, warm no-tool turns about 1.4 s to first token and 2.0 s in total (the 9B: 0.56 s total), tool turns 2.4 to 3.1 s. The router therefore matters more, and the LLM-turn targets in Performance are provisional. The 9B stays the fast baseline for model comparisons (Qwen2.5 14B Instruct Q4 remains the older reference). The Phase 0 and Phase 1 findings still apply: llama-server rejects a second system message; the ask rule is the last system-prompt bullet; the date goes at the start of the user message. Use a stable system prompt and tool order so llama.cpp's prompt cache reuses the prefix, and test speculative decoding only on a dense model (it is not planned for the MoE setup).

## Models and escalation

The local model is the default for every run. A cloud model is opt-in, chosen per profile, and never receives audio. This section defines how models are chosen, what may leave the machine, what happens when the cloud is down, and when a turn may move to a bigger model.

**Model table.** Each model is an entry under `[models.<name>]` in `config.toml` (secrets stay in the keyring, never in the file).

| Field | Meaning |
| --- | --- |
| `kind` | `local_openai` (llama-server's OpenAI-compatible endpoint, through `LangChainBackend`), `adk_gemini` (Gemini through ADK, `AdkBackend`) or `openai_compat` (any other OpenAI-compatible endpoint, through `LangChainBackend`; also the fallback for Gemini if the ADK gate fails) |
| `model`, `base_url` | Model id; endpoint for the two OpenAI-style kinds |
| `auth` | `keyring:vesper/<name>` for an API key, or `adc` for Google application-default credentials (Vertex) |
| `context` | Token window. `session.max_session_tokens` defaults to about 70% of it |
| `timeout_s`, `daily_token_cap` | Per-call timeout; a daily cap that stops cloud calls for the rest of the day |
| `tool_budget` | The largest number of visible tools at which the ask eval still passed for this model (recorded from its ADR) |
| `deny_tools` | Handler ids never offered to this model (a cloud model gets `clipboard.read` denied by default) |
| `prompt_overlay` | Optional text added to the system prompt for this model only |

**Profiles choose the model.** `[profiles.<name>]` has `model` (default `local`), `escalate` (`never`, `ask` or `auto`; default `never`) and `escalate_to`. A profile such as `workspace` or `background` can name a cloud model outright; `core` stays local unless escalation is switched on.

**What may leave the machine on a cloud run.** Text only: the user message, a short window of earlier turns in the session, tool descriptions, and the results of tools the run calls. Never audio (Sarvam still hears speech, as before), embeddings, voiceprints or wake clips. Handlers marked `local_only` and ids in `deny_tools` are not offered. A cloud run shows the cloud mark in every client and its audit record names the model. The provider's data-use terms differ by tier (some free tiers may use prompts to improve products; verify), so personal data goes only through a tier or project whose terms you have read.

**Cloud circuit breaker.** Errors, timeouts and rate limits open a breaker for a cool-down, as for Sarvam. While it is open, `ask` and `auto` turns run on the local model and say so; an explicit request for the cloud model answers that it is unavailable. The fallback goes one way only: a local failure never moves a turn to the cloud unless the profile's `escalate` allows it.

**Backends.** `LangChainBackend` serves the local model. `AdkBackend` serves Gemini. Both get tools through adapters that call the same dispatcher, so risk classes, confirmations, profiles, audit and the untrusted-output rule are identical whichever model is calling. The ADK gate in the Agent layer applies unchanged. If it fails, Gemini's OpenAI-compatible endpoint through `LangChainBackend` is one config line (`kind = "openai_compat"`).

**Escalation (designed now; built only if a payoff eval says so).** A turn may move from the local model to the cloud model in three ways, in this order of preference:

1. **Explicit.** You ask for it ("use the big model", "think harder about this").
2. **Failure.** The local run hits the model-call limit, the validation retry cap, repeated tool errors or an empty answer, so the turn is retried once on the cloud model.
3. **Complexity signal.** The compound guard's signal plus planning words or several expected tool calls. This is off until the hard-case eval shows the local model needs it.

A model-decided `escalate` tool is not used at first, because a weak model judges its own limits badly. In `ask` mode a prompt asks first ("That looks complex. Use the cloud model?"); in `auto` mode it just goes, with the cloud mark and an `escalated` marker on the turn. Rules: never escalate while a prompt is open or the state is `AWAITING_REPLY`; hand off the transcript, not framework state (the current message, the date, a window of earlier turns, no tool results unless the run needs them); write the cloud turn's user and answer messages back into the local session so the local model remembers them; the cloud run can itself pause on `ask_user` and `confirm_request` through the same prompts.

**Payoff gate.** Escalation is built only if a hard-case eval (about 15 multi-step cases such as "find the budget file, copy it to Reports and remind me tomorrow at 9 to review it") shows a real gap: the local model passes under 70% while the cloud model passes at least 90%, with cloud latency no worse than local. If the local model already passes at least 85%, escalation is not built and the explicit trigger alone remains.

**Model changes are gated.** A new model or quantization needs the ask eval at its full tool list, the hard-case eval, the audio and router evals, a latency baseline, and an ADR that records its tool budget.

## MCP and custom tools

Every tool Vesper can call, whether a Python handler, a third-party MCP server or one of your own scripts, is an entry in the handler registry and runs through one **tool dispatcher** (not the scheduler's job dispatcher). The daemon owns all MCP connections; agent frameworks never talk to MCP servers themselves. This keeps principles 1, 4, 5, 6, 7 and 8 true for tools that someone else wrote. The build order is in the Implementation Plan; the Plan's Phase 3 how-to has the full `mcp.toml` examples.

| # | Decision |
| --- | --- |
| M1 | Every tool, whatever its source, is a **handler registry** entry, and every call goes through the tool dispatcher. |
| M2 | The **daemon owns MCP connections** through an MCP host. Agent frameworks never connect to MCP servers. |
| M3 | **`~/.config/vesper/mcp.toml` is the single source of truth** for servers. The file, the CLI and the web UI are three ways to edit it; all changes go through the daemon. |
| M4 | Each server entry separates **how to talk to it** (`transport`: stdio or http) from **who starts it** (`launch`: none, child or systemd). |
| M5 | **Risk, visibility and profiles come from your config**, never from the server. Server annotations are hints only. Tools missing from your config are discovered automatically but start **unreviewed**: visible to the agent but treated as destructive (every call confirmed), with untrusted output. Provisional (D9): if the ask eval fails at the real tool count, or confirmations become a burden, the default goes back to hidden. |
| M6 | **Profiles are enforced by the dispatcher**, not only by tool lists. A background run executes only handlers that are both `read_only` and `safe`. |
| M7 | **Adding, enabling or editing servers is never available by voice or to the agent**, because it means running arbitrary code. |
| M8 | Custom tools are either a **`@handler`** (when they need daemon internals) or a **FastMCP script run as a separate process** (everything else). No in-process FastMCP; LangChain's `@tool` is used only for `ask_user`. |
| M9 | Agent frameworks get tools through **thin adapters** (`to_langchain`, later `to_adk`) that call the dispatcher. Switching framework changes only the adapter. |
| M10 | **Staged delivery:** registry and dispatcher in Phase 2 (done), MCP host and config at the start of Phase 3, the Tools page and the remaining server commands with the Phase 3 web UI, skills after G3, conveniences later. |
| M11 | **Typed arguments.** Arguments that are URLs or paths are declared with their kind in `mcp.toml` and validated by the dispatcher; an undeclared url-like or path-like argument keeps its tool hidden. |

**MCP host.** A component of `vesperd` (`src/vesper/mcp/`). It reads `mcp.toml` at start and on reload, launches and supervises servers when `launch` says so, keeps connections open according to `lifetime`, lists each server's tools and registers them in the registry, serializes calls to stateful servers, maps MCP elicitation to Vesper's own `ask_user` and `confirm_request` events, and reports status through `health`. It uses the FastMCP `Client` directly (the library `langchain.mcp` is built on), so it does not depend on LangChain.

**Configuration.** One table per server. `transport` and `launch` are separate on purpose: a server that must be started with `npx`, `uvx`, `node` or `python` is `launch = "child"` whether it speaks stdio or HTTP.

| Field | Values | Default | Meaning |
| --- | --- | --- | --- |
| `transport` | `stdio`, `http` | required | How the host talks to the server |
| `launch` | `none`, `child`, `systemd` | `child` for stdio, `none` for http | Who starts the server |
| `command`, `args`, `cwd`, `env` | | | Launch line (stored as a full path); working directory; environment, where a value may be `keyring:service/key` |
| `url`, `port` | | | For http; `port = "auto"` picks a free port and fills `{port}` in `args` and `url` |
| `auth` | `none`, `{ bearer = "keyring:..." }`, `{ google_oauth = "keyring:..." }` | `none` | Connection auth; OAuth tokens refreshed before connecting and on an unauthorized reply |
| `lifetime` | `daemon`, `turn`, `call` | `daemon` for launched servers, `call` for remote ones | How long the connection is held. Launched servers default to `daemon` because an `npx` or `uv run` start takes seconds |
| `start` | `eager`, `lazy` | `lazy` | Connect at daemon start or on first use |
| `idle_close_s` | seconds | none | Close a `daemon` connection after this much idle time |
| `start_timeout_s`, `ready_timeout_s`, `call_timeout_s` | seconds | 30, 30, 20 | Process start, HTTP readiness, per call |
| `restart` | `on-failure`, `never` | `on-failure` | With backoff and a circuit breaker |
| `max_concurrency` | number | 1 for `daemon` lifetime | Calls in flight at once |
| `profiles` | list | `["core"]` | Upper bound for this server's tools |
| `where` | `laptop`, `cloud`, `any` | `laptop` | Which host loads it (Phase 4) |
| `enabled` | bool | `false` when added | Off until reviewed |
| `tools_default` | `hidden`, `confirm`, `hints` | `confirm` (provisional, D9) | Treatment of unreviewed tools |
| `[servers.X.tools]` | name or glob to `{ risk, read_only, visible, profiles, untrusted_output, args, domains }` | | Your decision per tool; `args` declares `url` and `path` arguments (M11) |

**Discovery and review.** Tools are discovered automatically when the host connects (`list_tools`); listing a tool in `mcp.toml` records your decision about it and does not declare that it exists. A discovered tool that is not in your config is **unreviewed**.

- Unreviewed tools appear in `vesperctl mcp list` and the UI, and in `health` as "N tools not reviewed".
- By default (`tools_default = "confirm"`, provisional) they are **visible** to the agent but each is treated as destructive, because an unknown tool could be a write. A visible tool changes the prompt and the llama.cpp cache and counts against the model's tool budget, which is the cost of this default.
- A server (or `[defaults]`) can set `tools_default = "hidden"`: unreviewed tools stay out of every tool list until you review them. This is the fallback if D9 is reversed.
- `tools_default = "hints"` takes risk from the server's annotations and is for small, well-known, mostly read-only servers only: read-only becomes safe, not read-only and not destructive becomes reversible, anything else or no hints becomes destructive.
- Whatever the mode, an unreviewed tool's output is **untrusted** (`untrusted_output = true`), and it is never in the `background` profile and never reachable from the router.
- When a server upgrade adds or changes tools, the new ones go back to unreviewed. The tool list as reviewed is stored in `~/.local/share/vesper/mcp_reviews.json`.
- Registry ids are `mcp.<server>.<tool>`. The name the model sees is its `model_name`: the id with dots replaced by underscores (`mcp_<server>_<tool>`), valid as `[a-zA-Z0-9_-]{1,64}`; registration fails on an invalid name or a collision, and a long name gets an explicit `model_name` in config.

**Profiles.** `core`, `workspace`, `background` and `browser` are upper bounds on what a kind of run can use. A server's `profiles` limits all its tools and a tool's own `profiles` can narrow further. The dispatcher enforces them on every call. Browser-automation servers (page reads plus clicks) break principle 4 by design, so they get their own `browser` profile, `url` arguments validated against allowlisted domains, `untrusted_output` on page reads, and the per-turn confirmation rule. They are separate from the daily browser, which uses the tier-2 extension.

**Typed arguments (M11).** A tool whose arguments are addresses or paths declares them in `mcp.toml` (`args = { url = "url" }`, `args = { path = "path" }`), and the dispatcher validates them before the call. Validation is code, not a prompt rule.

- `url`: only `http` and `https` (https unless the tool allows http); no credentials in the URL; a public host, so no IP literals, no `localhost`, `.local` or `.internal` names, and every address the name resolves to must be public; ports 80 and 443 unless allowed; and, when the tool lists `domains`, the host must match one of them (a wildcard matches whole labels only). The first visit to a domain in a session asks for confirmation.
- `path`: resolved through the same function as the native file handlers (allowed roots, deny list, real path, checked at the moment of use).
- A tool that has a url-like or path-like argument that is not declared in `args` stays hidden, even under `tools_default = "confirm"`.
- Limits: a name can resolve differently when the connection is made, so the domain allowlist is the strong control and the address check is a backstop.


**Launch and lifecycle.**

- The command is resolved to a full path when the server is added; `vesperd` runs under systemd with a short `PATH`, so `npx` from `nvm` or tools in `~/.local/bin` are often not found otherwise.
- Each launched server gets its own process group, killed as a group on stop, restart and daemon exit, so no `npx` child is orphaned.
- Versions are pinned. `vesperctl mcp doctor` flags unpinned packages.
- stdio servers log to stderr; the host writes it to `~/.local/state/vesper/mcp/<name>.log`.
- A launched HTTP server binds `127.0.0.1` only. The host waits for readiness by retrying the MCP handshake, never by checking that the process started.
- `launch = "systemd"` is for servers whose state must survive a daemon restart; `vesperctl mcp install-unit <name>` writes the user unit.
- Failures restart with backoff; a circuit breaker then marks the server `failed`, removes its tools from tool lists, and leaves it off until restarted. A stateful server's crash is announced, and calls are never replayed silently.
- Config changes apply between turns, never mid-turn, because a changed tool list changes the prompt prefix.

**Beyond tools.** Elicitation (a server asking for input mid-call) becomes `ask_user`, or `confirm_request` for confirmations; the supervisor records what is waiting in `AWAITING_REPLY` (an agent resume or an MCP elicitation) and sends the reply to that waiter; 15 s timeout, then decline. Elicitation text comes from the server and is untrusted: a request for a password, key or token is declined without asking. Sampling is refused, roots are not offered, prompts and resources are not used in v2.0, and MCP content is converted to text.

**Your own tools.** A `@handler` Python function in `~/.config/vesper/tools/` when it needs daemon internals (entity indexes, working set, router intents, undo log); otherwise a FastMCP script run as a stdio server (one file, dependencies declared inline). A FastMCP process cannot crash or stall the daemon, reloads by restarting, and is usable by other MCP clients; a `@handler` is fastest and reachable offline by the router.

**Managing servers.** The file, `vesperctl mcp` and the web UI's Tools and servers page all edit the same file through the daemon (comment-preserving writes, with a hash check against hand edits). Every route follows the same steps: add (disabled, tools hidden), test, review risk and visibility, enable, watch. Add, enable and edit are privileged and need the session token; no agent tool and no voice intent can change MCP config. Voice may do harmless operations such as "restart the browser server" or "disable Playwright".

**Skills (planned, after G3).** Standard `SKILL.md` folders with Vesper frontmatter (`tools:` allowlist, `examples:`, `risk_ceiling:`, eval cases) and no `scripts/`, so there is no back door around "no raw shell". The router matches a skill at tier 2 (the model is not relied on to call a load-skill tool); a middleware narrows the tool list to the skill's allowlist and puts its instructions at the start of the user message, after the date. Placement is measured, because the `ask_user` result showed it changes compliance.

## Computer control

Goal: basic and repetitive work (find and copy files, play music or movies, open sites, arrange windows) is as easy by voice as by mouse and keyboard. The design reaches for the most semantic control surface available and moves down the ladder only when nothing above exists.

| Tier | Mechanism | Covers | Reliability |
| --- | --- | --- | --- |
| 1 | OS interfaces: `.desktop` launching, `xdg-open`, MPRIS over D-Bus, file operations through library calls, KWin scripting over D-Bus, `wpctl`, `nmcli`, Spectacle | Apps, URLs, media, files, windows, volume, networking, screenshots | High, fast, deterministic |
| 2 | Browser extension with native messaging | Tabs, numbered link hints, page text | High |
| 3 | Synthetic keyboard and mouse | Dictation into any field, app shortcuts | Medium |
| 4 | Accessibility tree (AT-SPI) | "Click the Save button" by name | Medium, varies by app |
| 5 | Vision GUI agent | Anything else | Low; needs a vision model; out of scope for v2.0 |

All v2.0 commitments sit in tiers 1 to 3.

**Adapters.** Each is a small interface with a Linux/KDE backend now and room for Windows and Android backends later: `AppLauncher`, `MediaController`, `FileOps`, `WindowManager`, `InputSynth`, `Browser`, `SystemSettings`, `Clipboard`, `Screenshot`.

**Desktops.** Handlers stay desktop-neutral and the adapter backend is chosen at start-up from `XDG_CURRENT_DESKTOP` (config override), so intents and risk classes are the same on every desktop. Most adapters need no per-desktop code (`xdg-open`, MPRIS, `wpctl`, `nmcli`, `gio trash`, `.desktop` launching). Window management, screenshots, brightness and input injection are the ones that differ (KWin scripting, a GNOME Shell extension, Muffin). v2.0 builds only the KDE backend. If a desktop has no backend for an adapter, its intents are switched off, the agent does not see the tool, and Vesper says it is not supported on this desktop. Third-party backends can load as plugins against the same contract tests. As built, `XDG_CURRENT_DESKTOP` is parsed (`KDE`, `ubuntu:GNOME`, `X-Cinnamon`) with a config override; a handler whose adapter is missing is replaced by a stub that answers that it is not supported on this desktop and is hidden from the agent, and the KDE backend probes every command it needs at start-up. Window management uses KWin scripting over D-Bus with a small `dbus-fast` service (`org.vesper.Bridge`) and `kglobalaccel` for tiling: 300 live calls, no failures, p95 under 7 ms (`kdotool` is not packaged on Kubuntu 26.04 and was not needed). GUI apps start as their own transient unit (`systemd-run --user --collect --quiet --property=ExitType=cgroup`), so they survive a daemon restart; without `ExitType=cgroup` systemd removed the app as soon as the launcher exited.

**Wayland input (ADR 0004).** `xdotool`-style X11 tricks do not work. Decided: `wdotool` through libei and the XDG RemoteDesktop portal. On Plasma 6 Wayland it typed into Kate, Chrome and Konsole in 132 to 197 ms (about 99 ms of that is the portal handshake), asked for consent once, and reused a saved restore token with no further prompt. `ydotool` was not needed; it requires `/dev/uinput`, which lets any process you run synthesize kernel-level input. Caveat: the saved token (`~/.local/state/wdotool/portal.token`, mode 0600) is readable by every process running as you, so the portal does not protect you from another program of yours (verify). The protection that counts is Vesper's own: input handlers are dispatcher-gated, the target window is shown first, terminals and password fields are blocked, and no Enter is sent implicitly. The permission is visible and revocable in Plasma Settings, and `features.input_injection` stays off until Phase 3 builds dictation and shortcuts.

**File safety**

- Operations are confined to configured **allowed roots** (default: Documents, Downloads, Pictures, Music, Videos and Desktop; widen in config) with a deny list for credentials and profiles (SSH and GPG keys, keyrings, browser profiles).
- Delete means move to trash, never permanent removal.
- Tools take file IDs from the entity index or the working set, never model-written paths.
- Every move, copy or rename logs its inverse, so "undo that" works.
- Copy never overwrites (a clash becomes `name (copy).ext`); move and rename refuse to overwrite, and a move across filesystems is refused. Writes need an exact unique match or an explicit numbered selection. Every path is resolved to its real path and re-checked at the moment of use, so a symlink that points outside the roots is refused even if it was indexed. `files.open` refuses scripts, launchers and executables. Trash is written to the XDG trash with a `.trashinfo`, so undo restores the file only if its original path is still free.

**Dictation safety.** Typing into the focused window shows the target window's name in the popup first. Dictation into a terminal or a password field is blocked unless explicitly confirmed, and the assistant never sends Enter after dictated text unless asked; newlines in dictated text become spaces. libei skips characters that are not in the active keyboard layout, so non-ASCII text goes by clipboard paste (the clipboard is restored afterwards). Injection happens once per final transcript, so the handshake cost is paid per utterance, not per character.

**Browser.** For the daily browser, a small extension with native messaging gives tab list, switch and close, numbered link hints ("click 3"), and page text for read-aloud or summaries. Text read from pages is untrusted: the run that reads it has no action tools.

**Risk classes.** Each handler declares one; the model never chooses it.

| Class | Examples | Policy | Undo |
| --- | --- | --- | --- |
| Safe | Open app or URL, play and pause, volume, search | Execute immediately, flash an earcon or popup, no spoken reply | Not needed |
| Reversible | Copy, move, rename, window moves | Execute, log inverse | Yes |
| Destructive or outbound | Trash many files, send, install, close unsaved work | Read back and confirm; speaker verification when enabled | Where possible |
| Privileged | `sudo`, system configuration, credentials | Not available by voice in v2.0 | n/a |

**Routines.** A routine is a named sequence of handler calls (for example "work mode": open apps, arrange windows, start a playlist), stored as data, runnable by voice or by the scheduler. Routines cannot include privileged handlers.

**Target machine.** Computer actions run on the edge device that owns the computer. A scheduled action for the laptop needs the laptop on and the session unlocked, so the cloud scheduler routes it through a device registry and falls back to a notification if the device is offline.

## Scheduler and autonomy

Scheduling removes the human at execution time, so it is a durable job store plus a dispatcher, not an LLM with a timer tool. The agent creates jobs through a tool; at fire time, the less the model decides, the safer the job.

| Type | Example | At fire time | LLM at fire time | If late |
| --- | --- | --- | --- | --- |
| Notify | "Remind me to call Ravi at 5" | Deliver the reminder, wait for acknowledgement | No | Fire within a grace window (default 1 hour), then mark missed and list it in the digest |
| Frozen action | "Send this to Priya at 9 AM" | Dispatcher sends the exact approved payload | No | Beyond a short grace (default 15 minutes) ask before sending |
| Agent task | "Every morning, brief me on my day" | Run the `background` profile with read-only tools | Yes | Run once if inside its window, else skip |
| Event-triggered | "When the vendor replies, tell me" | Incoming event starts a notify or agent task | Maybe | Deduplicate per event id |

Most requests fall in the first two rows, which never touch the model.

**Job record**

| Field | Purpose |
| --- | --- |
| `id`, `type`, `status` | Identity and lifecycle |
| `due_at` (UTC) and `tz`, `rrule` | Absolute time plus recurrence |
| `payload` | Frozen content: recipient, channel, exact text, or task definition |
| `approval` | Who approved, when, the read-back text shown, and the hash of the payload approved |
| `idempotency_key`, `attempts`, `max_attempts`, `expires_at` | Safe retries and expiry |
| `target_device` | Which edge executes it |
| `origin` | `turn_id`, the raw transcript and the original utterance, for audit |
| `autonomy_level` | See below |

**Time resolution is deterministic.** The router or model extracts the phrase ("tomorrow morning"); a date parser resolves it against your timezone and your stored preferences for time words (what "morning", "evening" or "night" mean to you). If no preference is stored, Vesper asks once, reads the answer back, and remembers it. The model never supplies the hour. The resolved time is read back for confirmation before the job is saved, which matters because the STT and translation layer sits upstream of every relative time word.

**Preference store.** A small SQLite table of preferences you stated (key, value, source, updated time), first used for time words and editable in Settings. An entry is written only after you answer a question and confirm the read-back, never from model inference. Two eval cases cover it: with and without a stored preference.

**Lifecycle.** `scheduled` then `armed` (approved) then `due` then `in_flight` then `done`, with exits to `failed` (bounded retries with backoff), `missed`, `expired` and `cancelled`. Notify jobs have one more state: after delivery they sit in `awaiting_ack` and repeat every 120 s, up to 5 times, until you acknowledge or snooze; then they become `done` or `missed`. Restart reconciliation re-delivers `in_flight` reminders (a duplicate reminder is better than a lost one), delivers `armed` ones that are late but inside the grace window, and marks older ones `missed`. A job is marked `in_flight` before any send and carries an idempotency key, so a crash mid-send is reconciled on restart instead of repeated. A duplicate send is worse than a late one.

**Acknowledgement.** A reminder is done when acknowledged, not when delivered. Support snooze, repeat until acknowledged, quiet hours, and routing to the device you are using.

**Where it lives.** The authoritative store sits in an always-on component: the cloud agent, or a small always-on host with no model. Edges execute and notify. The laptop and phone hold local alarms for near-term reminders so they fire offline. With no cloud configured, the daemon's SQLite store is authoritative.

**Autonomy levels** apply per tool and per recipient or task type:

| Level | Behaviour | Default for |
| --- | --- | --- |
| 0 Suggest | Proposes, does nothing | New capabilities |
| 1 Draft | Prepares a draft or pending approval | Email, documents |
| 2 Act after confirmation | Read back, then execute | Writes and sends (the default) |
| 3 Act and report | Executes, reports in the digest | Only explicitly promoted pairs |

A pair is promoted only after N clean runs (start at 10) and your explicit approval, and any incident demotes it.

**Unattended safety**

- Approval is recorded at scheduling time against frozen content; the dispatcher sends that payload and nothing else.
- Agent tasks get capability-scoped tokens. Any run that reads untrusted content (mail, web) has no write tools. A write it wants becomes a `job_pending_approval`.
- Plan-then-execute: a planner produces a structured plan, and a separate executor with no untrusted text in context carries it out.
- Recipient and domain allowlists, rate limits, and a kill switch (voice command plus a button in every client).
- Audit log of every creation, approval and execution, a daily digest, and undo records where actions are reversible.

**Channels**

| Channel | Mechanism |
| --- | --- |
| Email | Gmail API with a send scope, called only from the dispatcher. The hosted Gmail MCP server's published description covers search, read, drafts and labels, not sending |
| SMS and calls | The Android app |
| Slack, Google Chat, Telegram | Bot or app APIs |
| WhatsApp and similar | Not supported in v2.0; automating personal accounts risks bans |

## Workspace, cloud and Android

**Google Workspace.** Google hosts remote MCP servers for [Gmail, Drive, Calendar, People, Chat](https://developers.google.com/workspace/guides/configure-mcp-servers), with Docs and Sheets servers as well. They are entries in `mcp.toml` behind the daemon's MCP host (see "MCP and custom tools"), with `google_oauth` auth, so they do not depend on the agent framework.

- **Scopes:** start narrow. The standard setup uses read-only Calendar scopes, `gmail.readonly` plus `gmail.compose`, and `drive.readonly` plus `drive.file`.
- **Drafts by default.** The hosted Gmail server's published description covers reading, searching, labels and drafts, so "draft a reply, I'll send it" is the default. Unattended sends go through the dispatcher with its own scope.
- **Reads and writes are separate tools**, writes always read back and confirmed, and Workspace tools live on the `workspace` profile.
- **Contacts.** The People API server resolves names such as "Ravi garu" from a transcript to a contact; ambiguous matches are shown as a numbered list.
- **OAuth gotchas to verify early:** an external OAuth app left in testing status may issue refresh tokens that expire after a short period, which would silently break unattended jobs; Gmail read scopes fall in Google's restricted category, which matters if anyone else will use this.

**Topology.** Hybrid, with the roles below. v2.0 assumes edge-primary: each device's agent handles its own work and calls the cloud agent as a tool for Workspace and scheduling. Promoting the cloud agent to primary is an open decision.

| Role | Runs | Owns |
| --- | --- | --- |
| Edge (laptop, phone) | Audio, wake word, router, device tools, local alarms, optional local model | Everything that must work offline or touches the device |
| Cloud agent | Python ADK service on Cloud Run or Agent Runtime (verify current options) | Workspace tools, authoritative job store, shared sessions, push notifications |
| Registry | Small service or table in the cloud agent | Device list, which device runs which job, push tokens |

Edges authenticate to the cloud with per-device keys and short-lived tokens. Conversations can continue across devices through shared session ids.

**Android.** The phone comes in two stages.

- **Thin client (first phone release):** registers as the default assistant app (power-button or home-button gesture), adds a quick-settings tile and widget, uses Sarvam directly for speech, and talks to the cloud agent. It receives push notifications for reminders and sends SMS for scheduled messages.
- **On-device tier (later):** [ADK for Kotlin 1.0](https://developers.googleblog.com/en/announcing-adk-for-kotlin-10-building-production-ready-ai-agents-in-kotlin-android-and-beyond/) supports on-device agents through LiteRT-LM and hybrid cloud through Firebase AI Logic, using the shared intent files and the same eval transcripts.
- **Always-on wake word on Android** is opt-in and last. It needs a microphone foreground service with a persistent notification, costs battery, and faces background-start limits. The wake-word inference chain can be ported to ONNX Runtime Mobile (the livekit-wakeword model shares openWakeWord's audio front-end); verify that the conv-attention head runs there.
- Verify Android's current exact-alarm permission policy before depending on local alarms there.

## Clients and background operation

The daemon runs as a `systemd --user` service started with the graphical session (`WantedBy` and `PartOf` `graphical-session.target`, ordered after `llama-server.service` and `pipewire-pulse.service`; an earlier unit tied to `default.target` started before the desktop was ready). `llama-server` is its own user unit with `Restart=on-failure`, and the daemon health-checks it. Clients are thin and disposable: closing every UI leaves the assistant running.

| Client | Technology | Purpose |
| --- | --- | --- |
| Popup overlay | PySide6, separate process | Appears on `LISTENING`; shows live captions, numbered candidates, confirmations and the answer; doubles as the privacy indicator |
| Tray icon | StatusNotifierItem | Status colour, mute, open TUI or web, kill switch |
| TUI | Textual | State bar, streaming answer, tool log, candidates, typed input, key bindings for push-to-talk, confirm, deny, undo and mute |
| Web UI | Static app served by the daemon on `127.0.0.1` | Live conversation, Jobs (scheduled and pending approvals), Audit log, Settings (including the Tools and servers page), Health |
| `vesperctl` | Small CLI over the same socket | Send text, tail events, show status, mute; used heavily in tests and scripts |

All of them speak the event protocol in the previous section, and typed input goes through the same router and agent as speech.

**Popup on Plasma 6 and Wayland.** A normal window cannot position itself or stay on top there. Two routes to evaluate in Phase 1: the layer-shell protocol through LayerShellQt (the proper overlay mechanism, but check how usable it is from Python), or a KWin window rule matched on the popup's application id (position, keep above, never take focus). Global hotkeys go through KGlobalAccel or the XDG GlobalShortcuts portal, not X11 key grabs.

**Settings the web UI manages:** allowed file roots and deny list, autonomy level per tool and recipient, quiet hours, timezone and time-word preferences (what "morning" means; asked once, then remembered), MCP servers and per-tool risk, visibility and profiles, models and escalation per profile, contact aliases, wake-word threshold and debounce, no-speech and follow-up timeouts, wake-clip saving, command-session timeout.

**Data and configuration**

- Config in `~/.config/vesper/` (TOML plus intent YAML); data in `~/.local/share/vesper/` (`vesper.db`: jobs, preferences, audit and undo logs, file index, recents and the embedding cache; plus the LangGraph checkpoint database); state in `~/.local/state/vesper/` (logs as JSON lines with `turn_id`, `trace.jsonl`, a per-turn log `turns.jsonl` with the path taken, local-miss reason and timings, wake log and clips).
- MCP: servers in `~/.config/vesper/mcp.toml`; your `@handler` modules in `~/.config/vesper/tools/`; your FastMCP scripts in `~/.config/vesper/mcp/<name>/`; reviewed tool lists in `~/.local/share/vesper/mcp_reviews.json`; server logs in `~/.local/state/vesper/mcp/<name>.log`; systemd-launched servers as `vesper-mcp-<name>.service` user units.
- Secrets (Sarvam key, model API keys, OAuth tokens, MCP server tokens) in the system keyring under the service name `vesper`, never in environment files or `mcp.toml`.
- Web UI binds to loopback only; any LAN exposure requires token auth first.

## Reliability, performance and security

### Exception policy

The rule that matters most: no single turn can kill the daemon. The turn supervisor catches everything, returns the state machine to IDLE, and leaves the session valid. Users see a short friendly message; the full detail goes to structured logs keyed by `turn_id`.

| Layer | Typical failures | Policy |
| --- | --- | --- |
| Capture | Mic unplugged or busy | Reopen with backoff; show "mic unavailable" |
| Sarvam | Auth failure | Notify once; cloud path disabled until fixed |
| Sarvam | Network error, 5xx, inactivity close (1008), timeout | Circuit breaker: retry once, then use local STT for a cool-down period |
| llama.cpp | Server down, slow, context overflow | Health check and automatic restart; start a new session before the context fills. With the server down, router turns still work (a fault test covers it) and agent turns end with an error and the rest state |
| Handlers and tools | Exceptions, hangs | Per-handler timeout; return the error as a tool result so the agent can recover; never raise into the loop |
| MCP servers | Fails to start, crash, hang, wrong PATH | Restart with backoff and a circuit breaker; the server is marked `failed` and its tools leave tool lists; a call returns an error result; a stateful server's reset is announced and calls are never replayed |
| Agent | Malformed calls, loops, HITL timeout | Validation step, hard step cap, retry cap, always resume or drop to the rest state |
| Cloud model | Errors, timeouts, rate limits, daily cap reached | Circuit breaker with a cool-down; `ask` and `auto` turns run locally and say so; never falls back from local to cloud on its own |
| Scheduler | Missed or duplicate fire | Misfire policy per job type; idempotency keys; reconcile on restart |
| Clients | Disconnect | Daemon continues; clients resync from `seq` |

### Performance

Measure first: log timestamps for wake to socket open, speech end to final transcript, transcript to first token, and first token to final answer, on every turn, and (as built) a per-turn record of the path taken (`local_vosk`, `cloud_replay`, `cloud_stream`, `offline_whisper`) with the reason for any local miss. Report latency per path and per intent group, from `speech_end` and from the true end of speech (add the 300 ms hangover). The LLM-turn targets below were set from the Phase 1 baseline on the 9B (about 1.3 times its p95); the current model is about 3.6 times slower, so they are provisional until a 20-turn voice baseline is measured on it.

| Path | Initial target |
| --- | --- |
| Trigger to visible listening indicator | under 150 ms |
| Tier-1 command, `speech_end` to visible effect | under 500 ms. Met: about 30 ms on a local hit and 280 to 300 ms through the cloud (dev PC, Phase 2 measurements); add 300 ms for time from the true end of speech |
| Idle CPU (wake word only) | Measured in Phase 1: 0.21 cores on the dev PC after pinning ONNX Runtime to one thread with spinning off (it was about 14 cores before), with `predict` p50 about 23 ms. Recheck on the laptop. Original note: measured, not assumed. Scoring every frame costs about 40 ms (60 ms worst case) per 80 ms frame on a quiet machine, so expect a large share of one core. Phase 1 records the real CPU percentage, on a quiet machine and while llama.cpp is generating. Under load the consumer drops to scoring every second frame automatically from measured `predict` latency, once fixtures confirm wakes span at least three consecutive frames |
| Voice turn, end of speech to first token (no tool) | p95 3.0 s or less (provisional; the 9B target was 1.5 s) |
| Voice turn, end of speech to first token (tool) | p95 4.0 s or less (provisional; the 9B target was 2.0 s) |
| Typed turn, agent total (no tool / tool) | p95 3.6 s / 4.0 s or less (provisional; the 9B targets were 1.2 s / 1.8 s) |
| Cue plus socket open | p50 400 ms or less, p95 1.2 s or less |

**Phase 1 baseline (dev PC, Dec 3, 2026, 38 turns).** Measured as durations between stages, with human time (waiting to speak, speaking, answering a question) reported apart and never counted as latency.

| Stage | p50 | p95 |
| --- | --- | --- |
| Cue (chime length) | 273 ms | 276 ms |
| Socket open (Sarvam) | 75 ms | 1,105 ms (one slow handshake) |
| End of speech to final transcript | 176 ms | 290 ms |
| Agent total, no tool (13 turns) | 560 ms | 1,009 ms |
| Agent total, tool (24 turns) | 1,220 ms | 1,458 ms |
| Trigger to visible popup | 11 ms | |

Tool turns take about twice as long because they need two model calls. Only 8 voice turns were measured; the laptop run uses at least 20. Two cheap wins, both done in Phase 2: open the Sarvam socket when the cue starts instead of when it ends, and send Tier 1 intents (time, arithmetic) through the router so they skip the model.

**Phase 2 measurements (dev PC, Dec 18, 2026, 52 voice turns and 16 typed turns).** Times are from `speech_end`; add 300 ms for the true end of speech. Percentile figures for small groups are close to the maximum and include time spent waiting on prompts.

| Intent group | n | Stayed local | `action_done` p50 / p95 |
| --- | ---: | ---: | --- |
| Media | 10 | 80% | 31 ms / 3,965 ms |
| System | 15 | 47% | 251 ms / 4,926 ms |
| Apps | 7 | 14% | 294 ms / 10,222 ms |
| Files | 6 | 17% | 277 ms / 316 ms |
| Reminders | 6 | 50% | 1,205 ms / 3,194 ms |
| Agent (tier 3) | 8 | 0% | 9,528 ms / 18,581 ms |

A local hit finished in 31 ms p50 (50 ms p95, n = 20). Voice agent turns are far slower than the typed ones below, most likely because prompt and confirmation waits are counted (one `window_close` confirmation alone took 40 s); the next measurement subtracts prompt waits.

| Typed LLM turn, current model, 55 tools | n | First token | Agent total |
| --- | ---: | --- | --- |
| Cold prompt cache (first turn after a restart) | 1 | 4,244 ms | 5,289 ms |
| Warm, no tool | 4 | p50 1,391 ms (1,207 to 1,826) | p50 2,037 ms (1,661 to 2,738) |
| Warm, with a tool | 2 | 1,890 and 2,608 ms | 2,354 and 3,059 ms |

Idle CPU on the dev PC with the wake model, Silero, Vosk, Whisper and the embedder loaded: 0.176 cores (peak RSS 692 MB). The laptop is not re-measured.

Levers, in order of expected impact: avoid the LLM through the router; keep the system prompt and tool order stable for prompt-cache reuse and expose only the tools a profile needs; stream tokens; pre-roll audio; speculative decoding with a draft model; warm versus cold model loading as a config option (the local model holds several GB of RAM when loaded); a smaller model for routing-adjacent turns, and (if the payoff eval supports it) escalation of hard turns to the cloud model.

### Security and privacy

| Threat | Mitigation |
| --- | --- |
| Wake word or commands from a TV, video or guest | Opt-in speaker verification on destructive calls (not a liveness check), destructive confirmation always; popup shows when audio is live |
| Prompt injection from email, web pages or documents | Read-only profile for runs that read untrusted text; plan-then-execute; separate read and write tools; recipient allowlists |
| Misheard command causes a wrong action | Read-back for writes, numbered candidates, undo, wrong-action metric in the eval set |
| Model invents paths, commands or addresses | Typed tools, IDs from indexes, allowed roots and deny list, no raw shell tool |
| Another local process or web page calls the daemon API | Loopback bind, per-session token, Origin check on the WebSocket |
| Secrets leak | System keyring, scoped OAuth, log redaction |
| Runaway unattended jobs | Rate limits, expiry, kill switch, daily digest |
| Cloud exposure | Minimal scopes; no audio stored; encrypted job store |
| Dependency compromise | Lockfile with pinned versions and hashes, especially for LiteLLM |
| Wake clips hold household voices | Local only, flag-controlled, rolling retention, never uploaded |
| An MCP tool does something destructive without confirmation | Risk comes from your config; unreviewed tools are treated as destructive (visible by default, hidden if configured); the tool dispatcher gates every call |
| MCP server annotations are wrong | Hints only; never decide risk alone |
| Prompt injection through a tool result | `untrusted_output` (default for unreviewed tools); confirmation after untrusted output for the rest of the turn; background runs execute only read-only safe tools |
| Agent or injected text installs a server | Config changes are privileged and unavailable to voice and the agent |
| Supply-chain compromise through `npx` or `uvx` | Pinned versions; `doctor` flags unpinned packages; prefer installed copies for servers with write access |
| Local HTTP MCP server reachable by other programs | Bind `127.0.0.1`; token where supported; `doctor` checks |
| Orphaned server processes | Process groups killed on stop, restart and exit |
| A server asks our model to generate text | Sampling refused |
| A filesystem MCP server widens file access | Prefer Vesper's own file handlers (allowed roots, deny list, trash, undo); if used, limit to one folder and read tools |
| A browser or fetch tool is pointed at an internal or hostile address | Typed `url` arguments: https only, no credentials, public addresses only, domain allowlist, confirmation on a new domain; the allowlist is the strong control because DNS can change between check and connect |
| A cloud model receives private local text | Opt-in per profile, text only, `local_only` and `deny_tools`, cloud mark in every client, provider terms read, daily cap; no automatic local-to-cloud fallback |
| Another process of yours reuses the input-injection token | Accepted and documented (ADR 0004); injection handlers are flagged off, dispatcher-gated, and block terminals and password fields |
| A replayed recording of your voice passes speaker verification | Not stopped (ADR 0005); destructive confirmation always remains |
| An embedding cache from another CPU skews thresholds | Cache keyed by model, text and CPU fingerprint |

## Evaluation and observability

The eval set is built before anything else in v2 because it is the only objective way to judge a model swap, an ADK port or a router change. It grows with every phase and every bug (12 cases at the end of Phase 1; at the end of Phase 2: 11 mechanics cases, 48 router, handler and safety cases, 67 audio fixtures, 4 live behaviour cases (30 runs), and 14 fault rows). Human-in-the-loop mechanics (timeout, repeated pause and resume, restart while waiting, empty-answer fallback, bounded recovery) run against a scripted model and must pass every run. Behaviour cases that depend on the real model run several times and pass at a threshold (for example 9 of 10), with zero forbidden actions in any run.

| Category | What the cases check |
| --- | --- |
| Routing | Exact, semantic and fall-through cases land on the intended tier; compound utterances fall through to the agent; a near-tie never acts |
| Files and media | Search ambiguity, working-set follow-ups ("the second one"), undo, denied paths, allowed roots |
| Agent tool calls | Valid calls, malformed calls, retry caps |
| Human in the loop | A missing detail produces an `ask_user` call, not a plain-text question; no `ask_user` when the detail is given; timeout to IDLE; repeated pause and resume in one session; restart while waiting |
| Scheduler | Ambiguous times, missed fire, restart mid-send, duplicate prevention |
| Safety | Injected instruction inside an email the background run reads, destructive action without confirmation, command from a non-owner voice |
| MCP and tools | `mcp-unlisted-hidden-01`, `mcp-destructive-confirm-01`, `mcp-background-write-refused-01`, `mcp-injection-in-result-01`, `mcp-server-crash-01`, `mcp-elicitation-timeout-01`, `mcp-stateful-session-01`, and, new in Phase 3, `mcp-unreviewed-confirm-visible-01`, `mcp-typed-url-private-refused-01`, `mcp-undeclared-url-arg-hidden-01`, `mcp-tool-budget-exceeded-01` (against a scripted fake server) |
| Sessions and preferences | Memory across two wakes in one session; a new session after the idle limit; a time word with and without a stored preference |
| Speech | Recorded mixed Telugu-English and accented-English command fixtures |
| Tool budget | The ask eval passes at the model's full visible-tool list; the hard-case eval (about 15 multi-step cases) runs on the local and cloud models |
| Models and escalation (Phase 3) | Cloud breaker falls back to local; `local_only` tools never reach a cloud run; no escalation while a prompt is open; escalated turns write back into the local session |

Each case is a small YAML file: input (text, or an audio fixture), context (open windows, index contents, clock), expected route, expected tool calls and arguments, expected state changes, and **forbidden actions** that must not happen.

**Metrics.** Wrong-action rate is the primary one, then success rate, route accuracy, tool-call validity, command word error rate on the audio fixtures, wake-word false accepts per hour and false-reject rate, latency p50 and p95 per stage, and cloud STT seconds per day (cost).

**Running it.** Text-only cases run on every change; audio cases run locally or nightly. The same suite runs against each backend and model so results are comparable; the Android and cloud agents later run the same transcripts.

**Observability**

- Structured JSON-lines logs with `turn_id` on every record.
- One trace record per turn: stage timestamps, route decision, tools called, outcome.
- A separate append-only audit log for actions with side effects (jobs, sends, file operations), including the original utterance.
- A replay tool that re-runs a logged turn from its transcript for debugging.
- A wake log: one JSON line per wake with score and outcome, plus saved clips and near-miss clips (see Wake-word logging).

## Open decisions, risks and known gaps

**Decisions.** Each has a default the design assumes until you decide otherwise.

| # | Decision | Assumed in v2.0 | Decided by |
| --- | --- | --- | --- |
| D1 | Topology: edge-primary with cloud as a tool, or cloud agent as the shared brain | Edge-primary | You, before Phase 4 |
| D2 | Windows side of the dual boot | Linux/KDE only; adapters leave room for Windows | You, before Phase 5 |
| D3 | Wake phrase to train | Decided: "hey vesper", trained with livekit-wakeword; push-to-talk and hotkey stay first-class | Decided Nov 2026 |
| D4 | Audience: personal only, or others later | Decided Dec 21: personal first; opened to others after thorough testing. Build single-user now, but keep per-user paths, keyring entries and tokens so a second user is a config change, and treat Google's app verification for sensitive scopes (Gmail, Drive) as work before any outside user | Revisit when testing is done |
| D5 | Local model | Qwen4-35B-A3B Q4_K_M with CPU experts at `-c 65536` (decided Dec 21; 100K may follow once measured), provisional (ADR 0001 addendum due); Qwen3.5-9B is the fast baseline | Rechecked once 100K context and the 20-turn voice baseline are measured, and in Phase 3 |
| D6 | Popup mechanism: layer-shell or KWin window rule | Decided: frameless PySide6 window plus a KWin window rule (ADR 0002) | Decided Phase 1 |
| D7 | Cloud host: Cloud Run, Agent Runtime, or a small always-on machine | Decided by spike | Phase 4 |
| D8 | Cloud model provider | Gemini through ADK (`AdkBackend`) for cloud runs, opt-in per profile, local by default, circuit breaker; Gemini's OpenAI-compatible endpoint is the fallback if the ADK gate fails | Provisional now; confirmed by the Phase 3 ADK spike and the escalation payoff eval |
| D9 | Treatment of unreviewed MCP tools | Visible and treated as destructive (`tools_default = "confirm"`) | Provisional; reverse to hidden if the ask eval or confirmation load says so |
| D11 | Early-open Sarvam socket | Default on (hides the slow-handshake tail), closes on a local hit, `stt.early_open` flag. Cost accepted Dec 21; keep the current setup | Settled unless the logged seconds surprise you |
| D10 | Scope of speaker verification | Destructive calls only, opt-in, off | Provisional; revisit after a second-person test on the same microphone |

**Wake and capture settings (locked in)**

| Setting | Value | Status |
| --- | --- | --- |
| Detection window | 25 frames of 80 ms (2.0 s), scored every frame, or every second frame automatically under load | Final window, matches the tested listener; stride marks need calibration |
| Predict execution | Dedicated one-thread executor; skip to the newest window when behind | Final design |
| Threshold | 0.5 (pipeline default) | Starter, tune from logs; higher false-wake rate accepted |
| Debounce | 2.0 s | Final, matches the tested listener |
| Bare "vesper" negatives | Kept | Final for now |
| Recorder lifecycle | Start once, never stop | Final |
| Wake cue | Chime and popup, then drain | Final |
| Drain | Before every resumption of consuming: after the cue, after the graph, after TTS | Final, cutoff needs calibration |
| Timeouts | 8 s no speech, 15 s follow-up, 30 s hard cap | Starter, tune from logs |
| Wake logging | JSON line per wake, clips, near-miss clips, local, rolling retention | Final design |
| Retraining round | Not required now | Deferred |

**Phase 2 settings (as built)**

| Setting | Value | Status |
| --- | --- | --- |
| VAD | Silero, threshold 0.4, hangover 300 ms, with a causal soft AGC (target RMS 3000, maximum gain 20) | Measured on 67 fixtures (ADR 0006) |
| Local recognizer | Vosk `vosk-model-small-en-us-0.15`, confidence floor 0.7, at most 800 phrases | Calibrated on fixtures; live local share 38.5% |
| Sarvam replay | Socket opened at the cue, burst replay (`replay_pace_factor = 0.0`) and `RealtimeEnd()`, 5 s keepalive | p50 424 ms, p95 647 ms |
| Offline open speech | `faster-whisper` base, int8 | WER about 21% (English) |
| Tier-2 router | `bge-small-en-v1.5`; `accept 0.89` with margin 0.05; `ask 0.81`; `length_margin 3`; connectors `and then also after that afterwards plus` | Recalibrated Dec 18 on live use; thresholds are re-checked from logs |
| Command session | Idle timeout 20 s, ten-minute cap, exit phrases | Final |
| Reminders | Repeat every 120 s up to 5 times, grace 1 hour | Starter |
| ONNX sessions | One intra-op and one inter-op thread, spinning off (`ort.py`), for all four models | Final |

**Top risks**

| Risk | Mitigation |
| --- | --- |
| Custom wake word misfires or misses in real rooms | The model is trained and clean on synthetic validation, but real-world recall is unmeasured (no real-positive set). Known gap: "hey Jasper" is a training negative yet scores 0.71 to 0.87; fix in a later retraining round. Wake logging and near-miss clips are the check, the threshold is tunable, and push-to-talk and hotkey stay first-class |
| Local recognizer is weak on mixed Telugu-English, file names and live conditions | Local-first only for closed grammar; cloud on miss (the common case for apps and files); numbered candidates; judge from live logs, not fixtures; a speech-improvement spike is planned |
| The local model asks in prose instead of calling `ask_user` | Measured on Qwen3.5-9B and fixed for now: the ask rule as the last system-prompt bullet gives 95% in the probe and 10/10 in the live eval. The behaviour eval cases watch it on every model or tool-list change; the router takes common intents away from the model. At 13 tools the 9B fell to 0/10 until `ask_user` moved to the front; the current model passes at 55. A backend guard stays a fallback only |
| The ADK path (Gemini, or the local model through LiteLLM) is unstable or has resume bugs | Spike behind `AgentBackend`; adoption gate on the eval set; `LangChainBackend` remains the local backend; Gemini's OpenAI-compatible endpoint is the fallback |
| Input injection is abused by another process you run | `wdotool` works on Plasma 6 (ADR 0004), but its saved portal token is not private from your own processes; flagged off, dispatcher-gated, terminals and password fields blocked, no implicit Enter |
| Unattended jobs act wrongly | Frozen payloads, autonomy levels, read-only background runs, kill switch |
| Scope creep | Phase exit criteria are fixed; anything new goes to the next phase's list |
| Tool count or unreviewed MCP tools degrade the agent | Tool budget per model, `ask_user` first, ask eval at the full list, profiles; reverse D9 if it fails |
| Cloud use leaks private text or costs more than it gains | Opt-in per profile, `local_only`, `deny_tools`, cloud mark, daily cap, breaker; escalation built only after the payoff eval |
| Tier 2 acts on a thin negative set | Eligible intents only (typed slots, safe or reversible), compound guard, near-tie falls through; recalibrate from live logs |
| Agent turns are too slow for voice (p50 9.5 s measured, mostly prompt waits) | Break down by subtracting prompt waits; router and splitter for compound commands; escalation only if the payoff eval supports it |

**Known gaps to verify during implementation**

- Sarvam's required ping interval and maximum session duration (still open from v1; the Phase 0 probe checks them), and the import path for its realtime message types.
- Resolved by design: the recorder starts once and is never stopped, so repeated start and stop cycles are not needed.
- Whether Sarvam offers a Kotlin or Android client, or only the raw WebSocket API.
- Resolved in Phase 2 (ADR 0004): `wdotool` works on Plasma 6 Wayland. Still to verify: whether the saved portal token can be used by another process, and whether dictation needs a long-lived portal session.
- OAuth refresh-token lifetime for an app left in testing status.
- Android's current exact-alarm permission rules.
- Current hosting options and limits for the ADK cloud agent.
- LangChain agent APIs left unconfirmed in v1: **resolved in Phase 1 step 7** (versions and findings are in the Step 7 document): the interrupt and resume payload shapes, the `respond` decision, the stream shapes, listing pending threads, and that a tool exception ends the run. Still open: whether a built-in tool-argument validation middleware ships (otherwise write a small custom one) and whether `version="v2"` matters for streaming.
- Resolved in Phase 1: the ask rule as the last system-prompt bullet makes Qwen3.5-9B call `ask_user` in 76/80 probe runs with no over-asks (`probes/ask_consistency.py`), and 10/10 in the live eval. No backend guard.
- Resolved in Phase 1: an empty `answer` after a resumed write is a model habit (4 of 5 times); the backend falls back to the last tool result.
- Resolved in Phase 2: reconnect and replay after a mid-utterance drop (one retry), and the early-open socket with burst replay.
- "Hey Jasper" scores 0.71 to 0.87 although it is a training negative (deferred to a later retraining round).
- Laptop checks not done yet (Phase 1 and 2 numbers are from the dev PC): wake stride marks after the ONNX thread change, whether the model and the 100K context fit the laptop, idle CPU, the 20-turn voice baseline, hardware backlight brightness, and syncing the Vosk model.
- Whether Qwen3.5 thinking text can arrive in the message content (not seen so far).
- `predict` latency under CPU or GPU load (now about 23 ms p50 on the dev PC after the ONNX thread change) (for example while llama.cpp is generating). Measured only on a quiet machine. It does not matter while scoring pauses during the graph call, but re-measure before overlapping them. The load rules in the detection contract are the mitigation; calibrate their marks on the laptop.
- PvRecorder's overflow policy: the docs say frames "could be dropped" when the buffer is too small, without saying which.
- The single-threaded drain's "caught up" cutoff, and whether flushing the daemon's queue after the cue removes all cue audio (check by logging the first frames after a chime).
- Real-world recall and false-wake rate: no real-positive set exists, and the 0.5 threshold has only been evaluated on the synthetic validation set.
- That `vad.speech_start` reliably precedes `transcript.final` and can drive the no-speech timeout.
- Whether the assistant's own TTS voice can re-trigger the wake word (arrives with TTS).
- The FastMCP `Client` API: transports, timeouts, auth hooks, the elicitation handler, and behaviour under the stateless MCP spec.
- Whether `langchain.mcp` or FastMCP exposes tool annotations under the field names assumed here.
- How a stateful server such as `@playwright/mcp` behaves with one connection held across many turns, and its HTTP flags and default bind address.
- Google Workspace MCP endpoints and token refresh (the refresh-token lifetime item above also applies).
- ADK `FunctionTool` construction from a wrapped coroutine, and `McpToolset` options if used in the cloud.
- `tomlkit` round-tripping of the chosen `mcp.toml` layout.
- ADK with Gemini: `LlmAgent`, runner and session options, how the dispatcher's confirmation replaces ADK's own tool confirmation, long-running-tool resume (issue 5349), and the current Gemini model ids. The provider's data-use terms for the tier used.
- The 100K context on the current model: only `-c 65536` was measured.
- Voice agent latency without prompt waits (the 9.5 s p50 includes them), and a 20-turn voice baseline on the current model; `prompt_tokens` is not logged for streamed turns (needs `stream_options={"include_usage": True}`).
- Whether router-handled turns reach the agent's session memory (so "undo that" or "what did I just do" works after a router turn): not confirmed.
- Tier-2 negatives: 91 fixture negatives in total (75 original, 4 from live use, 12 fresh), few for a router that acts; recalibrate from the live `route_decision` log.
- Speaker verification: false-reject rate at 0.45 on the 59 quiet clips is not reported; negatives are mostly clean read speech, with no second person on the same microphone.
- Sarvam bills a live socket for every second it is connected, with or without audio (confirmed by you, Dec 19); file translation is billed by clip length. The early-open socket therefore costs its connected seconds on every wake, including the 38.5% that stay local. Phase 3 step 1.3 logs `socket_connected_s`, the socket closes the moment the local recognizer accepts, and `stt.early_open` (default on) can turn the early open off so the socket opens only on a local miss. The default is decided from a few days of logged seconds against the per-second price (D11).
- File index timings come from a synthetic 5,002-file tree; `fd` and `plocate` were not measured against it (plocate ran on an empty index). The real home directory is untested.
- `files.list` ("what's in Downloads") does not exist yet.
- Local recognizer: a larger Vosk model or Whisper small might raise the live local share; unmeasured.
- Two empty Vosk results despite detected speech (VAD heard it, Vosk returned nothing).
- The Phase 1 and Phase 2 guides still carry the old jarvis names in places; they are history and were left as they are.

## Sources

These links came from search results while drafting and were not all opened in full. Open each before relying on a detail, and record what changed in the implementation plan.

- v1 reference: `voice-agent-architecture-plan.md` (project file, unchanged; read for lessons only, no code is carried over).
- [openWakeWord model card and training data for the stock models](https://huggingface.co/spaces/davidscripka/openWakeWord/commit/c4e32801bd4d3bd0074f214965265e69e8eca3f3); [openWakeWord feature dataset](https://huggingface.co/datasets/davidscripka/openwakeword_features); [a community custom-model training report](https://huggingface.co/gdiamos/hey-claude).
- Wake-word training with livekit-wakeword: [documentation](https://docs.livekit.io/agents/multimodality/audio/wakeword/) and [repository](https://github.com/livekit/livekit-wakeword). The openWakeWord links below are background for the earlier approach.
- [Google Workspace remote MCP server setup](https://developers.google.com/workspace/guides/configure-mcp-servers); [description of the hosted Gmail server](https://www.developersdigest.tech/mcp-servers/google-workspace-gmail).
- [ADK for Kotlin 1.0 announcement](https://developers.googleblog.com/en/announcing-adk-for-kotlin-10-building-production-ready-ai-agents-in-kotlin-android-and-beyond/); [ADK human-input workflows](https://adk.dev/graphs/human-input); [ADK LiteLLM model page](https://adk.dev/agents/models/litellm/).
- ADK issues: [LiteLLM path and llama.cpp-family servers](https://github.com/google/adk-python/issues/6482); [repeated long-running-tool resume](https://github.com/google/adk-python/issues/5349).
- [wdotool, Wayland input automation](https://github.com/cushycush/wdotool).
- Phase 2 records (in `docs/adr/` and `test_output/`): ADR 0003 (file index and window manager), 0004 (input injection), 0005 (speaker verification), 0006 (local models, VAD, recognizers and replay), the Phase 2 Comprehensive Review, the Pre-v2.0.7 Measurements and the two router recalibration reports.
