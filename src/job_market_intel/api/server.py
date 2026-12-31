"""Authenticated REST API server for Job Market Intelligence (Step 5.2).

Security model (P4.1/P4.2, hardened 2027-01-01):
- Protect /v1/* by scope; /v1/health is unauthenticated.
- Rate limiting is **identity-keyed and auth-first**: authenticate, then
  charge the caller's ``api_key_id`` bucket, so rotating the untrusted
  ``X-API-Public-Key`` header cannot bypass the limit. Unauthenticated requests
  are charged a *peer-IP* bucket (a strict pre-auth limiter shields the DB from
  floods/brute force). All limiter buckets are bounded (rate_limit.RateLimiter).
- ``ThreadingHTTPServer`` work is capped by a semaphore (bounded concurrency),
  requests carry a socket timeout, and errors are logged without leaking
  internals.
"""

from __future__ import annotations

import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from loguru import logger

from job_market_intel.api.auth import AuthenticatedCaller, authenticate_api_key
from job_market_intel.api.rate_limit import RateLimiter
from job_market_intel.dashboard.queries import (
    DashboardFilters,
    get_daily_skill_demand,
    get_ml_benchmark_summary,
    get_overview_metrics,
)
from job_market_intel.db.engine import get_engine

#: In-process sliding-window rate limits (P4.2). Configurable via env for local
#: tuning; a horizontally-scaled deployment should enforce limits at the proxy.
API_RATE_LIMIT_REQUESTS = int(os.environ.get("API_RATE_LIMIT_REQUESTS", "60"))
API_RATE_LIMIT_WINDOW = float(os.environ.get("API_RATE_LIMIT_WINDOW", "60"))
API_RATE_LIMIT_MAX_KEYS = int(os.environ.get("API_RATE_LIMIT_MAX_KEYS", "10000"))
#: Strict per-IP cap applied *before* touching the database (brute-force shield).
API_PREAUTH_IP_REQUESTS = int(os.environ.get("API_PREAUTH_IP_REQUESTS", "120"))
API_PREAUTH_IP_WINDOW = float(os.environ.get("API_PREAUTH_IP_WINDOW", "60"))
#: Cap on in-flight request threads (bounded ThreadingHTTPServer).
API_MAX_CONCURRENT_REQUESTS = int(os.environ.get("API_MAX_CONCURRENT_REQUESTS", "16"))
#: Per-request socket timeout (seconds).
API_REQUEST_TIMEOUT = float(os.environ.get("API_REQUEST_TIMEOUT", "30"))

_PREAUTH_LIMITER = RateLimiter(API_PREAUTH_IP_REQUESTS, API_PREAUTH_IP_WINDOW, max_keys=API_RATE_LIMIT_MAX_KEYS)
_RATE_LIMITER = RateLimiter(API_RATE_LIMIT_REQUESTS, API_RATE_LIMIT_WINDOW, max_keys=API_RATE_LIMIT_MAX_KEYS)

#: Each protected endpoint requires a scope. A valid key without the scope
#: receives 403; there are no "super-key" endpoints (P4.1).
_ENDPOINT_SCOPES = {
    "/v1/jobs/summary": "jobs:read",
    "/v1/skills/demand": "skills:read",
    "/v1/ml/benchmark": "ml:read",
}


def _endpoint_scope(path: str) -> str | None:
    return _ENDPOINT_SCOPES.get(path)


