import json
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any


class Trace:
    """Millisecond marks since the turn started. One JSON line per turn."""

    def __init__(self, turn_id: str, *, source: str = "typed"):
        self.turn_id = turn_id
        self.t0 = time.monotonic()
        self.ts = datetime.now().astimezone().isoformat(timespec="seconds")
        self.marks: dict[str, int] = {}
        self.meta: dict[str, Any] = {
            "source": source,
            "tools": [],
            "asked": False,
            "outcome": "error",
        }

    def mark(self, name: str) -> int:
        ms = round((time.monotonic() - self.t0) * 1000)
        self.marks[name] = ms
        return ms

    def dump(self, path: str = "trace.jsonl") -> None:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "turn_id": self.turn_id,
            "ts": self.ts,
            "meta": self.meta,
            **self.marks,
        }
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")


def summarize(path: str) -> dict[str, dict[str, float]]:
    """p50 and p95 per mark over a trace file."""
    series: dict[str, list[int | float]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            for key, value in row.items():
                if key not in ("turn_id", "ts", "meta") and isinstance(
                    value, (int, float)
                ):
                    series.setdefault(key, []).append(value)
    out = {}
    for key, values in series.items():
        values.sort()
        p95 = values[min(len(values) - 1, int(0.95 * len(values)))]
        out[key] = {"n": len(values), "p50": statistics.median(values), "p95": p95}
    return out
