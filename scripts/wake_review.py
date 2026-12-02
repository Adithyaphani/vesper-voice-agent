"""Weekly wake-word review: summarize wake.jsonl outcomes, false wakes, and near-miss clips.

uv run python scripts/wake_review.py
uv run python scripts/wake_review.py --log-dir ~/.local/state/vesper/wake --limit 20
"""

import argparse
import json
from collections import Counter
from pathlib import Path

from vesper.config import load_config


def format_review(log_dir: Path, limit: int = 20) -> str:
    jsonl = log_dir / "wake.jsonl"
    records: list[dict] = []
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                records.append(json.loads(line))

    near_misses = (
        sorted((log_dir / "near_miss").glob("*.wav"), reverse=True)
        if (log_dir / "near_miss").exists()
        else []
    )

    lines = [f"Wake log directory: {log_dir}"]
    if not records:
        lines.append("No wake events logged yet.")
    else:
        counts = Counter(r.get("outcome", "unknown") for r in records)
        lines.append(f"Total wakes: {len(records)}")
        for outcome, count in sorted(counts.items()):
            lines.append(f"  {outcome:<12} {count}")

        suspects = [r for r in records if r.get("outcome") in ("empty", "timeout")]
        suspects.sort(key=lambda r: float(r.get("score", 0.0)), reverse=True)
        if suspects:
            lines.append(
                f"\nProbable false wakes (empty/timeout, showing top {min(limit, len(suspects))}):"
            )
            for r in suspects[:limit]:
                lines.append(
                    f"  score={float(r.get('score', 0.0)):.3f}  "
                    f"outcome={r.get('outcome', '-'):<8}  "
                    f"ts={r.get('ts', '-')}  "
                    f"clip={r.get('clip') or '-'}"
                )

    lines.append(
        f"\nNear-miss clips: {len(near_misses)}"
        + (f" (newest {min(limit, len(near_misses))})" if near_misses else "")
    )
    for clip in near_misses[:limit]:
        lines.append(f"  {clip.relative_to(log_dir)}")
    return "\n".join(lines)


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Review Vesper wake-word logs and clips")
    ap.add_argument("--log-dir", type=Path, default=cfg.wakeword.log_dir)
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()
    print(format_review(args.log_dir.expanduser(), limit=args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
