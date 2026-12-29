"""Simple in-process sliding-window rate limiter for the API (P4.2).

Keyed by client (API public key, falling back to peer IP). Thread-safe; the
window is a deque of timestamps and a request is allowed only when fewer than
``limit`` timestamps remain inside the window. Not distributed -- correct for a
single-process, loopback-bound API; a horizontally scaled deployment must move
limiting to the proxy (see docs/api_deployment.md).
"""

from __future__ import annotations

import threading
import time
from collections import deque


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        self._limit = limit
        self._window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        """True when a request for ``key`` is inside the limit at ``now``."""
        now = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= now - self._window:
                bucket.popleft()
            if len(bucket) >= self._limit:
                return False
            bucket.append(now)
            return True

    def retry_after(self, key: str, now: float | None = None) -> int:
        """Whole seconds until the oldest hit for ``key`` leaves the window."""
        now = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._hits.get(key)
            if not bucket:
                return 0
            while bucket and bucket[0] <= now - self._window:
                bucket.popleft()
            if not bucket:
                return 0
            return max(1, int((bucket[0] + self._window) - now) + 1)

    def _size(self, key: str) -> int:
        with self._lock:
            return len(self._hits.get(key, ()))
