# Phase 1 — v2 Latency & Idle CPU Baseline

**Date:** 2026-12-03  
**Window:** `--since 2026-12-03T19:53:57+05:30` (38 included answer turns; 2 warmup `eval` turns excluded)  
**Machine:** Dev PC — Garuda Linux (Arch-based), AMD Ryzen 9 7900X (12C/24T), NVIDIA RTX 4070 Ti Super, 64 GB DDR5-6000  
**Services:** `llama-server.service` + `vesperd.service` (`systemd --user`)  
**Model & Flags:**  
`llama-server -hf unsloth/Qwen3.5-9B-GGUF:Q4_K_M --jinja -c 131072 -ngl 99 -fa on -ctk q8_0 -ctv q8_0 --host 127.0.0.1 --port 8080` (`temperature = 0.2`)  
**Wake Model:** `models/wakeword/hey_vesper.onnx` (`threshold = 0.5`, `debounce_s = 2.0`, ONNX `intra_op_num_threads = 1`, `inter_op_num_threads = 1`, `session.intra_op.allow_spinning = "0"`)  
**STT:** Sarvam realtime (`saaras:v4`, `mode="translate"`, `silence_duration_ms=500`, 5 s ping)

*(Note: All figures below were measured on the Garuda dev PC using the fixed prompt protocol in `scripts/latency_baseline.py`. Re-run the same protocol on the Kubuntu laptop when deploying there.)*

---

## 1. Stage-Duration Turn Baseline (`scripts/latency_baseline.py`)

All numbers are stage-to-stage **durations** in milliseconds (`outcome == "answer"`, `source != "eval"`). Human wait stages are labeled `(info)` and excluded from latency targets; on asked turns, `reply_wait` is removed from both `ttft` (when the first token arrives after resume) and `agent_total`.

### Voice Turns (`wake`/`ptt`, turns=8)

| Stage | n | p50 (ms) | p95 (ms) | max (ms) |
| --- | ---: | ---: | ---: | ---: |
| `cue` | 8 | 273 | 276 | 276 |
| `ws_open` | 8 | 75 | 1105 | 1105 |
| `stt_finalize` | 8 | 176 | 290 | 290 |
| `handoff` | 8 | 0 | 1 | 1 |
| `ttft` | 8 | 934 | 2011 | 2011 |
| `stream` | 8 | 130 | 774 | 774 |
| `wrap_up` | 8 | 0 | 0 | 0 |
| `agent_total` | 8 | 1052 | 2785 | 2785 |
| `wait_to_speak` (info) | 8 | 1632 | 2075 | 2075 |
| `speech_len` (info) | 8 | 1682 | 3049 | 3049 |

### Typed Turns (`typed`, turns=30)

| Stage | n | p50 (ms) | p95 (ms) | max (ms) |
| --- | ---: | ---: | ---: | ---: |
| `ttft` | 30 | 898 | 1306 | 1337 |
| `stream` | 30 | 116 | 128 | 135 |
| `wrap_up` | 30 | 0 | 0 | 0 |
| `agent_total` | 30 | 1014 | 1426 | 1458 |

### Tool Turns (non-asked, turns=24)

| Stage | n | p50 (ms) | p95 (ms) | max (ms) |
| --- | ---: | ---: | ---: | ---: |
| `ttft` | 24 | 1100 | 1337 | 1504 |
| `stream` | 24 | 121 | 135 | 151 |
| `wrap_up` | 24 | 0 | 0 | 0 |
| `agent_total` | 24 | 1220 | 1458 | 1634 |

### No-Tool Turns (non-asked, turns=13)

| Stage | n | p50 (ms) | p95 (ms) | max (ms) |
| --- | ---: | ---: | ---: | ---: |
| `ttft` | 13 | 455 | 908 | 908 |
| `stream` | 13 | 104 | 232 | 232 |
| `wrap_up` | 13 | 0 | 0 | 0 |
| `agent_total` | 13 | 560 | 1009 | 1009 |

### Asked Turns (`asked=true`, `reply_wait` removed, turns=1)

| Stage | n | p50 (ms) | p95 (ms) | max (ms) |
| --- | ---: | ---: | ---: | ---: |
| `ttft` | 1 | 2011 | 2011 | 2011 |
| `stream` | 1 | 774 | 774 | 774 |
| `wrap_up` | 1 | 0 | 0 | 0 |
| `agent_total` | 1 | 2785 | 2785 | 2785 |
| `reply_wait` (info) | 1 | 11395 | 11395 | 11395 |

### 5 Slowest Turns (by `agent_total`)

| turn_id | source | tools | asked | agent_total (ms) |
| --- | --- | --- | --- | ---: |
| `7b10fbc73bf9` | `wake` | - | yes | 2785 |
| `b29ec5041a7d` | `wake` | add | no | 1634 |
| `1b04ad718cb0` | `typed` | add | no | 1458 |
| `07802f53ae30` | `wake` | add | no | 1439 |
| `f3f26a73ea47` | `typed` | add | no | 1426 |

### Comparison with Phase 0 Probes & Design Targets

| Metric | Phase 0 Probe / Design Target | Phase 1 v2 Baseline | Delta / Reading |
| --- | --- | --- | --- |
| Sarvam `stt_finalize` (`speech_end` → `final_transcript`) | Phase 0: p50 63 ms, p95 105 ms | p50 **176 ms**, p95 **290 ms** | Includes Sarvam realtime finalization over live mic |
| Local model — no-tool turn (`agent_total`) | Phase 0 single raw call: 1326 ms | p50 **560 ms**, p95 **1009 ms** | `ttft` p50 **455 ms**, `stream` p50 **104 ms** |
| Local model — tool turn (`agent_total`) | — (2 LLM calls + tool execution) | p50 **1220 ms**, p95 **1458 ms** | `ttft` p50 **1100 ms**, `stream` p50 **121 ms** |
| Popup wake-to-visible (D6 Option B) | Design target: `< 150 ms` | **11 ms** first wake, **2 ms** subsequent wakes | 13×–75× faster than target |
| Wake `predict()` latency (quiet) | Phase 0 default ONNX: p50 36.7 ms, p95 69.7 ms | p50 **22.6 ms**, p95 **42.9 ms**, live `avg_ms` **15.4 ms** | **2.3× faster** after ONNX `SessionOptions` fix |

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
