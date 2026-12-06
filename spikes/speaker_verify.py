"""Step 12.2 spike: benchmark ONNX speaker-embedding models and compute EER/FRR on recordings.

Usage:
  # Latency, idle CPU, and synthetic sanity benchmark (no mic required):
  .venv/bin/python spikes/speaker_verify.py benchmark

  # Real-voice EER & FRR @ 1% FAR evaluation (run on dev PC with recorded WAVs):
  .venv/bin/python spikes/speaker_verify.py eval \\
      --model models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx \\
      --enroll-dir /path/to/enroll_10_clips \\
      --pos-dir /path/to/self_test_clips \\
      --neg-dir /path/to/other_speakers_and_tv_clips
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

from vesper.audio.speaker import DEFAULT_SAMPLE_RATE, SpeakerVerifier, extract_fbank


def _read_wav_pcm16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        if wf.getframerate() != DEFAULT_SAMPLE_RATE:
            raise ValueError(f"{path}: expected 16000 Hz, got {wf.getframerate()}")
        if wf.getsampwidth() != 2:
            raise ValueError(f"{path}: expected 16-bit PCM")
        raw = wf.readframes(wf.getnframes())
        arr = np.frombuffer(raw, dtype=np.int16)
        if wf.getnchannels() > 1:
            arr = arr.reshape(-1, wf.getnchannels()).mean(axis=1).astype(np.int16)
        return arr


def _synth_voice(
    f0: float,
    formants: tuple[float, float, float],
    dur_s: float = 3.0,
    seed: int = 0,
    noise: float = 0.02,
) -> np.ndarray:
    """Synthetic harmonic+formant signal for smoke-testing model stability (NOT real EER)."""
    rng = np.random.default_rng(seed)
    t = (
        np.arange(int(dur_s * DEFAULT_SAMPLE_RATE), dtype=np.float32)
        / DEFAULT_SAMPLE_RATE
    )
    # Pitch vibrato + syllable envelope
    env = 0.5 + 0.5 * np.sin(2.0 * np.pi * 3.5 * t + rng.uniform(0, 2 * np.pi))
    f0_t = f0 * (1.0 + 0.03 * np.sin(2.0 * np.pi * 4.0 * t))
    phase = 2.0 * np.pi * np.cumsum(f0_t) / DEFAULT_SAMPLE_RATE
    sig = np.zeros_like(t)
    for k in range(1, 18):
        fk = k * f0
        gain = sum(np.exp(-0.5 * ((fk - fm) / (0.18 * fm)) ** 2) for fm in formants)
        sig += (gain / k) * np.sin(k * phase + rng.uniform(0, 2 * np.pi))
    sig = sig * env + rng.normal(0.0, noise, size=t.shape).astype(np.float32)
    sig = sig / max(float(np.max(np.abs(sig))), 1e-6) * 0.7
    return (sig * 32767.0).astype(np.int16)


def compute_eer_and_frr(
    pos_scores: list[float], neg_scores: list[float], target_far: float = 0.01
) -> dict:
    """Compute Equal Error Rate (EER) and FRR at target FAR (default 1%)."""
    if not pos_scores or not neg_scores:
        raise ValueError("both pos_scores and neg_scores must be non-empty")
    pos = np.asarray(pos_scores, dtype=np.float64)
    neg = np.asarray(neg_scores, dtype=np.float64)
    thresholds = np.unique(np.concatenate([pos, neg, [-1.0, 1.0]]))
    best_diff = 2.0
    eer = 1.0
    eer_thr = 0.0
    for thr in thresholds:
        far = float(np.mean(neg >= thr))
        frr = float(np.mean(pos < thr))
        diff = abs(far - frr)
        if diff < best_diff:
            best_diff = diff
            eer = 0.5 * (far + frr)
            eer_thr = float(thr)

    # Smallest threshold where FAR <= target_far
    valid = [t for t in thresholds if float(np.mean(neg >= t)) <= target_far]
    far_thr = float(min(valid)) if valid else 1.0
    frr_at_far = float(np.mean(pos < far_thr))
    actual_far = float(np.mean(neg >= far_thr))
    return {
        "eer": round(eer, 4),
        "eer_threshold": round(eer_thr, 4),
        "target_far": target_far,
        "actual_far": round(actual_far, 4),
        "frr_at_target_far": round(frr_at_far, 4),
        "threshold_at_target_far": round(far_thr, 4),
        "pos_min": round(float(pos.min()), 4),
        "pos_median": round(float(np.median(pos)), 4),
        "neg_max": round(float(neg.max()), 4),
        "neg_median": round(float(np.median(neg)), 4),
    }


def _benchmark_one(model_path: Path, runs: int = 25, idle_s: float = 5.0) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        vp = Path(tmp) / "voiceprint.npz"
        t0 = time.perf_counter()
        verifier = SpeakerVerifier(model_path, vp)
        load_ms = (time.perf_counter() - t0) * 1000.0

        clip_3s = _synth_voice(125.0, (500.0, 1500.0, 2600.0), dur_s=3.0, seed=1)
        # Warmup
        _ = verifier.embed(clip_3s)

        fbank_times: list[float] = []
        total_times: list[float] = []
        for _ in range(runs):
            tf0 = time.perf_counter()
            _ = extract_fbank(
                clip_3s,
                normalize_samples=verifier.normalize_samples,
                apply_cmn=True,
            )
            fbank_times.append((time.perf_counter() - tf0) * 1000.0)

            te0 = time.perf_counter()
            _ = verifier.embed(clip_3s)
            total_times.append((time.perf_counter() - te0) * 1000.0)

        # Idle CPU check after warmup (ensures ort_options spinning=0 holds)
        c0 = os.times()
        w0 = time.perf_counter()
        time.sleep(idle_s)
        c1 = os.times()
        w1 = time.perf_counter()
        idle_cores = ((c1.user - c0.user) + (c1.system - c0.system)) / max(
            w1 - w0, 1e-6
        )

        # Sanity separability on synthetic voices (NOT real-voice EER)
        enroll_clips = [
            _synth_voice(125.0, (500.0, 1500.0, 2600.0), dur_s=3.0, seed=10 + i)
            for i in range(10)
        ]
        verifier.enroll(enroll_clips)
        same_score = verifier.verify_pcm(
            _synth_voice(126.0, (505.0, 1490.0, 2590.0), dur_s=3.0, seed=99)
        ).score
        diff_score = verifier.verify_pcm(
            _synth_voice(230.0, (780.0, 2150.0, 3200.0), dur_s=3.0, seed=200)
        ).score

        return {
            "model": model_path.name,
            "size_mb": round(model_path.stat().st_size / 1e6, 2),
            "output_dim": verifier.output_dim,
            "normalize_samples": verifier.normalize_samples,
            "load_ms": round(load_ms, 1),
            "fbank_3s_p50_ms": round(float(np.percentile(fbank_times, 50)), 2),
            "embed_3s_p50_ms": round(float(np.percentile(total_times, 50)), 2),
            "embed_3s_p95_ms": round(float(np.percentile(total_times, 95)), 2),
            "idle_cpu_cores": round(idle_cores, 5),
            "synthetic_same_cosine": round(same_score, 4),
            "synthetic_diff_cosine": round(diff_score, 4),
        }


def cmd_benchmark(models_dir: Path, runs: int, idle_s: float) -> int:
    models = sorted(models_dir.glob("*.onnx"))
    if not models:
        print(f"No .onnx models found in {models_dir}")
        return 1
    results = [_benchmark_one(m, runs=runs, idle_s=idle_s) for m in models]
    print(json.dumps(results, indent=2))
    return 0


def cmd_eval(model_path: Path, enroll_dir: Path, pos_dir: Path, neg_dir: Path) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        vp = Path(tmp) / "voiceprint.npz"
        verifier = SpeakerVerifier(model_path, vp)
        enroll_wavs = sorted(enroll_dir.glob("*.wav"))
        pos_wavs = sorted(pos_dir.glob("*.wav"))
        neg_wavs = sorted(neg_dir.glob("*.wav"))
        verifier.enroll([_read_wav_pcm16(p) for p in enroll_wavs])
        pos_scores = [verifier.verify_pcm(_read_wav_pcm16(p)).score for p in pos_wavs]
        neg_scores = [verifier.verify_pcm(_read_wav_pcm16(p)).score for p in neg_wavs]
        metrics = compute_eer_and_frr(pos_scores, neg_scores, target_far=0.01)
        out = {
            "model": model_path.name,
            "n_enroll": len(enroll_wavs),
            "n_pos": len(pos_wavs),
            "n_neg": len(neg_wavs),
            **metrics,
        }
        print(json.dumps(out, indent=2))
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Speaker verification spike benchmark/eval"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("benchmark", help="Measure latency, idle CPU, and sanity check")
    b.add_argument("--models-dir", type=Path, default=Path("models/speaker"))
    b.add_argument("--runs", type=int, default=25)
    b.add_argument("--idle-s", type=float, default=5.0)

    e = sub.add_parser("eval", help="Compute EER and FRR@1%FAR on recorded WAVs")
    e.add_argument("--model", type=Path, required=True)
    e.add_argument("--enroll-dir", type=Path, required=True)
    e.add_argument("--pos-dir", type=Path, required=True)
    e.add_argument("--neg-dir", type=Path, required=True)

    a = ap.parse_args()
    if a.cmd == "benchmark":
        return cmd_benchmark(a.models_dir, a.runs, a.idle_s)
    return cmd_eval(a.model, a.enroll_dir, a.pos_dir, a.neg_dir)


if __name__ == "__main__":
    raise SystemExit(main())
