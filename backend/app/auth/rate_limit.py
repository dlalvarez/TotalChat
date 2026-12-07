"""In-process limiter for failed admin logins (B12).

Counts failures per client IP and per email in a sliding window. It protects a
single API process; behind several workers or hosts, add an nginx ``limit_req``
on /api/auth/login as well.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
import time


@dataclass
class FailedLoginLimiter:
    max_failures: int = 5
    window_seconds: float = 15 * 60
    clock: callable = time.monotonic  # type: ignore[valid-type]
    _failures: dict[str, deque[float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def retry_after(self, *keys: str) -> int:
        """Seconds until a blocked key frees up; 0 when every key may try."""

        now = self.clock()
        wait = 0.0
        with self._lock:
            for key in keys:
                attempts = self._prune(key, now)
                if len(attempts) >= self.max_failures:
                    wait = max(wait, attempts[0] + self.window_seconds - now)
        return int(wait) + (1 if wait > int(wait) else 0)

    def record_failure(self, *keys: str) -> None:
        now = self.clock()
        with self._lock:
            for key in keys:
                self._failures.setdefault(key, deque()).append(now)

    def reset(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self._failures.pop(key, None)

    def _prune(self, key: str, now: float) -> deque[float]:
        attempts = self._failures.get(key, deque())
        while attempts and attempts[0] <= now - self.window_seconds:
            attempts.popleft()
        if not attempts:
            self._failures.pop(key, None)
        return attempts


login_limiter = FailedLoginLimiter()
