"""Summarize Phase 1 trace.jsonl stage latencies and optionally run live typed turns.

uv run python scripts/latency_baseline.py
uv run python scripts/latency_baseline.py --typed 20
uv run python scripts/latency_baseline.py --trace ~/.local/state/vesper/trace.jsonl
"""

import argparse
import asyncio
import json
from pathlib import Path

import websockets

from vesper.config import load_config
from vesper.trace import summarize

STAGE_ORDER = [
    "wake",
    "cue_end",
    "ws_open",
    "speech_start",
    "speech_end",
    "final_transcript",
    "agent_start",
    "first_token",
    "answer",
    "turn_end",
]

SAMPLE_PROMPTS = [
    "What time is it?",
    "What is 17 plus 25?",
    "What is 9 plus 14?",
    "Find my budget spreadsheet",
    "Say OK.",
    "What is 100 plus 234?",
    "Search for my resume",
    "What is 8 plus 19?",
    "What time is it right now?",
    "Say hello in three words.",
]


async def run_typed_turns(count: int) -> None:
    cfg = load_config()
    token = Path(cfg.api.token_file).read_text(encoding="utf-8").strip()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    async with websockets.connect(url) as ws:
        await ws.recv()  # initial state snapshot
        for i in range(count):
            prompt = SAMPLE_PROMPTS[i % len(SAMPLE_PROMPTS)]
            await ws.send(json.dumps({"type": "submit_text", "data": {"text": prompt}}))
            while True:
                ev = json.loads(await ws.recv())
                if ev["type"] == "state_changed" and ev["data"].get("state") == "IDLE":
                    break
            print(f"[{i + 1}/{count}] done: {prompt!r}")


def format_table(stats: dict[str, dict[str, float]]) -> str:
    if not stats:
        return "No trace records found."
    ordered = [k for k in STAGE_ORDER if k in stats] + [
        k for k in sorted(stats) if k not in STAGE_ORDER
    ]
    lines = [
        "| Stage | n | p50 (ms) | p95 (ms) |",
        "| --- | ---: | ---: | ---: |",
    ]
    for stage in ordered:
        row = stats[stage]
        lines.append(
            f"| `{stage}` | {row['n']} | {row['p50']:.0f} | {row['p95']:.0f} |"
        )
    return "\n".join(lines)


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Summarize Vesper turn trace latencies")
    ap.add_argument(
        "--trace",
        type=Path,
        default=cfg.state_dir / "trace.jsonl",
        help="path to trace.jsonl",
    )
    ap.add_argument(
        "--typed",
        type=int,
        default=0,
        help="run N typed turns against the running daemon before summarizing",
    )
    args = ap.parse_args()
    if args.typed > 0:
        asyncio.run(run_typed_turns(args.typed))
    trace_path = args.trace.expanduser()
    if not trace_path.exists():
        print(f"No trace file found at {trace_path}")
        return 1
    print(format_table(summarize(str(trace_path))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
