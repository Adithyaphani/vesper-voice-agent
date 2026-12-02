# Phase 1 Step 12 — Fault-Injection Checklist

Every fault must leave `vesperd` in `IDLE`, emit an appropriate `error` event (where applicable), and allow the next turn to succeed.

## Automated Fault-Injection Suite (`tests/test_faults.py`)

Run with: `uv run pytest tests/test_faults.py -v`

| # | Fault | Automated Test | Result |
| --- | --- | --- | --- |
| 1 | `llama-server` dies mid-answer | `test_fault_llama_server_dies_mid_stream` | **PASS** (2026-12-02) |
| 2 | Network lost during STT session | `test_fault_network_lost_during_stt_opens_breaker` | **PASS** (2026-12-02) |
| 3 | Mic `read()` fails | `test_fault_mic_read_fails_retries_with_backoff` | **PASS** (2026-12-02) |
| 4 | Tool raises | `test_fault_tool_raises_returns_error_result_and_finishes` | **PASS** (2026-12-02) |
| 5 | `ask_user` unanswered | `test_fault_ask_user_unanswered_resumes_and_clears_thread` | **PASS** (2026-12-02) |
| 6 | Daemon restarts while question pending | `test_fault_daemon_restarts_while_question_pending` | **PASS** (2026-12-02) |
| 7 | False wake (nobody speaks) | `test_fault_false_wake_times_out_drains_and_recovers` | **PASS** (2026-12-02) |
| 8 | Client disconnects mid-turn | `test_fault_client_disconnect_daemon_continues_and_since_resyncs` | **PASS** (2026-12-02) |
| 9 | Wake while busy | `test_fault_wake_while_busy_is_ignored` | **PASS** (2026-12-02) |
| 10 | Two triggers at once (PTT + wake) | `test_fault_simultaneous_ptt_and_wake_creates_one_session` | **PASS** (2026-12-02) |
| 11 | Slow client (never reads) | `test_fault_slow_client_is_dropped_without_blocking_daemon` | **PASS** (2026-12-02) |
| 12 | Garbage command over `/ws` | `test_fault_garbage_commands_rejected_daemon_unaffected` | **PASS** (2026-12-02) |
| 13 | Model returns plain-text tool call | `test_fault_model_returns_plain_text_tool_call_no_hang` | **PASS** (2026-12-02) |

## Real-Process Manual Fault Checks (systemd on Garuda PC)

| Fault | How to Inject | Date | Result | Notes |
| --- | --- | --- | --- | --- |
| `llama-server` killed mid-turn | `systemctl --user kill -s KILL llama-server.service` during a turn, wait for auto-restart, run next turn | 2026-12-02 | **PASS** | Turn `dc422bb78e14` emitted `error (model_unavailable, recoverable=true)` and returned to `IDLE` in 1207 ms; after systemd auto-restart (`health: llm ok`), next turn (`ce023c15ce25`) succeeded |
| `vesperd` killed in `AWAITING_REPLY` | Start `"Remind me to call Ravi"`, wait for `ask_user`, run `systemctl --user kill -s KILL vesperd.service`, inspect `vesperctl logs` for recovery | 2026-12-02 | **PASS** | `vesperd.service` auto-restarted in 2 s (`RestartSec=2`), resumed parked thread `ce023c15ce25` on startup, and `vesperctl tail` printed `disconnected (closed)` cleanly |
| False wake (silence) | Say `"hey vesper"` and stay silent 8 s | 2026-12-02 | **PASS** | Verified in Steps 8, 9, 11 (`no_speech` → drain → `IDLE`) |
| Client disconnects / daemon restart | Restart `vesperd` while `vesper-tui` is open; kill `vesperctl tail` mid-stream | 2026-12-02 | **PASS** | Verified in Steps 8 & 10 (`disconnected, retrying` → `IDLE`, daemon unaffected) |
