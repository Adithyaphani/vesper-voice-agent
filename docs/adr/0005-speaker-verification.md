# ADR 0005: Local Speaker Verification

- **Status:** Provisional (**Architecture, ONNX models, latency, idle CPU, privacy storage, CLI, and dispatcher hook verified; real-voice EER & FRR @ 1% FAR pending Dev PC recordings**; `[features].speaker_verify` stays `false`)
- **Date:** 2026-12-06
- **Context:** Phase 2 Guide §12.2; Design v2.0.6 ("Risk classes" & "Security and privacy")
- **Target environment:** Laptop (Ryzen 9 5900HS, 38 GiB RAM, Kubuntu 26.04.1 LTS, Python 3.13, `onnxruntime` with `ort_options()`)

---

## Decision (Provisional)

1. **Provisional candidate model:** **`3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx`** (3D-Speaker CAM++, Apache 2.0 code & weights, 29.60 MB, 512-dim embedding), running locally via ONNX Runtime with `src/vesper/ort.py` (`ort_options()`: single thread, spinning disabled).
2. **Dispatcher hook & privacy plumbing shipped behind `[features].speaker_verify = false`:**
   - `src/vesper/audio/speaker.py` (`SpeakerVerifier`, pure-NumPy Kaldi-compatible 80-dim Fbank extractor, `0600` averaged-embedding voiceprint storage).
   - `src/vesper/handlers/dispatcher.py` calls `verify_speaker(turn)` on `risk == "destructive"` handlers **only** when `features.speaker_verify` is `true` (default `false`; zero model load and zero behaviour change when off).
   - `vesperctl voiceprint delete` (and `vesperctl voiceprint status`) in `src/vesper/clients/ctl.py`.
3. **Go / No-Go deferred until Dev PC real-voice calibration:**
   - **Go criterion:** Run `spikes/speaker_verify.py eval` on the Dev PC with ~10 enrollment clips (3–5 s each) + real held-out clips of your voice, 1–2 other speakers, and TV/media audio. Accept for optional opt-in use if **FRR @ 1% FAR ≤ 5%** on real speech; otherwise keep No-Go / refine model.
   - **Provisional threshold:** `0.55` cosine similarity (placeholder until replaced by the measured `threshold_at_target_far` from `spikes/speaker_verify.py eval`).

---

## Candidate Model Comparison

Both models were downloaded from `k2-fsa/sherpa-onnx` (`speaker-recongition-models` release) into gitignored `models/speaker/` and benchmarked via `spikes/speaker_verify.py benchmark --runs 25` on 3.0 s of 16 kHz mono PCM using `ort_options()` (`intra_op=1`, `inter_op=1`, `allow_spinning="0"`):

| Model | License (Code / Weights) | Size | Dim | Load Time | 3 s Fbank p50 | 3 s Total p50 | 3 s Total p95 | Steady-State Idle CPU | Real-Voice EER | Real-Voice FRR @ 1% FAR |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **`3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx`** (3D-Speaker CAM++) | **Apache 2.0 / Apache 2.0** | 29.60 MB | 512 | `195.1 ms` | `4.64 ms` | **`52.47 ms`** | **`93.29 ms`** | **`0.000000 cores`** | *Pending Dev PC recordings* | *Pending Dev PC recordings* |
| `wespeaker_en_voxceleb_resnet34_LM.onnx` (WeSpeaker ResNet34-LM) | Apache 2.0 / CC BY 4.0 (VoxCeleb) | 26.53 MB | 256 | `37.7 ms` | `8.13 ms` | `139.04 ms` | `172.35 ms` | **`0.000000 cores`** | *Pending Dev PC recordings* | *Pending Dev PC recordings* |

### Why CAM++ Is the Leading Candidate
- **2.6× faster** (`52.5 ms` p50 vs `139.0 ms` p50 for 3 s audio), keeping verification well under 100 ms on destructive turns.
- **Unambiguous Apache 2.0** license for both toolkit and pre-trained weights (whereas WeSpeaker VoxCeleb weights inherit CC BY 4.0).
- **Zero idle CPU** (`0.000000 cores` measured over 5 s post-warmup) under `ort_options()`.
- Both models remain available for side-by-side EER comparison on the Dev PC recordings via `spikes/speaker_verify.py eval`.

---

## Biometric Privacy & Security Properties

- **Minimal storage:** `SpeakerVerifier.enroll()` averages and L2-normalizes the enrollment embeddings and writes **only** `{embedding, model_name, num_clips}` atomically to `~/.local/state/vesper/voiceprint.npz` with strict **`0600`** file permissions (readable/writable only by the owning user). Raw enrollment audio is never stored by the verifier.
- **Local-only, zero logging:** Embeddings and `Turn.audio_pcm` (`repr=False`) never leave the machine and are never logged. Only `{turn_id, ok, score, reason}` is logged when verification runs.
- **User deletion:** `vesperctl voiceprint delete` immediately removes the local voiceprint file (works even when `vesperd` is stopped).
- **Fail-closed on voice turns when enabled:** If `features.speaker_verify = true` and a voice turn attempts a destructive handler with no enrolled voiceprint, missing audio, or audio shorter than `speaker.min_audio_s` (1.0 s), the dispatcher refuses with `"speaker not verified"` before opening confirmation.

---

## Explicit Security Limitation (Anti-Spoofing)

**A recording of your voice played back over a speaker is NOT stopped by this verification check.** Speaker embeddings measure vocal-tract similarity, not liveness or replay artifacts. This check is designed solely to reduce accidental destructive actions triggered by TV/video audio or another person in the room, and **never replaces explicit destructive confirmation**.

---

## Dev PC Follow-Up Command

Once back at the Dev PC with enrollment + test + other-speaker/TV recordings (16 kHz mono 16-bit WAVs):

```bash
.venv/bin/python spikes/speaker_verify.py eval \
  --model models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx \
  --enroll-dir /path/to/enroll_10_clips \
  --pos-dir /path/to/self_test_clips \
  --neg-dir /path/to/other_speakers_and_tv_clips
```

Update the EER / FRR @ 1% FAR columns, chosen threshold, and final Go/No-Go verdict above using the output.
