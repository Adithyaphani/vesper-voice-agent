"""Summarize per-turn voice measurement logs (`logs/turns.jsonl`).

Usage:
    uv run python scripts/summarize_turns.py
    uv run python scripts/summarize_turns.py --path logs/turns.jsonl --since 2026-12-17T20:00:00+05:30

Prints:
- Share of turns that stayed local (`path == "local_vosk"`).
- p50 / p95 latency per path (`local_vosk`, `cloud_replay`, `cloud_stream`,
  `offline_whisper`), both from `speech_end` and with `vad_hangover_ms` added.
- p50 / p95 latency per intent group (`apps`, `media`, `system`, `files`,
  `reminders`, `agent`), both from `speech_end` and with `vad_hangover_ms`.
- Local miss-reason table with counts, plus the 10 lowest-confidence misses.
- Tier-2 semantic and Tier-3 agent summaries when present.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any


def _parse_iso(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    idx = min(len(s) - 1, int(q * len(s)))
    return s[idx]


def _stats(values: list[float]) -> tuple[int, float, float] | None:
    if not values:
        return None
    return (
        len(values),
        float(statistics.median(values)),
        float(_percentile(values, 0.95)),
    )


def intent_group(record: dict[str, Any]) -> str:
    """Map a turn record to one of the 6 reporting intent groups."""
    tier = record.get("tier")
    intent = str(record.get("intent") or "")
    handler = str(record.get("handler_id") or "")
    key = intent or handler
    if tier == 3 or not key:
        return "agent"
    prefix = key.split(".", 1)[0]
    if prefix in ("app", "apps"):
        return "apps"
    if prefix == "media":
        return "media"
    if prefix in ("files", "folders", "undo"):
        return "files"
    if prefix in ("reminder", "timer"):
        return "reminders"
    if prefix in (
        "volume",
        "brightness",
        "time",
        "date",
        "calc",
        "units",
        "net",
        "screenshot",
        "clipboard",
        "lock",
        "system",
        "web",
        "window",
        "windows",
        "session",
    ):
        return "system"
    return "agent"


def load_records(path: Path, *, since: str | None = None) -> list[dict[str, Any]]:
    """Read JSONL turn records from `path`, optionally filtering by ISO `since`."""
    since_dt = _parse_iso(since) if since else None
    rows: list[dict[str, Any]] = []
    if not path.exists():
        return rows
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        rec = json.loads(line)
        if since_dt is not None:
            rec_dt = _parse_iso(str(rec.get("ts", "")))
            if rec_dt is not None and rec_dt < since_dt:
                continue
        rows.append(rec)
    return rows


def _fmt_ms(val: float | None) -> str:
    return "-" if val is None else f"{round(val)}"


def render_report(
    rows: list[dict[str, Any]], *, path: Path, since: str | None = None
) -> str:
    """Format the full markdown summary report for `rows`."""
    lines: list[str] = []
    n_total = len(rows)
    local_n = sum(1 for r in rows if r.get("path") == "local_vosk")
    local_pct = (100.0 * local_n / n_total) if n_total else 0.0
    since_note = f" · since={since}" if since else ""
    lines.append("## Per-Turn Measurement Summary")
    lines.append(
        f"turns={n_total} · stayed_local={local_n}/{n_total} ({local_pct:.1f}%){since_note} · source={path}"
    )

    if not rows:
        lines.append("\n_No matching turns._")
        return "\n".join(lines)

    # 1. Per-path latency table (from speech_end and + vad_hangover_ms)
    by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_path[str(r.get("path") or "unknown")].append(r)

    lines.append("\n### Latency by Path (ms)")
    lines.append(
        "| Path | n | `routed` p50/p95 | `action_done` p50/p95 | `action_done + hangover` p50/p95 |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for pname in sorted(by_path):
        grp = by_path[pname]
        routed_vals: list[float] = []
        done_vals: list[float] = []
        done_plus_vals: list[float] = []
        for r in grp:
            t = r.get("times_ms") or {}
            hang = float(r.get("vad_hangover_ms") or 0.0)
            if t.get("routed") is not None:
                routed_vals.append(float(t["routed"]))
            if t.get("action_done") is not None:
                v = float(t["action_done"])
                done_vals.append(v)
                done_plus_vals.append(v + hang)
        rs = _stats(routed_vals)
        ds = _stats(done_vals)
        dps = _stats(done_plus_vals)
        r_str = f"{_fmt_ms(rs[1])} / {_fmt_ms(rs[2])}" if rs else "-"
        d_str = f"{_fmt_ms(ds[1])} / {_fmt_ms(ds[2])}" if ds else "-"
        dp_str = f"{_fmt_ms(dps[1])} / {_fmt_ms(dps[2])}" if dps else "-"
        lines.append(f"| `{pname}` | {len(grp)} | {r_str} | {d_str} | {dp_str} |")

    # 2. Per intent-group latency table
    by_group: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_group[intent_group(r)].append(r)

    lines.append("\n### Latency by Intent Group (ms)")
    lines.append(
        "| Group | n | Local Share | `action_done` p50/p95 | `action_done + hangover` p50/p95 |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for gname in ("apps", "media", "system", "files", "reminders", "agent"):
        grp = by_group.get(gname, [])
        if not grp:
            continue
        loc = sum(1 for r in grp if r.get("path") == "local_vosk")
        done_vals = []
        done_plus_vals = []
        for r in grp:
            t = r.get("times_ms") or {}
            hang = float(r.get("vad_hangover_ms") or 0.0)
            if t.get("action_done") is not None:
                v = float(t["action_done"])
                done_vals.append(v)
                done_plus_vals.append(v + hang)
        ds = _stats(done_vals)
        dps = _stats(done_plus_vals)
        d_str = f"{_fmt_ms(ds[1])} / {_fmt_ms(ds[2])}" if ds else "-"
        dp_str = f"{_fmt_ms(dps[1])} / {_fmt_ms(dps[2])}" if dps else "-"
        lines.append(
            f"| `{gname}` | {len(grp)} | {loc}/{len(grp)} ({100.0 * loc / len(grp):.0f}%) | {d_str} | {dp_str} |"
        )

    # 3. Local miss reasons table
    misses = [r for r in rows if isinstance(r.get("local_miss"), dict)]
    lines.append("\n### Local Recognizer Miss Reasons")
    if not misses:
        lines.append("_No local misses recorded._")
    else:
        counts = Counter(str(r["local_miss"].get("reason", "unknown")) for r in misses)
        lines.append("| Reason | Count | Share |")
        lines.append("| --- | ---: | ---: |")
        for reason, cnt in counts.most_common():
            lines.append(f"| `{reason}` | {cnt} | {100.0 * cnt / len(misses):.1f}% |")

        # 10 lowest-confidence misses
        scored_misses = sorted(
            misses,
            key=lambda r: (
                float(r["local_miss"].get("min_word_conf"))
                if r["local_miss"].get("min_word_conf") is not None
                else 999.0
            ),
        )[:10]
        lines.append("\n### 10 Lowest-Confidence Local Misses")
        lines.append(
            "| turn_id | reason | min_word_conf | lowest_word | vosk_text | utterance_final |"
        )
        lines.append("| --- | --- | ---: | --- | --- | --- |")
        for r in scored_misses:
            lm = r["local_miss"]
            conf = lm.get("min_word_conf")
            conf_s = f"{float(conf):.3f}" if conf is not None else "-"
            lw = str(lm.get("lowest_word") or "-")
            vt = str(lm.get("vosk_text") or "").replace("|", "/")
            uf = str(r.get("utterance_final") or "").replace("|", "/")
            lines.append(
                f"| `{r.get('turn_id')}` | `{lm.get('reason')}` | {conf_s} | `{lw}` | {vt} | {uf} |"
            )

    # 4. Tier-3 agent summary (if any)
    agent_rows = [r for r in rows if isinstance(r.get("agent"), dict)]
    if agent_rows:
        ttfts: list[float] = []
        tots: list[float] = []
        for r in agent_rows:
            ag = r["agent"]
            pw = max(0.0, float(r.get("prompt_wait_ms") or 0.0))
            already = bool(r.get("prompt_wait_subtracted"))
            if ag.get("ttft_ms") is not None:
                val = float(ag["ttft_ms"])
                if not already and pw > 0:
                    val = max(0.0, val - pw)
                ttfts.append(val)
            if ag.get("agent_total_ms") is not None:
                val = float(ag["agent_total_ms"])
                if not already and pw > 0:
                    val = max(0.0, val - pw)
                tots.append(val)
        ptoks = [
            float(r["agent"]["prompt_tokens"])
            for r in agent_rows
            if r["agent"].get("prompt_tokens") is not None
        ]
        lines.append("\n### Tier-3 Agent Summary")
        ts = _stats(ttfts)
        as_ = _stats(tots)
        ps = _stats(ptoks)
        lines.append(
            f"- turns={len(agent_rows)}"
            + (f" · ttft p50/p95={_fmt_ms(ts[1])}/{_fmt_ms(ts[2])} ms" if ts else "")
            + (
                f" · agent_total p50/p95={_fmt_ms(as_[1])}/{_fmt_ms(as_[2])} ms"
                if as_
                else ""
            )
            + (
                f" · prompt_tokens p50/p95={_fmt_ms(ps[1])}/{_fmt_ms(ps[2])}"
                if ps
                else ""
            )
        )

    # 5. Sarvam socket_connected_s summary (if present)
    sock_rows = [r for r in rows if r.get("socket_connected_s") is not None]
    if sock_rows:
        total_s = sum(float(r["socket_connected_s"]) for r in sock_rows)
        local_s = sum(
            float(r["socket_connected_s"])
            for r in sock_rows
            if r.get("stt_outcome") == "local_hit" or r.get("path") == "local_vosk"
        )
        local_share = (100.0 * local_s / total_s) if total_s > 0 else 0.0
        lines.append("\n### Sarvam Socket Connected Time")
        lines.append(
            f"total={total_s:.2f} s · local_hit_share={local_s:.2f}/{total_s:.2f} s ({local_share:.1f}%)"
        )
        by_out: dict[str, list[float]] = defaultdict(list)
        for r in sock_rows:
            key = str(r.get("stt_outcome") or r.get("path") or "unknown")
            by_out[key].append(float(r["socket_connected_s"]))
        lines.append("| Outcome | n | Total (s) | p50 (s) | p95 (s) |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for k in sorted(by_out):
            vals = by_out[k]
            st = _stats(vals)
            assert st is not None
            lines.append(
                f"| `{k}` | {st[0]} | {sum(vals):.2f} | {st[1]:.2f} | {st[2]:.2f} |"
            )

    return "\n".join(lines)


def main() -> int:
    """CLI entrypoint for summarizing `logs/turns.jsonl`."""
    ap = argparse.ArgumentParser(description="Summarize logs/turns.jsonl measurements.")
    ap.add_argument(
        "--path",
        type=Path,
        default=Path("logs/turns.jsonl"),
        help="Path to turns.jsonl (default: logs/turns.jsonl)",
    )
    ap.add_argument(
        "--since",
        default=None,
        help="Optional ISO-8601 timestamp lower bound",
    )
    args = ap.parse_args()
    rows = load_records(args.path, since=args.since)
    print(render_report(rows, path=args.path, since=args.since))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
