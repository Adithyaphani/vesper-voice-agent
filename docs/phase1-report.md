# Phase 1 Report — Platform & Gate G1 Sign-Off

**Date:** 2026-12-03  
**Branch:** `2.0`  
**Target Design / Plan:** v2.0.4  
**Test Suite Status:** `make lint` clean (96 files), `make test` **124 passed, 1 skipped, 0 warnings** + `eval-mechanics` **6/6 pass**

---

## 1. G1 Gate Checklist

- [x] **Fault injection (Step 12):** All 13 faults end in `IDLE` with a working next turn — 13/13 automated in `tests/test_faults.py` (`make test`), plus real-process systemd `SIGKILL` checks on `llama-server.service` and `vesperd.service` recorded in [docs/fault-injection.md](fault-injection.md).
- [x] **Agent & HITL evals (Step 7 + G1 split):** 12 unit tests in `tests/test_langchain_backend.py`, 13 eval-hook tests in `tests/test_eval_agent_backend.py`, and 8 runner tests in `tests/test_eval_runner.py` pass. Eval cases are split into deterministic `mechanics` (6 scripted cases, **6/6 pass** via `make eval-mechanics` and `make test`, no server required) and repeated `behaviour` cases (`make eval-agent` against `llama-server`: `hitl-ask-when-missing-01` **10/10**, `agent-multi-01` **10/10**, 0 forbidden actions, `hitl-no-ask-when-inferable-01` skipped until Phase 2 time parser & preference store).
- [x] **Clarifying questions via `ask_user`:** `probes/ask_consistency.py` jumped from 2/360 baseline to **80/80** (`ask_rule_as_is`) and **76/80 (95%)** (`as_is` after placing `ASK_RULE` last in `SYSTEM_PROMPT`) with **0/40** false asks.
- [x] **End-to-end wake sequence (Steps 5, 6, 8):** Verified live — `"hey vesper"` → 250 ms chime (`cue_end` ~285 ms) → queue drain → Sarvam STT (`ws_open` ~343 ms) → agent → drain → `IDLE`; false wakes time out at 8 s and return to `IDLE`. Hands-free spoken replies during `AWAITING_REPLY` (15 s timeout, no wake word) also work live.
- [x] **Load handling (Steps 5, 9, 13):** Dedicated 1-thread executor, skip-to-newest, and automatic stride-2 verified in `tests/test_session.py`; live `vesperd.service` under CPU stress held `avg_ms = 15.4–16.3 ms`, `stride = 1`, `skipped = 0` across 3,978 windows.
- [x] **Wake-word logging (Step 11):** Off-audio-path `WakeLogger` writes `wake.jsonl`, 16 kHz mono WAV wake clips, and rate-limited near-miss clips with rolling retention (`keep = 300`); `scripts/wake_review.py` summarizes outcomes and probable false wakes.
- [x] **Systemd & first clients (Steps 9, 10):** `vesperctl setup` installs pinned `llama-server` (`b12864` Vulkan/CPU or `--from-local` symlink), wake assets, and systemd user units; `vesperd.service` + `llama-server.service` run with working KWallet keyring (`sarvam`) and PipeWire mic; `vesperctl tail`, `vesper-tui`, and PySide6 tray + popup (`spikes/popup.py`) all track state and survive daemon restarts.
- [x] **Latency baseline & idle CPU (Step 13):** Recorded in [docs/latency-baseline.md](latency-baseline.md) (dev PC: Garuda Linux, Ryzen 9 7900X, RTX 4070 Ti Super).
- [x] **Decision D6 recorded:** [docs/adr/0002-popup.md](adr/0002-popup.md) locks in **Option B** (frameless PySide6 Qt window + KWin Window Rule, shared process with `QSystemTrayIcon`; 2–11 ms wake-to-visible).
- [x] **Protocol schema exported:** [docs/protocol.schema.json](protocol.schema.json) committed (`PROTOCOL_VERSION = 1`).
- [x] **Phase 1 report written:** This document.

---

## 2. Surprises, Root Causes & Fixes Found in Phase 1

