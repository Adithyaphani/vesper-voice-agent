import time

class CircuitBreaker:
    """Cloased until `failures` in a row; then ope for `cool_off_s`, then one trial."""
    def __init__(self, failures=3, cool_off_s=60.0):
        self.failures, self.cool_off_s = failures, cool_off_s
        self._count, self._opened_at = 0, None

    def allow(self) -> bool:
        if self._opened_at is None:
            return True
        if time.monotonic() - self._opened_at >= self.cool_off_s:
            return True             # Half-Open: allow one trial
        return False

    def record_failure(self):
        self._count += 1
        if self._count >= self.failures:
            self._opened_at = time.monotonic()

    def record_success(self):
        self._count, self._opened_at = 0, None