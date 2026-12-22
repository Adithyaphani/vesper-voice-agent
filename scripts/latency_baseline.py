"""Compute stage-duration latency baselines from Vesper's trace.jsonl.

Measurement protocol
--------------------
1. Restart ``vesperd.service`` so the daemon starts with a clean state:
       systemctl --user restart vesperd.service
2. Record the window start timestamp (ISO 8601) to pass to ``--since``:
       START=$(date --iso-8601=seconds)
3. Warm the local model with 2 throwaway turns (``--warmup 2``, tagged
   ``source="eval"`` so they are automatically excluded from the baseline).
4. Record at least 30 typed turns and 20 voice turns using the fixed prompt list:
   - No-tool: ``"say hello"``
   - Tool:    ``"what time is it"``, ``"what is 17 plus 25"``
   Typed turns can be driven directly with:
       uv run python scripts/latency_baseline.py --typed 30 --since "$START"
   Voice turns are spoken live via wake word ("hey vesper") or PTT.
5. Re-run the report after finishing voice turns:
       uv run python scripts/latency_baseline.py --since "$START"
6. Run once on the dev PC now; repeat the same protocol on the laptop later.

Usage examples
--------------
    uv run python scripts/latency_baseline.py
    uv run python scripts/latency_baseline.py --since 2026-12-03T18:30:00+05:30
    uv run python scripts/latency_baseline.py --typed 30 --warmup 2 --since 2026-12-03T18:30:00+05:30
    uv run python scripts/latency_baseline.py --trace ~/.local/state/vesper/trace.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import websockets

from vesper.config import load_config

FIXED_PROMPTS = [
    "say hello",
    "what time is it",
    "what is 17 plus 25",
]

VOICE_SOURCES = frozenset({"wake", "ptt"})

VOICE_STAGES = (
    "cue",
    "ws_open",
    "stt_finalize",
    "handoff",
)
AGENT_STAGES = (
    "ttft",
    "stream",
    "wrap_up",
    "agent_total",
    "agent_total_raw",
    "prompt_wait_ms",
)
ROUTER_STAGES = (
    "route",
    "handler",
    "total",
)
HUMAN_VOICE_STAGES = (
    "wait_to_speak",
    "speech_len",
)
HUMAN_ASK_STAGES = ("reply_wait",)

INFO_STAGES = frozenset({"wait_to_speak", "speech_len", "reply_wait", "prompt_wait_ms"})


def parse_iso_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def load_records(path: Path, since: str | None = None) -> list[dict[str, Any]]:
    """Load trace.jsonl rows, optionally keeping only rows with ts >= since."""
    cutoff = parse_iso_ts(since) if since else None
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            ts_raw = row.get("ts")
            if cutoff is not None:
                if not isinstance(ts_raw, str):
                    continue
                if parse_iso_ts(ts_raw) < cutoff:
                    continue
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            marks = {
                k: v
                for k, v in row.items()
                if k not in ("turn_id", "ts", "meta") and isinstance(v, (int, float))
            }
            records.append(
                {
                    "turn_id": row.get("turn_id", ""),
                    "ts": ts_raw,
                    "meta": meta,
                    "marks": marks,
                }
            )
    return records


def filter_records(
    records: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], Counter[str]]:
    """Default filter: keep only outcome == 'answer' and source != 'eval'."""
    kept: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    for rec in records:
        meta = rec["meta"]
        if not meta:
            excluded["legacy_untagged"] += 1
            continue
        source = meta.get("source")
        outcome = meta.get("outcome")
        if source == "eval":
            excluded["eval"] += 1
            continue
        if outcome != "answer":
            excluded[str(outcome or "unknown")] += 1
            continue
        kept.append(rec)
    return kept, excluded


def _diff(marks: dict[str, int | float], end: str, start: str) -> int | float | None:
    if end in marks and start in marks:
        return marks[end] - marks[start]
    return None


def compute_durations(record: dict[str, Any]) -> dict[str, int | float | None]:
    """Compute stage-to-stage durations (ms) from a single trace record."""
    m = record["marks"]
    meta = record["meta"]
    source = meta.get("source")
    asked = bool(meta.get("asked", False))

    out: dict[str, int | float | None] = {}
    if source in VOICE_SOURCES:
        out["cue"] = _diff(m, "cue_end", "wake")
        out["ws_open"] = (
            _diff(m, "ws_open", "cue_end")
            if "cue_end" in m
            else _diff(m, "ws_open", "wake")
        )
        out["stt_finalize"] = _diff(m, "final_transcript", "speech_end")
        out["handoff"] = _diff(m, "agent_start", "final_transcript")
        out["wait_to_speak"] = _diff(m, "speech_start", "ws_open")
        out["speech_len"] = _diff(m, "speech_end", "speech_start")

    reply_wait: int | float | None = None
    if asked:
        if "await_total_ms" in m:
            reply_wait = m["await_total_ms"]
        else:
            reply_wait = _diff(m, "await_end", "await_start")
        out["reply_wait"] = reply_wait

    ttft_end: int | float | None = None
    if "first_token" in m and "agent_start" in m:
        ttft_end = m["first_token"]
    elif "answer" in m and "agent_start" in m:
        ttft_end = m["answer"]

    prompt_wait: int | float = 0
    if "prompt_wait_ms" in meta:
        prompt_wait = max(0, int(meta["prompt_wait_ms"] or 0))
    elif asked and reply_wait is not None:
        prompt_wait = max(0, reply_wait)

    if ttft_end is not None:
        raw_ttft = ttft_end - m["agent_start"]
        if prompt_wait > 0 and not (
            asked and "await_end" in m and ttft_end < m["await_end"]
        ):
            out["ttft"] = max(0, raw_ttft - prompt_wait)
        else:
            out["ttft"] = raw_ttft
    else:
        out["ttft"] = None

    out["stream"] = _diff(m, "answer", "first_token")
    out["wrap_up"] = _diff(m, "turn_end", "answer")

    raw_agent = _diff(m, "turn_end", "agent_start")
    if raw_agent is not None:
        out["agent_total_raw"] = raw_agent
        if "prompt_wait_ms" in meta:
            pw = max(0, int(meta["prompt_wait_ms"] or 0))
            if pw > 0:
                out["prompt_wait_ms"] = pw
            wait = pw
        else:
            wait = reply_wait if (asked and reply_wait is not None) else 0
            if wait > 0:
                out["prompt_wait_ms"] = wait
        out["agent_total"] = max(0, raw_agent - wait)
    else:
        out["agent_total"] = None
        out["agent_total_raw"] = None

    if "route_start" in m or "tool_start" in m:
        out["route"] = _diff(m, "route_end", "route_start")
        out["handler"] = _diff(m, "tool_end", "tool_start")
        out["total"] = _diff(m, "turn_end", "route_start")

    return out


def summarize_series(values: Sequence[int | float]) -> dict[str, float]:
    vals = sorted(values)
    n = len(vals)
    p95_idx = max(0, math.ceil(0.95 * n) - 1)
    return {
        "n": n,
        "p50": float(statistics.median(vals)),
        "p95": float(vals[p95_idx]),
        "max": float(vals[-1]),
    }


def summarize_group(
    records: Sequence[dict[str, Any]], stages: Sequence[str]
) -> dict[str, dict[str, float]]:
    buckets: dict[str, list[int | float]] = {s: [] for s in stages}
    for rec in records:
        d = compute_durations(rec)
        for s in stages:
            val = d.get(s)
            if val is not None:
                buckets[s].append(val)
    return {s: summarize_series(buckets[s]) for s in stages if buckets[s]}


def slowest_turns(
    records: Sequence[dict[str, Any]], limit: int = 5
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rec in records:
        d = compute_durations(rec)
        total = d.get("agent_total")
        if total is None:
            continue
        meta = rec["meta"]
        rows.append(
            {
                "turn_id": rec["turn_id"],
                "source": meta.get("source", "unknown"),
                "tools": list(meta.get("tools") or []),
                "asked": bool(meta.get("asked", False)),
                "agent_total": total,
            }
        )
    rows.sort(key=lambda r: r["agent_total"], reverse=True)
    return rows[:limit]


def _format_table(
    title: str,
    stats: dict[str, dict[str, float]],
    stage_order: Sequence[str],
    turn_count: int,
) -> str:
    lines = [f"### {title} (turns={turn_count})"]
    if not stats:
        lines.append("_No matching turns._")
        return "\n".join(lines)
    lines.extend(
        [
            "| Stage | n | p50 (ms) | p95 (ms) | max (ms) |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for stage in stage_order:
        if stage not in stats:
            continue
        row = stats[stage]
        label = f"`{stage}` (info)" if stage in INFO_STAGES else f"`{stage}`"
        lines.append(
            f"| {label} | {int(row['n'])} | {row['p50']:.0f} | {row['p95']:.0f} | {row['max']:.0f} |"
        )
    return "\n".join(lines)


def _format_slowest(rows: Sequence[dict[str, Any]]) -> str:
    lines = ["### 5 Slowest Turns (by `agent_total`)"]
    if not rows:
        lines.append("_No matching turns._")
        return "\n".join(lines)
    lines.extend(
        [
            "| turn_id | source | tools | asked | agent_total (ms) |",
            "| --- | --- | --- | --- | ---: |",
        ]
    )
    for r in rows:
        tools_str = ", ".join(r["tools"]) if r["tools"] else "-"
        asked_str = "yes" if r["asked"] else "no"
        lines.append(
            f"| `{r['turn_id']}` | `{r['source']}` | {tools_str} | {asked_str} | {r['agent_total']:.0f} |"
        )
    return "\n".join(lines)


def render_report(
    records: Sequence[dict[str, Any]],
    *,
    since: str | None = None,
    path: Path | None = None,
) -> str:
    kept, excluded = filter_records(records)
    voice = [r for r in kept if r["meta"].get("source") in VOICE_SOURCES]
    typed = [r for r in kept if r["meta"].get("source") == "typed"]
    asked = [r for r in kept if r["meta"].get("asked")]
    non_asked = [r for r in kept if not r["meta"].get("asked")]
    router_turns = [r for r in kept if (r["meta"].get("route_tier") or 0) > 0]
    tool_turns = [r for r in non_asked if r["meta"].get("tools")]
    no_tool_turns = [r for r in non_asked if not r["meta"].get("tools")]

    header = ["## Latency Baseline"]
    meta_bits = [f"included={len(kept)}", f"total_read={len(records)}"]
    if since:
        meta_bits.append(f"since={since}")
    if path is not None:
        meta_bits.append(f"trace={path}")
    if excluded:
        exc_str = ", ".join(f"{k}={v}" for k, v in sorted(excluded.items()))
        meta_bits.append(f"excluded({exc_str})")
    header.append(" · ".join(meta_bits))

    voice_order = (*VOICE_STAGES, *AGENT_STAGES, *HUMAN_VOICE_STAGES)
    ask_order = (*AGENT_STAGES, *HUMAN_ASK_STAGES)

    sections = [
        "\n".join(header),
        _format_table(
            "Voice Turns (`wake`/`ptt`)",
            summarize_group(voice, voice_order),
            voice_order,
            len(voice),
        ),
        _format_table(
            "Typed Turns (`typed`)",
            summarize_group(typed, AGENT_STAGES),
            AGENT_STAGES,
            len(typed),
        ),
        _format_table(
            "Tool Turns (non-asked)",
            summarize_group(tool_turns, AGENT_STAGES),
            AGENT_STAGES,
            len(tool_turns),
        ),
        _format_table(
            "No-Tool Turns (non-asked)",
            summarize_group(no_tool_turns, AGENT_STAGES),
            AGENT_STAGES,
            len(no_tool_turns),
        ),
        _format_table(
            "Asked Turns (`asked=true`, `reply_wait` removed from `agent_total`)",
            summarize_group(asked, ask_order),
            ask_order,
            len(asked),
        ),
        _format_table(
            "Router Turns (tier 1/2, no LLM)",
            summarize_group(router_turns, ROUTER_STAGES),
            ROUTER_STAGES,
            len(router_turns),
        ),
        _format_slowest(slowest_turns(kept, limit=5)),
    ]
    return "\n\n".join(sections)


async def run_typed_turns(count: int, *, warmup: int = 0) -> None:
    cfg = load_config()
    token = Path(cfg.api.token_file).read_text(encoding="utf-8").strip()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    async with websockets.connect(url) as ws:
        await ws.recv()  # initial state snapshot
        for i in range(warmup):
            prompt = FIXED_PROMPTS[i % len(FIXED_PROMPTS)]
            await ws.send(
                json.dumps(
                    {
                        "type": "submit_text",
                        "data": {"text": prompt, "source": "eval"},
                    }
                )
            )
            while True:
                ev = json.loads(await ws.recv())
                if ev["type"] == "state_changed" and ev["data"].get("state") == "IDLE":
                    break
            print(f"[warmup {i + 1}/{warmup}] done: {prompt!r}")
        for i in range(count):
            prompt = FIXED_PROMPTS[i % len(FIXED_PROMPTS)]
            await ws.send(json.dumps({"type": "submit_text", "data": {"text": prompt}}))
            while True:
                ev = json.loads(await ws.recv())
                if ev["type"] == "state_changed" and ev["data"].get("state") == "IDLE":
                    break
            print(f"[{i + 1}/{count}] done: {prompt!r}")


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
        "--since",
        default=None,
        help="ISO 8601 timestamp; include only turns at or after this time",
    )
    ap.add_argument(
        "--typed",
        type=int,
        default=0,
        help="run N typed turns from the fixed prompt list before summarizing",
    )
    ap.add_argument(
        "--warmup",
        type=int,
        default=2,
        help="throwaway warmup turns (tagged eval) to run before --typed (default: 2)",
    )
    args = ap.parse_args()
    if args.typed > 0:
        asyncio.run(run_typed_turns(args.typed, warmup=max(0, args.warmup)))
    trace_path = args.trace.expanduser()
    if not trace_path.exists():
        print(f"No trace file found at {trace_path}")
        return 1
    records = load_records(trace_path, since=args.since)
    print(render_report(records, since=args.since, path=trace_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