1. **ONNX Runtime 20-core idle CPU spin:** Under `systemd --user`, default ONNX Runtime inside `livekit-wakeword` spawned 94 threads and consumed ~14–20 CPU cores continuously while idle. Passing `SessionOptions(intra_op_num_threads=1, inter_op_num_threads=1, session.intra_op.allow_spinning="0")` in `src/vesper/audio/wake.py` cut idle CPU by **66×** (`13.93 → 0.21` cores) and cut `predict()` latency by **2.3×** (`51.9 → 22.6 ms` benchmark, **15.4 ms** live) with bit-identical scores.
2. **Qwen3.5-9B plain-text questions & prompt placement sensitivity (Finding 11):** Without an explicit rule, Qwen3.5 called `ask_user` only 2/360 times. Adding `ASK_RULE` as the **final bullet** of `SYSTEM_PROMPT` raised compliance to 76/80 (95%) with 0/40 over-asks (placing it in the middle of the prompt dropped compliance to 42/80 — strong recency sensitivity).
3. **Empty `answer` after HITL resume (Finding 12):** After `ask_user` → `respond` → `set_reminder`, Qwen3.5 returned `AIMessage(content="")` with `finish_reason="stop"` 4/5 times. Fixed in `LangChainBackend._stream()` by falling back to the last successful tool result so an empty `answer` never reaches the user.
4. **Re-asking on timeout recovery:** With `ASK_RULE` active, a single `resume(tid, None)` occasionally caused the model to call `ask_user` again. Adding `"Do not call ask_user again."` to `TIMEOUT_NOTE` made single-pass restart recovery clean.
5. **WebSocket garbage-command wedge (Step 12):** Sending invalid JSON or an unknown command over `/ws` previously raised `ValidationError` outside the per-message loop in `src/vesper/api.py`, cancelling `sender` without replying. Fixed to catch `ValidationError` per message and queue a recoverable `invalid_command` error event.
6. **Naming & onboarding portability:** Standardized on `vesper` (`src/vesper/`, `vesperctl`, `vesperd.service`, `~/.config/vesper/`, keyring `"vesper"`), and added `vesperctl setup` (`src/vesper/setup.py`) so the Garuda PC (`--from-local`) and Kubuntu laptop (pinned `b12864` Vulkan download) share one portable `%h/.local/share/vesper/bin/llama-server` path.

---

## 3. Changed Values & Open Notes Carried into Phase 2

| Setting / Item | Value | Notes |
| --- | --- | --- |
| `llm.temperature` | `0.2` | Confirmed in Step 7; reverted temporary `0.1` experiment |
| `wakeword.slow_ms` / `fast_ms` | `65.0` / `50.0` | Plenty of margin on dev PC (`avg_ms = 15.4 ms`); re-verify on Kubuntu laptop |
| `wakeword.threshold` / `debounce_s` | `0.5` / `2.0` | Track W note: `"hey jasper"` triggers (omitted from initial negative list); defer fine-tuning until real logs accumulate |
| `"morning"` reminder default | Intentionally unset | Agent asks for exact clock time; user profile / long-term memory will store personal defaults later |
| Laptop measurements | Deferred | Re-run `latency_baseline.py` and idle CPU check once deployed on Kubuntu 26.04 laptop (`uv sync && uv run vesperctl setup`) |
| `docs/setup.md` | Deferred | Add distro package list + 3-line KWin Window Rule when setting up the laptop |

---

## 4. What Phase 2 Takes from Here

- **Protocol & EventBus (`vesper.protocol`, `vesper.bus`):** Deterministic router tiers and handlers will emit `route_decision`, `candidates`, `confirm_request`, and `action_done` on the same event stream.
- **Supervisor & Session (`vesper.supervisor`, `vesper.session`):** The router plugs in ahead of `LangChainBackend` (Tier 1 exact → Tier 2 semantic → Tier 3 agent) while keeping the same timeout, drain, and `IDLE` guarantees.
- **Agent & Eval Harness (`vesper.agent`, `vesper.eval`):** Ready to swap Phase 1 test tools for the unified handler registry (`agent_visible` handlers), add Phase 2/3 eval cases (~50 total), and measure Tier 1 end-of-speech latency against this Phase 1 baseline (`< 500 ms` target vs. ~1.4 s LLM p50).
