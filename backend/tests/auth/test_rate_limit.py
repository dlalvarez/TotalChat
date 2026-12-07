from app.auth.rate_limit import FailedLoginLimiter


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_window_slides_and_each_key_is_independent():
    clock = Clock()
    limiter = FailedLoginLimiter(max_failures=3, window_seconds=60, clock=clock)
    for _ in range(3):
        limiter.record_failure("ip:a", "email:x")
    assert limiter.retry_after("ip:a") == 60
    assert limiter.retry_after("ip:b", "email:y") == 0
    assert limiter.retry_after("ip:b", "email:x") == 60  # same email from another IP
    clock.now += 61
    assert limiter.retry_after("ip:a", "email:x") == 0
