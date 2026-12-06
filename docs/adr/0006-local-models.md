# ADR 0006: Local Models for Tier-2 Router & Offline Speech (Phase 2 Steps 9 & 10)

**Date:** 2026-12-06  
**Status:** accepted (Step 9 embedding model decided; Step 10 VAD/STT sections reserved)  
**Machine:** Kubuntu 26.04.1 LTS laptop (Ryzen 9 5900HS, 38 GiB RAM, KDE Plasma 6 / Wayland)

---

## Part 1: Tier-2 Semantic Router Embedding Model (Step 9)

### Context

Vesper's Tier-2 semantic router catches natural paraphrases of safe/reversible intents (e.g., `"lower the speaker level"`, `"could you drop the sound a bit"`) without invoking the LLM. It runs on CPU through ONNX Runtime using `tokenizers` + `numpy` (no `transformers` dependency) with shared single-threaded session options (`src/vesper/ort.py`: `intra_op_num_threads=1`, `inter_op_num_threads=1`, `session.intra_op.allow_spinning="0"`) on a dedicated 1-thread executor (`embed_pool`).

Requirements (Phase 2 Guide §9):
- Utterance embedding latency `< 30 ms` at p95 on the laptop.
- No rise in idle CPU (`~0.00` extra cores).
- **Zero wrong actions** on negatives and confusable pairs on an untouched 30% held-out split after calibrating `router.accept` and `router.ask` on the 70% split.

### Calibration Dataset

`fixtures/router/utterances.yaml` (built before threshold selection; 0 verbatim duplicates with Tier-1 intent examples):
- **290 positives:** 29 Tier-2-eligible intents × 10 paraphrases each (including confusable pairs: volume vs brightness, pause vs stop, up vs down, mute vs unmute, Wi-Fi/Bluetooth on vs off).
- **75 negatives:** open questions, chat, command-word traps (e.g. `"pause for a second and think about the question"`, `"what does mute mean in music theory"`), and destructive/entity phrases (`"shut down the entire computer immediately"`, `"close this application window right away"`).
- Deterministic stratified split: **70% calibration (255 utterances: 203 pos, 52 neg)** / **30% held-out (110 utterances: 87 pos, 23 neg)**.

### Model Comparison (Measured on Laptop via `scripts/calibrate_router.py`)

| Model (ONNX int8 quantized) | Licence | Size | Pooling / Prefix | Load | Index (199 ex) | Embed p50 / p95 | Idle CPU | Calibrated `accept` / `ask` (70% split) | Held-out Direct OK | Held-out **Wrong Actions** | Held-out Ask Pos / Neg | Held-out Neg Fallthrough |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `Xenova/all-MiniLM-L6-v2` | Apache-2.0 | 23.0 MB | mean / none | 117 ms | 348 ms | 2.15 / 2.87 ms | 0.0000 cores | 0.84 / 0.59 | 8/87 (9.2%) | **0** | 63 / 2 (of 23) | 21/23 (91.3%) |
| **`Xenova/bge-small-en-v1.5`** | **MIT** | **34.0 MB** | **CLS / none** | **167 ms** | **656 ms** | **3.85 / 4.64 ms** | **0.0000 cores** | **0.89 / 0.79** | **21/87 (24.1%)** | **0** | **54 / 0 (of 23)** | **23/23 (100.0%)** |
| `Xenova/multilingual-e5-small` | MIT | 118.3 MB | mean / `query: ` + `passage: ` | 850 ms | 687 ms | 4.62 / 5.90 ms | 0.0000 cores | 0.85 / 0.73 | 7/87 (8.0%) | 1 | 75 / 22 (of 23) | 0/23 (0.0%) |

### Decision

Adopt **`Xenova/bge-small-en-v1.5`** (`onnx/model_quantized.onnx`, MIT licence, **CLS pooling**, **no query/passage prefix**, 384-dim L2-normalized vectors) with calibrated thresholds:
- `router.accept = 0.89` (with `min_margin = 0.05`)
- `router.ask = 0.79`
- `router.embed_model = "models/embed/bge-small-en-v1.5"`

