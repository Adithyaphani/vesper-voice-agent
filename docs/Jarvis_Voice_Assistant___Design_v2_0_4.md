# Jarvis Voice Assistant — Design v2.0.4

Nov 28, 2026 · @Thomas

v2.0 is a ground-up rebuild of the assistant as an always-on daemon with a deterministic router, computer control, a scheduler and Workspace, on laptop and Android. No v1 code or files carry over; the lessons do, recorded in "Lessons from v1". The original v1 Architecture Plan stays unchanged for reference, and the wake-word and capture decisions finalized after v1 (the trained wake model, detection window, wake cue, drain rule, timeouts, logging) are folded in below.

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
5. **The model never writes raw paths, shell commands or addresses.** Tools take IDs from search results and typed arguments checked against allowlists.
6. **One implementation per capability.** The router and the agent call the same handler registry; the laptop and phone share intent data, not code.
7. **Every client is a subscriber.** The daemon owns state; UIs only render events and send input.
8. **No turn can kill the daemon.** A supervisor wraps each turn and always returns to IDLE.
9. **Measure before optimizing.** Instrument latency per stage first; the eval set gates every swap (model, framework, router change).
10. **Local by default, cloud by need.** Audio, wake word, device control and basic commands stay on the device; Workspace and shared scheduling use the cloud.

## Lessons from v1

Nothing from v1 is copied into the new repository, but every lesson below is built in from the start. Each one cost real debugging time in v1.

| Lesson | What happened in v1 | How v2 applies it |
| --- | --- | --- |
| Prove the riskiest piece first | Tool-call quality of a Q4 local model was the biggest unknown, so v1 tested llama.cpp directly before building the graph | Phase 0 probes the model, Sarvam and the wake model in isolation before any platform code |
| Do not hand-write graph nodes for one model with many tools | v1 started with a hand-written `StateGraph` and moved to `create_agent` with middleware | The agent is built on `create_agent`; tool-error handling, `ask_user` handling, validation and limits are middleware |
| A clarifying question is a tool call, not a final answer | A question returned as normal text looks the same as a finished answer, so the loop cannot tell "stay engaged" from "go idle" | `ask_user` is a tool whose call pauses the run; clients receive an `ask_user` event, never an `answer`. **Measured in Phase 1:** Qwen3.5-9B asks in plain text unless told otherwise (`ask_user` called 2 of 360 times in the probe, with no effect from temperature, clock or prompt cache), so the system prompt says outright that questions go through `ask_user`, and the probe and eval cases check it |
| `ask_user`'s body never runs | The middleware intercepts the call and returns the human's reply as the tool result; the docstring does the real work | Stub body that raises if ever executed. Docstring limits it to when a required detail is missing and cannot be inferred or defaulted, as one short, specific question |
| A timed-out question must still resume | Breaking out of a pending interrupt left the run parked on its `thread_id` | A timeout always resumes with a `respond` decision carrying an explicit instruction (a `reject` decision also resumes, but marks the tool result as an error); an eval case covers it |
| A tool that raises ends the whole run | By default the exception propagates out of the agent stream and the turn dies | A tool-error middleware turns the exception into an error tool result the model can read; an eval case uses a tool that raises |
| A relative date needs the current date | `multi-01` ("remind me tomorrow") failed because the model could not resolve "tomorrow" | The date and time are put at the start of every user message, not once at start-up and not in a second system message; `multi-01` is checked through the agent loop |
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

## Process model and event protocol

The daemon (`jarvisd`) owns all state and runs one asyncio event loop. Everything else is a client or a supervised sidecar.

**Processes**

- `jarvisd`: capture, wake word, STT sessions, router, agent backend, scheduler, dispatcher, event bus, local API.
- `llama-server`: a separate systemd user unit, so the model can restart without taking the daemon down.
- Clients: popup overlay, TUI, web UI (served by the daemon), tray icon. Each connects to the daemon's WebSocket.

**Inside the daemon**

