"""P4.2: API rate limiting -- window logic and handler 429 behavior."""

from __future__ import annotations

import json

from job_market_intel.api import server as srvm
from job_market_intel.api.rate_limit import RateLimiter


def test_rate_limiter_allows_up_to_limit_then_rejects():
    limiter = RateLimiter(3, 60.0)
    assert limiter.allow("a", now=0.0)
    assert limiter.allow("a", now=1.0)
    assert limiter.allow("a", now=2.0)
    assert not limiter.allow("a", now=3.0)
    assert limiter.allow("b", now=3.0)  # separate bucket


def test_rate_limiter_window_expiry_and_retry_after():
    limiter = RateLimiter(2, 10.0)
    limiter.allow("a", now=0.0)
    limiter.allow("a", now=1.0)
    assert not limiter.allow("a", now=2.0)
    assert limiter.retry_after("a", now=2.0) >= 8
    # entries older than the window are pruned and the bucket reopens
    assert limiter.allow("a", now=10.5)
    assert limiter._size("a") <= 2


def test_rate_limiter_rejects_bad_config():
    try:
        RateLimiter(0, 10)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("limit >= 1 required")


class _Headers:
    def __init__(self, values: dict[str, str] | None = None):
        self._values = values or {}

    def get(self, key: str, default: str = "") -> str:
        return self._values.get(key, default)


class _FakeWFile:
    def __init__(self):
        self.data = bytearray()

    def write(self, b: bytes) -> None:
        self.data += b


class _Handler(srvm.ApiRequestHandler):
    def __init__(self, path: str, client: tuple[str, int]):
        self.path = path
        self.headers = _Headers()
        self.client_address = client
        self.wfile = _FakeWFile()
        self.status = 0
        self.response_headers: dict[str, str] = {}

    def _authorize(self):
        return None

    def log_message(self, *args):  # noqa: D102
        pass

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, key: str, value: str) -> None:
        self.response_headers[key] = value

    def end_headers(self) -> None:  # noqa: D102
        pass

    def json_body(self) -> dict:
        return json.loads(self.wfile.data.decode("utf-8"))


def test_handler_429_after_limit_with_retry_after(monkeypatch):
    monkeypatch.setattr(srvm, "_RATE_LIMITER", RateLimiter(1, 60.0))
    first = _Handler("/v1/jobs/summary", ("9.9.9.9", 0))
    first.do_GET()
    assert first.status == 401  # allowed, then rejected at authorize

    second = _Handler("/v1/jobs/summary", ("9.9.9.9", 0))
    second.do_GET()
    assert second.status == 429
    assert second.json_body()["error"] == "Too many requests"
    assert int(second.response_headers.get("Retry-After", "0")) >= 1


def test_health_is_exempt_from_rate_limit(monkeypatch):
    monkeypatch.setattr(srvm, "_RATE_LIMITER", RateLimiter(1, 60.0))
    for _ in range(3):
        handler = _Handler("/v1/health", ("9.9.9.8", 0))
        handler.do_GET()
        assert handler.status == 200
    allowed = _Handler("/v1/jobs/summary", ("9.9.9.8", 0))
    allowed.do_GET()
    assert allowed.status == 401  # first non-health call is allowed
    blocked = _Handler("/v1/jobs/summary", ("9.9.9.8", 0))
    blocked.do_GET()
    assert blocked.status == 429
