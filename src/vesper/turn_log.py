"""Non-blocking per-turn measurement logger writing JSONL to `logs/turns.jsonl`.

Layer:
    Core / Observability. Appends one structured JSON line per completed voice
    turn with per-path latency marks relative to `speech_end`, local STT miss
    diagnostics, Tier-2 semantic scoring metadata, and Tier-3 agent metrics.

Boundaries:
    - Pure measurement logging; never alters routing, thresholds, prompts, or
      handler execution.
    - Never writes raw audio bytes or embedding vectors.

Feature flags:
    - None; wired into `Supervisor` by `daemon/__main__.py` alongside existing
      trace logging.

Concurrency:
    - Uses a bounded `queue.Queue` drained by a single daemon writer thread so
      `log()` never blocks the `asyncio` event loop.

Invariants:
    - `log()` is O(1) non-blocking (`put_nowait`) and drops records rather than
      blocking if the queue overflows.
    - All stage timings in `times_ms` are integer milliseconds relative to
      `speech_end` (when `speech_end` was recorded on the turn's `Trace`).

Failure modes:
    - I/O errors in the background writer thread are logged and swallowed so
      disk issues can never crash the daemon.

Side effects:
    - Creates parent directories and appends JSON lines to `logs/turns.jsonl`.

References:
    - Pre-v2.0.7 Measurement Task (Part A), `scripts/summarize_turns.py`.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from pathlib import Path
from typing import Any

from .trace import Trace

log = logging.getLogger(__name__)

_SENTINEL: object = object()

_MISS_REASON_MAP = {
    "low_confidence": "low_conf",
    "low_conf": "low_conf",
    "unk": "unk",
    "no_tier1_match": "no_tier1_match",
    "ambiguous_slot": "ambiguous_slot",
    "empty": "empty",
}


def map_miss_reason(reason: str) -> str:
    """Normalize an internal local-STT rejection reason to the Part A schema."""
    return _MISS_REASON_MAP.get(reason, reason)


def _rel_ms(marks: dict[str, int], key: str, base: int | None) -> int | None:
    if base is None:
        return None
    val = marks.get(key)
    if val is None:
        return None
    return int(val) - int(base)


def _await_wait_ms(marks: dict[str, int]) -> int:
    if "await_total_ms" in marks:
        return max(0, int(marks["await_total_ms"]))
    a0 = marks.get("await_start")
    a1 = marks.get("await_end")
    if a0 is not None and a1 is not None and a1 >= a0:
        return int(a1) - int(a0)
    return 0


def build_turn_record(
    trace: Trace,
    *,
    utterance_final: str = "",
    vad_hangover_ms: float | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable measurement record from a completed `Trace`.

    Args:
        trace: Completed turn `Trace` containing `marks` and `meta`.
        utterance_final: Final utterance text transcribed for the turn.
        vad_hangover_ms: Optional fallback VAD hangover duration in ms if not
            already stored in `trace.meta["vad_hangover_ms"]`.

    Returns:
        Dictionary matching the `logs/turns.jsonl` schema (no audio or
        embeddings).
    """
    marks = trace.marks
    meta = trace.meta
    speech_end = marks.get("speech_end")

    # Determine routed mark: semantic_end when Tier 2 ran, else route_end.
    routed_key: str | None = None
    if "semantic_end" in marks:
        routed_key = "semantic_end"
    elif "route_end" in marks:
        routed_key = "route_end"

    first_handler_key = (
        "first_handler_start"
        if "first_handler_start" in marks
        else ("tool_start" if "tool_start" in marks else None)
    )
    action_done_key = (
        "action_done"
        if "action_done" in marks
        else (
            "tool_end"
            if "tool_end" in marks
            else ("answer" if "answer" in marks else None)
        )
    )

    times_ms: dict[str, int | None] = {
        "local_final": _rel_ms(marks, "local_final", speech_end),
        "replay_start": _rel_ms(marks, "replay_start", speech_end),
        "cloud_final": _rel_ms(marks, "cloud_final", speech_end),
        "routed": _rel_ms(marks, routed_key, speech_end) if routed_key else None,
        "first_handler_start": (
            _rel_ms(marks, first_handler_key, speech_end) if first_handler_key else None
        ),
        "action_done": (
            _rel_ms(marks, action_done_key, speech_end) if action_done_key else None
        ),
    }

    raw_tier = meta.get("route_tier")
    if raw_tier in (1, 2, 3):
        tier: int | None = int(raw_tier)
    elif raw_tier == 0:
        tier = 3
    else:
        tier = None

    tools = meta.get("tools") or []
    handler_id = meta.get("handler_id") or (tools[0] if tools else None)
    hangover = meta.get("vad_hangover_ms", vad_hangover_ms)

    record: dict[str, Any] = {
        "turn_id": trace.turn_id,
        "ts": trace.ts,
        "utterance_final": utterance_final or str(meta.get("utterance_final", "")),
        "path": meta.get("path"),
        "stt_outcome": meta.get("stt_outcome"),
        "socket_connected_s": meta.get("socket_connected_s"),
        "prompt_wait_ms": int(meta.get("prompt_wait_ms", _await_wait_ms(marks))),
        "prompt_wait_subtracted": True,
        "intent": meta.get("intent"),
        "tier": tier,
        "handler_id": handler_id,
        "times_ms": times_ms,
        "vad_hangover_ms": float(hangover) if hangover is not None else None,
    }

    local_miss = meta.get("local_miss")
    if isinstance(local_miss, dict):
        record["local_miss"] = {
            "reason": map_miss_reason(str(local_miss.get("reason", ""))),
            "min_word_conf": local_miss.get("min_word_conf"),
            "lowest_word": local_miss.get("lowest_word"),
            "vosk_text": local_miss.get("vosk_text", ""),
            "partial_text": local_miss.get("partial_text", ""),
        }

    tier2 = meta.get("tier2")
    if isinstance(tier2, dict):
        t2_entry: dict[str, Any] = {
            "best_intent": tier2.get("best_intent"),
            "best_score": tier2.get("best_score"),
            "second_intent": tier2.get("second_intent"),
            "second_score": tier2.get("second_score"),
            "margin": tier2.get("margin"),
            "action": tier2.get("action"),
            "selected": tier2.get("selected"),
        }
        if tier2.get("guard") is not None:
            t2_entry["guard"] = tier2.get("guard")
        record["tier2"] = t2_entry

    if tier == 3:
        agent_start = marks.get("agent_start")
        turn_end = marks.get("turn_end")
        first_token = marks.get("first_token")
        answer_ms = marks.get("answer")
        await_ms = _await_wait_ms(marks)
        prompt_wait = max(0, int(meta.get("prompt_wait_ms", await_ms) or 0))

        ttft_ms: int | None = None
        if agent_start is not None:
            ref = first_token if first_token is not None else answer_ms
            if ref is not None:
                raw_ttft = int(ref) - int(agent_start)
                if prompt_wait > 0 and not (
                    meta.get("asked")
                    and marks.get("await_start") is not None
                    and ref <= marks["await_start"]
                ):
                    raw_ttft -= prompt_wait
                ttft_ms = max(0, raw_ttft)

        agent_total_ms: int | None = None
        if agent_start is not None and turn_end is not None:
            agent_total_ms = max(0, int(turn_end) - int(agent_start) - prompt_wait)

        record["agent"] = {
            "ttft_ms": ttft_ms,
            "agent_total_ms": agent_total_ms,
            "num_tools": meta.get("agent_num_tools"),
            "prompt_tokens": meta.get("prompt_tokens"),
            "completion_tokens": meta.get("completion_tokens"),
        }

    return record