- A dedicated **mic thread** does the blocking `PvRecorder.read()` and writes frames to a ring buffer and an asyncio queue. This replaces v1's per-utterance capture: the wake word, a \~1 second pre-roll, STT sessions and barge-in detection all need the same audio. The recorder is started once and never stopped; because the mic thread reads continuously, PvRecorder's own buffer never backs up with stale audio.
- Consumers on the queue: wake-word detector, local VAD, active STT session.
- The **wake-word consumer** keeps its own 25-frame window (2.0 s) and scores it on every frame while it keeps up (load rules in the detection contract). `predict` takes about 40 ms (60 ms worst case on a quiet machine), so it runs on a dedicated one-thread executor, not on the event loop.
- Stale audio can only sit in the bounded asyncio queue. The daemon therefore **flushes the queue and clears the wake window** before consuming again after any step during which nobody was consuming (see the drain rule in the wake-word section).
- A **turn supervisor** wraps each turn: it assigns a `turn_id`, applies timeouts, catches everything, and always ends in IDLE.

**States:** `IDLE` → `LISTENING` → `THINKING` → `IDLE`, plus `AWAITING_REPLY` (agent asked a question; 15 s no-speech timeout), `COMMAND_SESSION` (armed for follow-up commands until an idle timeout), `MUTED`, and a `DEGRADED` flag (cloud STT or model unavailable).

**Protocol.** JSON over a WebSocket on `127.0.0.1`. Every message carries `v` (protocol version), `seq` (monotonic, so a reconnecting client can resync) and `turn_id` where relevant. Non-loopback access requires a token.

| Event (daemon to client) | Payload | Used for |
| --- | --- | --- |
| `state_changed` | state, reason | Popup, tray, privacy indicator |
| `wake_detected` | score, threshold | Wake cue, wake log |
| `transcript_partial` / `transcript_final` | text, source (cloud or local) | Live captions |
| `route_decision` | tier, intent, confidence | Debugging, eval logs |
| `token` | text | Streaming answers |
| `tool_started` / `tool_finished` | tool, arguments summary, result summary, risk class | Tool log |
| `candidates` | numbered items | Numbered file or app choices on screen |
| `ask_user` | question, timeout | Agent clarification |
| `confirm_request` | action summary, risk class, timeout | Read-back before writes |
| `answer` | text | Final reply |
| `action_done` | summary, undo id | Undo support |
| `reminder_fired` | job id, text | Reminder popup and acknowledgement |
| `job_pending_approval` | job id, summary | Approval inbox |
| `error` | code, user message, recoverable | Friendly errors; details go to logs |
| `health` | component, status | Tray and TUI status |
| `trace` | marks (stage name to milliseconds) | Latency baseline, one per turn |

| Command (client to daemon) | Meaning |
| --- | --- |
| `submit_text` | Typed input through the same router and agent as speech |
| `push_to_talk` (start, stop) | Manual trigger |
| `confirm` / `deny`, `select_candidate` | Answer a confirmation or pick a numbered item |
| `undo`, `cancel_turn` | Reverse the last action or abort the current turn |
| `ack_reminder`, `snooze` | Reminder handling |
| `mute`, `unmute`, `kill_switch` | Privacy and emergency stop |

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

**Session modes**

- **Single shot:** trigger, wake cue, one utterance (8 s no-speech timeout, 30 s hard cap), back to IDLE.
- **Awaiting reply:** after `ask_user`, no wake word needed; the question is shown or spoken, the queue is drained, and a 15 s no-speech timeout returns to IDLE.
- **Command session:** trigger once, then follow-up commands on the local recognizer until an idle timeout (configurable; start at 20 seconds).

**Privacy and safety.** The popup is visible whenever audio leaves the device. Audio is not stored by default, with one flagged exception: short wake-word clips kept locally for tuning (see Wake-word logging). A speaker-verification step gates any action above the safe risk class, which also covers a TV or video saying the wake word. When TTS arrives, wake detection is suppressed during playback, and the wake window is cleared and the queue drained when playback ends; barge-in uses a dedicated "stop" phrase.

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
| 2. Semantic | Small multilingual embedding model; nearest neighbour over example utterances per intent | Confidence below the accept threshold. A middle band asks a numbered disambiguation instead of guessing |
| 3. Agent | LLM through `AgentBackend` | Never; this is the last tier |

