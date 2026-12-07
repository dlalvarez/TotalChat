import pytest


@pytest.fixture(autouse=True)
def _reset_login_limiter():
    """The failed-login limiter is process-wide; keep tests independent."""

    from app.auth.rate_limit import login_limiter

    login_limiter._failures.clear()
    yield
    login_limiter._failures.clear()