class TurnLogger:
    """Thread-backed non-blocking JSONL writer for per-turn measurement records."""

    def __init__(
        self, path: Path | str = Path("logs/turns.jsonl"), *, maxsize: int = 256
    ):
        """Start the background writer thread appending JSON lines to `path`."""
        self.path = Path(path)
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=maxsize)
        self._closed = False
        self.dropped = 0
        self._thread = threading.Thread(
            target=self._worker,
            name="vesper-turn-logger",
            daemon=True,
        )
        self._thread.start()

    def log(self, record: dict[str, Any]) -> bool:
        """Enqueue `record` without blocking; returns `False` if closed or full."""
        if self._closed:
            return False
        try:
            self._queue.put_nowait(record)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def flush(self, timeout: float = 2.0) -> None:
        """Wait until all currently queued records have been written to disk."""
        done = threading.Event()
        try:
            self._queue.put(done, timeout=timeout)
        except queue.Full:
            return
        done.wait(timeout=timeout)

    def close(self, timeout: float = 2.0) -> None:
        """Drain queued records and stop the background writer thread."""
        if self._closed:
            return
        self._closed = True
        try:
            self._queue.put(_SENTINEL, timeout=timeout)
        except queue.Full:
            return
        self._thread.join(timeout=timeout)

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is _SENTINEL:
                return
            if isinstance(item, threading.Event):
                item.set()
                continue
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                line = json.dumps(item, ensure_ascii=False) + "\n"
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception:
                log.exception(
                    "failed to append turn measurement record to %s", self.path
                )