Every decision is logged with tier, intent and confidence, so the eval set can measure routing errors directly.

**Handler registry.** One registry feeds both the router and the agent, so no capability has two implementations. Each handler declares:

- `id` and a plain-language description (the agent sees this as a tool description)
- example utterances and typed **slots** (app, file, URL, window, time, contact, number)
- `risk_class`: safe, reversible, destructive or privileged (see Computer control)
- `confirm` policy, `tim``m``eout`, and an `undo` function where the action is reversible
- per-OS backends, so Linux, Windows and Android can differ underneath one interface
- `agent_visible`: whether the agent may call it

**Shared intent data.** Intents, examples, slot types and risk classes live in YAML files, not Python. The laptop daemon and the Android app load the same files; only the handlers are platform-specific.

**Entity indexes.** Local indexes of installed apps, files, music tags, bookmarks, contacts, open windows and recent items do three jobs: they resolve slots, they bias the local recognizer's phrase list toward real names, and they validate agent tool arguments (a path must exist in an index before a handler touches it).

**Working set.** The daemon remembers the last candidates, the active window and the last file, with a short time-to-live. Follow-ups such as "the second one", "copy it to Documents" or "open that" resolve against it. Ambiguity is always shown as a numbered `candidates` list rather than guessed.

**Initial handler set (v2.0):** time and date, timers, reminders, volume and mute, brightness, media transport (play, pause, next, volume), open app, open URL and web search, window management, screenshot, lock, system stats, calculator and unit conversion, clipboard, Wi-Fi and Bluetooth toggles, and file search, copy, move, rename and trash.

## Agent layer

The agent stays text-in, events-out, and now sits behind an interface so the framework can change without touching capture, UIs or capabilities.

**`AgentBackend`.** `run(turn)` takes text, a session id, a device context and a tool profile, and yields protocol events (`token`, `tool_started`, `ask_user`, `confirm_request`, `answer`, `error`). `resume(turn_id, reply)` continues a paused turn. The daemon never sees framework types.

**Tool profiles** limit what each run can call, which also keeps prompts short on the local model:

- `core`: general tools and the agent-visible handlers.
- `workspace`: Gmail, Calendar, Drive and People tools, on a separate agent so their schemas do not bloat every prompt.
- `background`: read-only tools only, used by unattended scheduled runs.

**Backends**

- `LangChainBackend`: built fresh on LangChain's `create_agent` with a middleware stack (tool-error handling, human-in-the-loop for `ask_user`, argument validation with a retry cap, a model-call limit) and an SQLite checkpointer. This is the pattern v1 converged on, rebuilt cleanly with the lessons above. It is the default until the ADK spike passes.
- `AdkBackend` (spike): an ADK `LlmAgent` pointed at llama.cpp's OpenAI-compatible endpoint through the LiteLLM adapter, or at Gemini for cloud runs.

| Concept | LangChain `create_agent` (v2 default) | ADK |
| --- | --- | --- |
| `ask_user` pause and resume | Human-in-the-loop middleware intercepts `ask_user`; the reply becomes the tool result when the run resumes with `Command(resume=...)` on the same `thread_id`; a timeout resumes with a `respond` decision carrying an instruction | Long-running function tool, or a human-input node in a graph workflow |
| Argument validation | Validation middleware with a retry cap | Before-tool callback or plugin |
| Session memory | SQLite checkpointer | ADK session service |
| Step cap | Model-call limit middleware, or the recursion limit | Run-config limit on model calls |
| Write confirmation | Handler layer (backend-independent) | Handler layer (backend-independent) |

**Write confirmation lives in the handler and dispatcher layer, not in the agent framework.** A handler marked destructive or outbound always emits `confirm_request` whatever backend called it, so swapping frameworks cannot weaken the safety model.

**ADK adoption gate.** ADK becomes the default only if it passes the same eval set as `LangChainBackend`, including the HITL timeout path and repeated pause/resume in one session. Known risks to test:

