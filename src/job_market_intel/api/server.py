"""Authenticated REST API server for Job Market Intelligence (Step 5.2)."""

from __future__ import annotations

import json
import os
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

#: In-process sliding-window rate limit (P4.2). Configurable via env for local
#: tuning; a horizontally-scaled deployment should enforce limits at the proxy.
API_RATE_LIMIT_REQUESTS = int(os.environ.get("API_RATE_LIMIT_REQUESTS", "60"))
API_RATE_LIMIT_WINDOW = float(os.environ.get("API_RATE_LIMIT_WINDOW", "60"))
_RATE_LIMITER = RateLimiter(API_RATE_LIMIT_REQUESTS, API_RATE_LIMIT_WINDOW)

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


class ApiRequestHandler(BaseHTTPRequestHandler):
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

    def _rate_key(self) -> str:
        """Rate-limit bucket: the caller's API public key, else peer IP (P4.2)."""
        key = self.headers.get("X-API-Public-Key", "").strip()
        if key:
            return f"key:{key}"
        address = getattr(self, "client_address", None)
        peer = address[0] if address and address[0] else "unknown"
        return f"ip:{peer}"

    def _authorize(self) -> AuthenticatedCaller | None:
        public_key = self.headers.get("X-API-Public-Key", "").strip()
        raw_secret = self.headers.get("X-API-Key", "").strip()
        if not public_key or not raw_secret:
            return None
        with get_engine().connect() as conn:
            return authenticate_api_key(conn, public_key=public_key, raw_secret=raw_secret)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/v1/health":
            self._send_json({"status": "ok"})
            return

        if not _RATE_LIMITER.allow(self._rate_key()):
            retry_after = _RATE_LIMITER.retry_after(self._rate_key())
            self._send_json(
                {"error": "Too many requests"},
                status=HTTPStatus.TOO_MANY_REQUESTS,
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        caller = self._authorize()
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


def serve_api(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), ApiRequestHandler)
    logger.info("REST API listening at http://{}:{}", host, port)
    return server
