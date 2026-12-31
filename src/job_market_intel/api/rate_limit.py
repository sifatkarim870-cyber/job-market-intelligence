"""Simple in-process sliding-window rate limiter for the API (P4.2).

Keyed by caller identity (authenticated API-key id, or peer IP for
unauthenticated calls). Thread-safe; the window is a deque of timestamps and a
request is allowed only when fewer than ``limit`` timestamps remain inside the
window.

Memory is bounded: expired/empty buckets are evicted on access and the number
of distinct keys is capped at ``max_keys`` (least-recently-used eviction), so a
client rotating identity headers cannot grow memory without bound. Not
distributed -- correct for a single-process, loopback-bound API; a horizontally
scaled deployment must move limiting to the proxy (see docs/api_deployment.md).
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float, *, max_keys: int = 10_000) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self._limit = limit
        self._window = window_seconds
        self._max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def bucket_count(self) -> int:
        """Number of distinct buckets currently held (bounded by ``max_keys``)."""
        with self._lock:
            return len(self._hits)

    def _evict_expired(self, now: float) -> None:
        """Drop empty/expired buckets, then least-recently-used over the cap."""
        cutoff = now - self._window
        stale: list[str] = []
        for key, bucket in self._hits.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale.append(key)
        for key in stale:
            self._hits.pop(key, None)
        while len(self._hits) > self._max_keys:
            self._hits.popitem(last=False)

    def allow(self, key: str, now: float | None = None) -> bool:
        """True when a request for ``key`` is inside the limit at ``now``."""
        now = time.monotonic() if now is None else now
        with self._lock:
            self._evict_expired(now)
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = self._hits.setdefault(key, deque())
            self._hits.move_to_end(key)
            # Bound AFTER insertion so the map never exceeds max_keys.
            while len(self._hits) > self._max_keys:
                self._hits.popitem(last=False)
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