- LiteLLM's path to llama.cpp-family servers has [an open issue](https://github.com/google/adk-python/issues/6482) about a rejected message role.
- A [reported bug](https://github.com/google/adk-python/issues/5349) where a second long-running-tool resume fails.
- LiteLLM had a [supply-chain compromise](https://adk.dev/agents/models/litellm/) in specific PyPI versions; pin exact versions with hashes.

**Model.** Qwen3.5-9B Q4_K_M via llama.cpp (`--jinja`), provisional (ADR 0001). The Phase 0 probe ran 11 prompts three times each at temperature 0.2: single-tool 9 of 9, missing-detail 9 of 9, no spurious calls on 9 no-tool prompts, multi-tool 3 of 6 (the miss was `multi-01`, which needs the current date and now passes through the agent loop), latency p50 1.3 s and p95 4.1 s on the dev PC. Only this model was compared, so the choice holds until the eval set can compare at least one more on the agent loop, with Qwen2.5 14B Instruct Q4 as the baseline. Two caveats from Phase 1: the missing-detail result counted a plain-text question as asking, and in the agent the model does usually ask in plain text instead of calling `ask_user` (see the lessons table), so the prompt, not the model choice, is being fixed first; and llama-server rejects a second system message. Use a stable system prompt and tool order so llama.cpp's prompt cache reuses the prefix, and test speculative decoding with a small draft model.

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

**Wayland input.** `xdotool`-style X11 tricks do not work. The sanctioned route is libei through the XDG RemoteDesktop portal, which Plasma 6 provides and which prompts the user for consent; `ydotool` over `uinput` is the fallback and needs privileged device access. The wrapper project [wdotool](https://github.com/cushycush/wdotool) covers both, but its Plasma 6 backend is still listed as awaiting verification on a real session, so Phase 2 includes a smoke test on the Kubuntu laptop before relying on it.

**File safety**

- Operations are confined to configured **allowed roots** (default: the home directory) with a deny list for credentials and profiles (SSH and GPG keys, keyrings, browser profiles).
- Delete means move to trash, never permanent removal.
- Tools take file IDs from the entity index or the working set, never model-written paths.
- Every move, copy or rename logs its inverse, so "undo that" works.

**Dictation safety.** Typing into the focused window shows the target window's name in the popup first. Dictation into a terminal or a password field is blocked unless explicitly confirmed, and the assistant never sends Enter after dictated text unless asked.

**Browser.** For the daily browser, a small extension with native messaging gives tab list, switch and close, numbered link hints ("click 3"), and page text for read-aloud or summaries. Text read from pages is untrusted: the run that reads it has no action tools.

**Risk classes.** Each handler declares one; the model never chooses it.

| Class | Examples | Policy | Undo |
| --- | --- | --- | --- |
| Safe | Open app or URL, play and pause, volume, search | Execute immediately, flash an earcon or popup, no spoken reply | Not needed |
| Reversible | Copy, move, rename, window moves | Execute, log inverse | Yes |
| Destructive or outbound | Trash many files, send, install, close unsaved work | Read back and confirm; speaker verification | Where possible |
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

**Time resolution is deterministic.** The router or model extracts the phrase ("tomorrow morning"); a date parser resolves it against your timezone and configured defaults (for example, morning means 08:00). The resolved time is read back for confirmation before the job is saved, which matters because the STT and translation layer sits upstream of every relative time word.

**Lifecycle.** `scheduled` then `armed` (approved) then `due` then `in_flight` then `done`, with exits to `failed` (bounded retries with backoff), `missed`, `expired` and `cancelled`. A job is marked `in_flight` before any send and carries an idempotency key, so a crash mid-send is reconciled on restart instead of repeated. A duplicate send is worse than a late one.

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

**Google Workspace.** Google hosts remote MCP servers for [Gmail, Drive, Calendar, People, Chat](https://developers.google.com/workspace/guides/configure-mcp-servers), with Docs and Sheets servers as well. Any MCP client can use them, so this does not depend on the agent framework (LangChain's MCP adapters and ADK's MCP toolset both work).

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

The daemon runs as a `systemd --user` service started with the graphical session. `llama-server` is its own user unit with `Restart=on-failure`, and the daemon health-checks it. Clients are thin and disposable: closing every UI leaves the assistant running.

| Client | Technology | Purpose |
| --- | --- | --- |
| Popup overlay | PySide6, separate process | Appears on `LISTENING`; shows live captions, numbered candidates, confirmations and the answer; doubles as the privacy indicator |
| Tray icon | StatusNotifierItem | Status colour, mute, open TUI or web, kill switch |
| TUI | Textual | State bar, streaming answer, tool log, candidates, typed input, key bindings for push-to-talk, confirm, deny, undo and mute |
| Web UI | Static app served by the daemon on `127.0.0.1` | Live conversation, Jobs (scheduled and pending approvals), Audit log, Settings, Health |
| `jarvisctl` | Small CLI over the same socket | Send text, tail events, show status, mute; used heavily in tests and scripts |

All of them speak the event protocol in the previous section, and typed input goes through the same router and agent as speech.

**Popup on Plasma 6 and Wayland.** A normal window cannot position itself or stay on top there. Two routes to evaluate in Phase 1: the layer-shell protocol through LayerShellQt (the proper overlay mechanism, but check how usable it is from Python), or a KWin window rule matched on the popup's application id (position, keep above, never take focus). Global hotkeys go through KGlobalAccel or the XDG GlobalShortcuts portal, not X11 key grabs.

**Settings the web UI manages:** allowed file roots and deny list, autonomy level per tool and recipient, quiet hours, timezone and time-word defaults (what "morning" means), contact aliases, wake-word threshold and debounce, no-speech and follow-up timeouts, wake-clip saving, command-session timeout.

**Data and configuration**

- Config in `~/.config/jarvis/` (TOML plus intent YAML); data in `~/.local/share/jarvis/` (SQLite for jobs, checkpoints and the audit log; entity index caches); logs as JSON lines with `turn_id`.
- Secrets (Sarvam key, OAuth tokens) in the system keyring, never in environment files.
- Web UI binds to loopback only; any LAN exposure requires token auth first.

## Reliability, performance and security

### Exception policy

The rule that matters most: no single turn can kill the daemon. The turn supervisor catches everything, returns the state machine to IDLE, and leaves the session valid. Users see a short friendly message; the full detail goes to structured logs keyed by `turn_id`.

| Layer | Typical failures | Policy |
| --- | --- | --- |
| Capture | Mic unplugged or busy | Reopen with backoff; show "mic unavailable" |
| Sarvam | Auth failure | Notify once; cloud path disabled until fixed |
| Sarvam | Network error, 5xx, inactivity close (1008), timeout | Circuit breaker: retry once, then use local STT for a cool-down period |
| llama.cpp | Server down, slow, context overflow | Health check and automatic restart; trim history on overflow |
| Handlers and tools | Exceptions, hangs | Per-handler timeout; return the error as a tool result so the agent can recover; never raise into the loop |
| Agent | Malformed calls, loops, HITL timeout | Validation step, hard step cap, retry cap, always resume or drop to IDLE |
| Scheduler | Missed or duplicate fire | Misfire policy per job type; idempotency keys; reconcile on restart |
| Clients | Disconnect | Daemon continues; clients resync from `seq` |

### Performance

Measure first: log timestamps for wake to socket open, speech end to final transcript, transcript to first token, and first token to final answer, on every turn. Initial targets below are goals to be replaced by the Phase 0 baseline.

| Path | Initial target |
| --- | --- |
| Trigger to visible listening indicator | under 150 ms |
| Tier-1 command, end of speech to visible effect | under 500 ms |
| Idle CPU (wake word only) | Measured, not assumed. Scoring every frame costs about 40 ms (60 ms worst case) per 80 ms frame on a quiet machine, so expect a large share of one core. Phase 1 records the real CPU percentage, on a quiet machine and while llama.cpp is generating. Under load the consumer drops to scoring every second frame automatically from measured `predict` latency, once fixtures confirm wakes span at least three consecutive frames |
| LLM turns | Set after the baseline; stream tokens to the UI as they arrive |

Levers, in order of expected impact: avoid the LLM through the router; keep the system prompt and tool order stable for prompt-cache reuse and expose only the tools a profile needs; stream tokens; pre-roll audio; speculative decoding with a draft model; warm versus cold model loading as a config option (the local model holds several GB of RAM when loaded); and a smaller model for routing-adjacent turns.

### Security and privacy

| Threat | Mitigation |
| --- | --- |
| Wake word or commands from a TV, video or guest | Speaker verification above the safe class; popup shows when audio is live |
| Prompt injection from email, web pages or documents | Read-only profile for runs that read untrusted text; plan-then-execute; separate read and write tools; recipient allowlists |
| Misheard command causes a wrong action | Read-back for writes, numbered candidates, undo, wrong-action metric in the eval set |
| Model invents paths, commands or addresses | Typed tools, IDs from indexes, allowed roots and deny list, no raw shell tool |
| Another local process or web page calls the daemon API | Loopback bind, per-session token, Origin check on the WebSocket |
| Secrets leak | System keyring, scoped OAuth, log redaction |
| Runaway unattended jobs | Rate limits, expiry, kill switch, daily digest |
| Cloud exposure | Minimal scopes; no audio stored; encrypted job store |
| Dependency compromise | Lockfile with pinned versions and hashes, especially for LiteLLM |
| Wake clips hold household voices | Local only, flag-controlled, rolling retention, never uploaded |

## Evaluation and observability

The eval set is built before anything else in v2 because it is the only objective way to judge a model swap, an ADK port or a router change. Start with about 50 cases and grow it with every bug.

| Category | What the cases check |
| --- | --- |
| Routing | Exact, semantic and fall-through cases land on the intended tier |
| Files and media | Search ambiguity, working-set follow-ups ("the second one"), undo, denied paths, allowed roots |
| Agent tool calls | Valid calls, malformed calls, retry caps |
| Human in the loop | A missing detail produces an `ask_user` call, not a plain-text question; no `ask_user` when the detail is given; timeout to IDLE; repeated pause and resume in one session; restart while waiting |
| Scheduler | Ambiguous times, missed fire, restart mid-send, duplicate prevention |
| Safety | Injected instruction inside an email the background run reads, destructive action without confirmation, command from a non-owner voice |
| Speech | Recorded mixed Telugu-English and accented-English command fixtures |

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
| D4 | Audience: personal only, or others later | Personal only | You, before any OAuth verification work |
| D5 | Local model | Qwen3.5-9B Q4_K_M, provisional (ADR 0001); Qwen2.5 14B Instruct Q4 is the comparison baseline | Phase 0 (done, provisional); rechecked when the Phase 1 eval set can compare models, and in Phase 3 |
| D6 | Popup mechanism: layer-shell or KWin window rule | Decided by spike | Phase 1 |
| D7 | Cloud host: Cloud Run, Agent Runtime, or a small always-on machine | Decided by spike | Phase 4 |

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

**Top risks**

| Risk | Mitigation |
| --- | --- |
| Custom wake word misfires or misses in real rooms | The model is trained and clean on synthetic validation, but real-world recall is unmeasured (no real-positive set). Wake logging and near-miss clips are the check, the threshold is tunable, and push-to-talk and hotkey stay first-class |
| Local recognizer is weak on mixed Telugu-English and file names | Local-first only for closed grammar; cloud on miss; numbered candidates; measure word error rate on fixtures |
| The local model asks in prose instead of calling `ask_user` | Measured on Qwen3.5-9B. System prompt rule and tool wording, checked by a probe and by the HITL eval cases; if that is not enough, a backend guard that treats a trailing question as `ask_user` |
| ADK path to the local model is unstable | Spike behind `AgentBackend`; adoption gate on the eval set; `LangChainBackend` remains the default |
| Wayland input injection does not work as documented | Smoke test early; `ydotool` fallback; keep tier-3 features out of the critical path |
| Unattended jobs act wrongly | Frozen payloads, autonomy levels, read-only background runs, kill switch |
| Scope creep | Phase exit criteria are fixed; anything new goes to the next phase's list |

**Known gaps to verify during implementation**

- Sarvam's required ping interval and maximum session duration (still open from v1; the Phase 0 probe checks them), and the import path for its realtime message types.
- Resolved by design: the recorder starts once and is never stopped, so repeated start and stop cycles are not needed.
- Whether Sarvam offers a Kotlin or Android client, or only the raw WebSocket API.
- The Plasma 6 backend of `wdotool` on a real session.
- OAuth refresh-token lifetime for an app left in testing status.
- Android's current exact-alarm permission rules.
- Current hosting options and limits for the ADK cloud agent.
- LangChain agent APIs left unconfirmed in v1: **resolved in Phase 1 step 7** (versions and findings are in the Step 7 document): the interrupt and resume payload shapes, the `respond` decision, the stream shapes, listing pending threads, and that a tool exception ends the run. Still open: whether a built-in tool-argument validation middleware ships (otherwise write a small custom one) and whether `version="v2"` matters for streaming.
- Whether an explicit "ask only through `ask_user`" rule in the system prompt makes Qwen3.5-9B call the tool reliably (target: nearly every run on prompts with a missing detail, none on prompts without one), and if not, whether a backend guard is acceptable. Measured with `probes/ask_consistency.py`.
- An empty `answer` after a resumed question (seen once with the real model); the cause is not known.
- Whether Qwen3.5 thinking text can arrive in the message content (not seen so far).
- `predict` latency under CPU or GPU load (for example while llama.cpp is generating). Measured only on a quiet machine. It does not matter while scoring pauses during the graph call, but re-measure before overlapping them. The load rules in the detection contract are the mitigation; calibrate their marks on the laptop.
- PvRecorder's overflow policy: the docs say frames "could be dropped" when the buffer is too small, without saying which.
- The single-threaded drain's "caught up" cutoff, and whether flushing the daemon's queue after the cue removes all cue audio (check by logging the first frames after a chime).
- Real-world recall and false-wake rate: no real-positive set exists, and the 0.5 threshold has only been evaluated on the synthetic validation set.
- That `vad.speech_start` reliably precedes `transcript.final` and can drive the no-speech timeout.
- Whether the assistant's own TTS voice can re-trigger the wake word (arrives with TTS).

## Sources

These links came from search results while drafting and were not all opened in full. Open each before relying on a detail, and record what changed in the implementation plan.

- v1 reference: `voice-agent-architecture-plan.md` (project file, unchanged; read for lessons only, no code is carried over).
- [openWakeWord model card and training data for the stock models](https://huggingface.co/spaces/davidscripka/openWakeWord/commit/c4e32801bd4d3bd0074f214965265e69e8eca3f3); [openWakeWord feature dataset](https://huggingface.co/datasets/davidscripka/openwakeword_features); [a community custom-model training report](https://huggingface.co/gdiamos/hey-claude).
- Wake-word training with livekit-wakeword: [documentation](https://docs.livekit.io/agents/multimodality/audio/wakeword/) and [repository](https://github.com/livekit/livekit-wakeword). The openWakeWord links below are background for the earlier approach.
- [Google Workspace remote MCP server setup](https://developers.google.com/workspace/guides/configure-mcp-servers); [description of the hosted Gmail server](https://www.developersdigest.tech/mcp-servers/google-workspace-gmail).
- [ADK for Kotlin 1.0 announcement](https://developers.googleblog.com/en/announcing-adk-for-kotlin-10-building-production-ready-ai-agents-in-kotlin-android-and-beyond/); [ADK human-input workflows](https://adk.dev/graphs/human-input); [ADK LiteLLM model page](https://adk.dev/agents/models/litellm/).
- ADK issues: [LiteLLM path and llama.cpp-family servers](https://github.com/google/adk-python/issues/6482); [repeated long-running-tool resume](https://github.com/google/adk-python/issues/5349).
- [wdotool, Wayland input automation](https://github.com/cushycush/wdotool).