def _scope_allowed(caller: AuthenticatedCaller, path: str) -> bool:
    required = _endpoint_scope(path)
    if required is None:
        return False
    return required in caller.scopes


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer whose concurrent-request threads are capped."""

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        max_concurrent_requests: int = API_MAX_CONCURRENT_REQUESTS,
    ) -> None:
        if max_concurrent_requests < 1:
            raise ValueError("max_concurrent_requests must be >= 1")
        super().__init__(server_address, handler_cls)
        self._slots = threading.BoundedSemaphore(max_concurrent_requests)
        self.daemon_threads = True
        self.request_queue_size = max(64, max_concurrent_requests * 4)

    def process_request(self, request: Any, client_address: Any) -> None:
        """Acquire a concurrency slot before spawning the worker thread."""
        self._slots.acquire()
        thread = threading.Thread(
            target=self._process_request_guarded,
            args=(request, client_address),
            daemon=True,
        )
        thread.start()

    def _process_request_guarded(self, request: Any, client_address: Any) -> None:
        try:
            self.finish_request(request, client_address)
            self.shutdown_request(request)
        except Exception:  # noqa: BLE001 - mirror ThreadingHTTPServer's error handling
            self.handle_error(request, client_address)
            self.shutdown_request(request)
        finally:
            self._slots.release()


class ApiRequestHandler(BaseHTTPRequestHandler):
    #: Per-request socket timeout (prevents slow-client thread exhaustion).
    timeout = API_REQUEST_TIMEOUT
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("api HTTP: " + format, *args)

    def _send_json(
        self, payload: Any, status: int = HTTPStatus.OK, extra_headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _peer_ip(self) -> str:
        address = getattr(self, "client_address", None)
        return address[0] if address and address[0] else "unknown"

    def _rate_key(self, caller: AuthenticatedCaller | None) -> str:
        """Rate-limit bucket: the authenticated API-key id, else peer IP (P4.2).

        Keying on the *authenticated* identity means a client rotating the
        unauthenticated ``X-API-Public-Key`` header cannot open fresh buckets or
        bypass the limit.
        """
        if caller is not None:
            return f"key:{caller.api_key_id}"
        return f"ip:{self._peer_ip()}"

    def _authorize(self) -> AuthenticatedCaller | None:
        public_key = self.headers.get("X-API-Public-Key", "").strip()
        raw_secret = self.headers.get("X-API-Key", "").strip()
        if not public_key or not raw_secret:
            return None
        with get_engine().connect() as conn:
            return authenticate_api_key(conn, public_key=public_key, raw_secret=raw_secret)

    def _too_many(self, limiter: RateLimiter, key: str) -> None:
        retry_after = limiter.retry_after(key)
        self._send_json(
            {"error": "Too many requests"},
            status=HTTPStatus.TOO_MANY_REQUESTS,
            extra_headers={"Retry-After": str(retry_after)},
        )

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/v1/health":
            self._send_json({"status": "ok"})
            return

        # 1. Pre-auth per-IP shield so floods/brute force never reach the DB.
        peer_key = f"ip:{self._peer_ip()}"
        if not _PREAUTH_LIMITER.allow(peer_key):
            self._too_many(_PREAUTH_LIMITER, peer_key)
            return

        # 2. Authenticate first, then rate-limit by authenticated identity.
        caller = self._authorize()
        rate_key = self._rate_key(caller)
        if not _RATE_LIMITER.allow(rate_key):
            self._too_many(_RATE_LIMITER, rate_key)
            return

        if caller is None:
            self._send_json({"error": "Unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
            return
        if not _scope_allowed(caller, path):
            self._send_json({"error": "Forbidden: missing scope"}, status=HTTPStatus.FORBIDDEN)
            return

        try:
            if path == "/v1/jobs/summary":
                self._send_json({"caller": caller.role_name, "data": get_overview_metrics(DashboardFilters())})
                return
            if path == "/v1/skills/demand":
                self._send_json({"caller": caller.role_name, "data": get_daily_skill_demand()})
                return
            if path == "/v1/ml/benchmark":
                self._send_json({"caller": caller.role_name, "data": get_ml_benchmark_summary()})
                return
            self._send_json({"error": f"Not found: {path}"}, status=HTTPStatus.NOT_FOUND)
        except Exception:  # noqa: BLE001 - log details, never leak them (P4.1)
            logger.exception("API error on {}", path)
            self._send_json({"error": "Internal server error"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


def serve_api(host: str = "127.0.0.1", port: int = 8000) -> BoundedThreadingHTTPServer:
    server = BoundedThreadingHTTPServer(
        (host, port),
        ApiRequestHandler,
        max_concurrent_requests=API_MAX_CONCURRENT_REQUESTS,
    )
    logger.info(
        "REST API listening at http://{}:{} (max {} concurrent)",
        host,
        port,
        API_MAX_CONCURRENT_REQUESTS,
    )
    return server