### Consequences

- **Zero wrong actions** on the untouched 30% held-out split (`0/110`), with **100% (23/23)** of held-out negatives falling cleanly through to the agent without triggering false `"did you mean?"` prompts.
- **86.2% (75/87)** of unseen paraphrases either execute directly (`24.1%`) or surface the exact target in the top-3 `select` prompt (`62.1%`), with `13.8%` safely falling through to the LLM agent.
- **4.64 ms p95** embedding latency (6.5× below the 30 ms budget) and **0.0000 cores** idle CPU overhead.
- Intent example embeddings are cached in SQLite (`intent_embeddings` table, keyed by `(model_id, text_hash)`) so daemon restarts avoid re-embedding unchanged examples.

---

## Part 2: Local VAD, Closed-Grammar Recognizer & Offline Speech (Step 10)

**Status:** provisional (Part A built & benchmarked on laptop; Part B recorded-WAV calibration & replay spike pending on dev PC where `fixtures/audio/` resides; `[features].local_stt` remains `false`).

### Verified Python 3.13 Wheels & Models (Laptop)

| Component | Package / Version | Model / Artefact | Size | Laptop Timing (Ryzen 9 5900HS) |
| --- | --- | --- | ---: | --- |
| VAD (Candidate A) | `onnxruntime==1.31.1` (`ort_options()`) | `models/vad/silero_vad.onnx` | 2.2 MB | **0.283 ms p50 / 0.331 ms p95** per 80 ms frame |
| VAD (Candidate B) | `webrtcvad-wheels` | Built-in WebRTC VAD (4 × 20 ms) | — | **0.009 ms p50 / 0.014 ms p95** per 80 ms frame |
| Closed-grammar STT | `vosk==0.3.45` | `models/vosk-model-small-en-in-0.4` | ~36 MB | Load **262 ms**, grammar init **3.6 ms** (800 phrases, **3.02 ms** rebuild), 3 s decode **53.2 ms** |
| Offline open STT | `faster-whisper==1.2.1` (`ctranslate2==4.9.2`) | `base` int8 (`models/whisper/`) | ~145 MB | Load **421 ms**, 3 s transcribe **727.0 ms** (CPU, 2 threads) |
| Combined Idle CPU | Silero + Vosk + Whisper loaded | — | — | **0.0000 cores** |

### Findings from Laptop Smoke Benchmark

- **OOV tech words in `vosk-model-small-en-in-0.4`:** Vosk's Indian-English small lexicon uses spoken number words (fixed in `build_phrases()` so numbers are emitted as words like `"ten percent"`, `"five minutes"` rather than ASCII digits) and omits several desktop tech words (`firefox`, `konsole`, `wifi`, `bluetooth`, `unmute`, `minimise`). During Part B on the dev PC, compare `vosk-model-small-en-us-0.15` (or `sherpa-onnx`) alongside `vosk-model-small-en-in-0.4` on `fixtures/audio/`.

### Pending Part B Decisions (Dev PC with `fixtures/audio/`)

- Run `make eval-audio` on the 67 recorded WAVs (`fixtures/manifest.jsonl`, including `tel-01`..`tel-08`):
  1. Choose `SileroVad` vs `WebRtcVad` and lock `hangover_ms` (300 ms start) by end-of-speech delay and clipped-word count.
  2. Choose local command model & calibrate `confidence_floor` (`0.7` start) for **≥ 90% success** and **0 wrong actions**.
  3. Record `faster-whisper` WER & latency on English and mixed Telugu-English WAVs.
  4. Run the live Sarvam **replay-vs-streaming spike** (burst vs 2–4× pacing; accept replay if `speech_end -> cloud_final` p95 is within +500 ms of Phase 1's streaming baseline, else adopt Option B early streaming) and flip `[features].local_stt = true`.
