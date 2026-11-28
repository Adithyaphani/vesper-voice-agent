# scripts/stride_check.py
"""Check that stride 2 is safe: slide the wake model across each positive clip one
frame (80 ms) at a time and report how long the score stays at or above the threshold.

    uv run python scripts/stride_check.py fixtures/audio/thomas/wake-pos --model ~/.local/share/vesper/hey_vesper.onnx
"""

import argparse
from pathlib import Path

import numpy as np
import soundfile as sf

FRAME = 1280  # 80 ms at 16 kHz
WINDOW = 25 * FRAME  # 2.0 s, the same window the daemon scores


def window_scores(predict, audio: np.ndarray, key: str) -> list[float]:
    """Score the window that ends at each frame of the clip, then keep going for one more
    window of silence so we see the score fall away. The window starts as silence and fills
    up with the clip, exactly like the daemon's ring buffer."""
    padded = np.concatenate(
        [np.zeros(WINDOW, np.int16), audio, np.zeros(WINDOW, np.int16)]
    )
    scores = []
    for end in range(WINDOW + FRAME, len(padded) + 1, FRAME):
        scores.append(float(predict(padded[end - WINDOW : end])[key]))
    return scores


def longest_run(scores: list[float], threshold: float) -> int:
    best = run = 0
    for s in scores:
        run = run + 1 if s >= threshold else 0
        best = max(best, run)
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "folder", type=Path, help="folder of positive 'hey vesper' wav clips"
    )
    ap.add_argument("--model", type=Path, required=True)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument(
        "--min-run", type=int, default=3, help="the plan asks for at least 3 frames"
    )
    ap.add_argument("--verbose", action="store_true", help="print every window's score")
    a = ap.parse_args()

    from vesper.audio.wake import (  # same loader and key as the daemon
        RESULT_KEY,
        load_model,
    )

    model = load_model(a.model)

    clips = sorted(a.folder.rglob("*.wav"))
    if not clips:
        print(f"no .wav files under {a.folder}")
        return 2

    print(f"{'clip':<44} {'peak':>5} {'run':>4}  stride-2")
    bad = []
    for clip in clips:
        audio, sr = sf.read(clip, dtype="int16")
        if sr != 16000:
            print(f"{clip.name:<44} skipped: {sr} Hz, expected 16000")
            continue
        if audio.ndim > 1:
            audio = audio[:, 0]
        scores = window_scores(model.predict, audio, RESULT_KEY)
        run, peak = longest_run(scores, a.threshold), max(scores)
        verdict = "ok" if run >= a.min_run else ("RISKY" if run >= 2 else "WILL MISS")
        if run < a.min_run:
            bad.append(clip.name)
        print(f"{clip.name:<44} {peak:5.2f} {run:4d}  {verdict}")
        if a.verbose:
            print("   ", " ".join(f"{s:.2f}" for s in scores))

    print(
        f"\n{len(clips) - len(bad)}/{len(clips)} clips have a run of at least {a.min_run} frames at >= {a.threshold}"
    )
    if bad:
        print("Below the minimum:", ", ".join(bad))
        print(
            "A run of 1 can be missed by stride 2 (WILL MISS); a run of 2 is always caught but leaves no margin (RISKY)."
        )
        print(
            "If this is common, raise wakeword.slow_ms so stride 2 engages less often, and record the finding."
        )
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
