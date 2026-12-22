"""Per-model circuit breaker for cloud LLM calls (Phase 3 Guide §5.2).

Layer:
    Agent / Resilience. Tracks cloud model failures within a sliding window,
    opens after `failures_to_open` failures, stays open for `cooldown_s`, and
    allows a single probe call once `cooldown_s` elapses (`half_open`).

Boundaries:
    - Pure in-memory state machine with an injectable monotonic `clock`;
      performs no I/O or network calls.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class Breaker:
    """Circuit breaker gating cloud model calls."""

    failures_to_open: int = 3
    window_s: float = 60.0
    cooldown_s: float = 120.0
    clock: Callable[[], float] = time.monotonic
    _fails: list[float] = field(default_factory=list)
    _opened_at: float | None = None
    _probing: bool = False

    @property
    def state(self) -> str:
        """Return `'closed'`, `'open'`, or `'half_open'`."""
        if self._opened_at is None:
            return "closed"
        if self.clock() - self._opened_at >= self.cooldown_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        """Return `True` if a call may go to the cloud (at most one probe in `half_open`)."""
        s = self.state
        if s == "closed":
            return True
        if s == "half_open" and not self._probing:
            self._probing = True
            return True
        return False

    def success(self) -> None:
        """Record a successful call, closing the breaker and clearing failure history."""
        self._fails.clear()
        self._opened_at = None
        self._probing = False

    def failure(self) -> None:
        """Record a cloud failure; opens the breaker on threshold or failed probe."""
        now = self.clock()
        self._probing = False
        if self._opened_at is not None:
            # A failed probe re-opens for another cooldown window.
            self._opened_at = now
            return
        self._fails = [t for t in self._fails if now - t <= self.window_s] + [now]
        if len(self._fails) >= self.failures_to_open:
            self._opened_at = now
