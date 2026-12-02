# Phase 1 — v2 Latency & Idle CPU Baseline

**Date:** 2026-12-02  
**Machine:** Dev PC — Garuda Linux (Arch-based), AMD Ryzen 9 7900X (12C/24T), NVIDIA RTX 4070 Ti Super, 64 GB DDR5-6000  
**Services:** `llama-server.service` + `vesperd.service` (`systemd --user`)  
**Model & Flags:**  
`llama-server -hf unsloth/Qwen3.5-9B-GGUF:Q4_K_M --jinja -c 131072 -ngl 99 -fa on -ctk q8_0 -ctv q8_0 --host 127.0.0.1 --port 8080` (`temperature = 0.2`)  
**Wake Model:** `models/wakeword/hey_vesper.onnx` (`threshold = 0.5`, `debounce_s = 2.0`, ONNX `intra_op_num_threads = 1`, `inter_op_num_threads = 1`, `session.intra_op.allow_spinning = "0"`)  
**STT:** Sarvam realtime (`saaras:v4`, `mode="translate"`, `silence_duration_ms=500`, 5 s ping)

*(Note: All figures below were measured on the Garuda dev PC. Re-measure model latency and wake `predict` timings on the Kubuntu laptop when deploying there.)*

---

## 1. Per-Stage Turn Latency (`trace.jsonl`, 67 turns)

Timestamps are milliseconds elapsed from turn start (`t0 = wake` for voice/PTT turns; `t0 = agent_start` for typed turns).

| Stage | n | p50 (ms) | p95 (ms) | Notes |
| --- | ---: | ---: | ---: | --- |
| `wake` | 8 | 0 | 0 | Voice + PTT turns (5 wake, 3 PTT) |
| `cue_end` | 5 | 285 | 286 | 250 ms chime + ~35 ms PipeWire playback overhead |
| `ws_open` | 8 | 343 | 373 | ~58 ms to establish Sarvam WebSocket after cue |
| `speech_start` | 8 | 2359 | 8111 | User speaking start (`vad.speech_start`) |
| `speech_end` | 8 | 4038 | 8985 | Includes Sarvam 500 ms silence window (`vad.speech_end`) |
| `final_transcript` | 8 | 4146 | 9094 | ~108 ms after `speech_end` |
| `agent_start` | 67 | 0 | 4159 | 0 ms for typed turns; ~4.1 s from wake for voice turns |
| `first_token` | 61 | 1259 | 16780 | Includes 1 tool round-trip on tool turns |
| `answer` | 28 | 1404 | 7653 | Full answer ready (post-Step-13 turns) |
| `turn_end` | 67 | 1414 | 17187 | Back to `IDLE` (p95 includes `AWAITING_REPLY` waits) |

### Comparison with Phase 0 Probes

| Metric | Phase 0 Probe | Phase 1 v2 Baseline | Delta / Reading |
| --- | --- | --- | --- |
| Sarvam `speech_end` → `final_transcript` | p50 63 ms, p95 105 ms | ~108 ms (`4038 → 4146 ms`) | Consistent with Phase 0 (within ~45 ms) |
| Local model p50 latency | 1326 ms (single raw call) | `first_token` p50 **1259 ms**, `answer` p50 **1404 ms** (full agent loop + tools) | Matches Phase 0 despite full LangChain agent + SQLite checkpointer |
| Popup wake-to-visible (D6 Option B) | Target `< 150 ms` | **11 ms** first wake, **2 ms** subsequent wakes | 13×–75× faster than target |
| Wake `predict()` latency (quiet) | p50 36.7 ms, p95 69.7 ms (default ONNX) | p50 **22.6 ms**, p95 **42.9 ms**, live `avg_ms` **15.4 ms** | **2.3× faster** after ONNX `SessionOptions` fix |

---

## 2. Idle CPU & Under-Load Behavior

### ONNX Runtime Wake-Word Fix (Benchmark, 80 frames at 80 ms cadence)

| Configuration | `predict` p50 | `predict` p95 | `predict` max | Avg CPU Cores | OS Threads |
| --- | ---: | ---: | ---: | ---: | ---: |
| Default ONNX (`sess_options=None`) | 51.9 ms | 84.2 ms | 125.4 ms | **13.93** (~20 cores under systemd) | 94 |
| **`intra=1, inter=1, allow_spinning=0`** | **22.6 ms** | **42.9 ms** | **60.6 ms** | **0.21** (~0.3 cores under systemd) | **25** |

### Live `vesperd.service` Under CPU Stress & Concurrent LLM Generation

From `journalctl --user -u vesperd.service` across 5+ minutes of live turns and CPU stress:

```text
wake stats: avg_ms=16.3 stride=1 scored=1053 skipped=0
wake stats: avg_ms=15.4 stride=1 scored=1616 skipped=0
wake stats: avg_ms=15.4 stride=1 scored=2083 skipped=0
wake stats: avg_ms=15.5 stride=1 scored=2833 skipped=0
wake stats: avg_ms=15.5 stride=1 scored=3583 skipped=0
wake stats: avg_ms=15.4 stride=1 scored=3978 skipped=0
```

- **Zero skipped frames (`skipped=0`)** across 3,978 scored windows; `avg_ms` stayed steady at **15.4–16.3 ms** (`stride=1`), leaving wide headroom under the 80 ms frame period and 65 ms `slow_ms` threshold.
- Adaptive stride-2 switching and skip-to-newest are additionally verified by `test_wake_consumer_switches_to_stride_2_under_slow_predict` in `tests/test_session.py`.
