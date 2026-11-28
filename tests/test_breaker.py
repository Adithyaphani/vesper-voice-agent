from vesper.stt.breaker import CircuitBreaker


def test_opens_after_n_failures_and_recovers(monkeypatch):
    b = CircuitBreaker(failures=2, cool_off_s=10)
    b.record_failure()
    assert b.allow()
    b.record_failure()
    assert not b.allow()

    import time

    t = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: t + 11)
    assert b.allow()
    b.record_success()
    assert b.allow()
