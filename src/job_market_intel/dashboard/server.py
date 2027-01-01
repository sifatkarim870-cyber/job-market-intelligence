"""Lightweight threaded HTTP server for the live Job Market Intelligence dashboard."""

from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from loguru import logger

from job_market_intel.api.server import BoundedThreadingHTTPServer
from job_market_intel.dashboard.queries import (
    DashboardFilters,
    get_daily_skill_demand,
    get_filter_options,
    get_ml_benchmark_summary,
    get_overview_metrics,
    get_pipeline_health,
    get_salary_insights,
    get_scraper_health,
    get_skills_and_roles,
    validate_filters,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

#: Phase 4.2: cap on concurrent dashboard request threads (the API got this
#: in Phase 0.3; the dashboard was still a raw ThreadingHTTPServer -> unbounded
#: threads + per-request DB connections). Also bound request bodies.
DASHBOARD_MAX_CONCURRENT = 16
DASHBOARD_REQUEST_TIMEOUT = 30.0
DASHBOARD_MAX_BODY_BYTES = 1_048_576


def _parse_filters(query: dict[str, list[str]]) -> tuple[DashboardFilters, bool]:
    def _first(key: str, default: str) -> str:
        vals = query.get(key)
        return vals[0] if vals and vals[0] else default

    try:
        days = int(_first("days", "30"))
    except ValueError:
        days = 30
    force = _first("force", "0") == "1"
    filters = validate_filters(
        DashboardFilters(
            days=days,
            country=_first("country", "ALL"),
            source=_first("source", "ALL"),
            language=_first("language", "ALL"),
            remote_type=_first("remote_type", "ALL"),
            experience_level=_first("experience_level", "ALL"),
        )
    )
    return filters, force


class DashboardHandler(BaseHTTPRequestHandler):
    #: Per-request socket timeout (Phase 4.2) so a stalled client cannot hold a
    #: dashboard worker/DB connection indefinitely.
    timeout = DASHBOARD_REQUEST_TIMEOUT
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("dashboard HTTP: " + format, *args)

    def _reject_oversized_body(self) -> bool:
        """Refuse bodies above the cap (Phase 4.2); GET normally has none."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            length = 0
        if length > DASHBOARD_MAX_BODY_BYTES:
            self._send_json({"error": "Payload too large"}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return True
        return False

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        data = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self._reject_oversized_body():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                self._send_file(STATIC_DIR / "index.html")
                return
            if path == "/api/health":
                self._send_json({"status": "ok"})
                return
            if path == "/api/filters":
                force = query.get("force", ["0"])[0] == "1"
                self._send_json(get_filter_options(force=force))
                return
            if path == "/api/overview":
                filters, force = _parse_filters(query)
                self._send_json(get_overview_metrics(filters, force=force))
                return
            if path == "/api/skills":
                filters, force = _parse_filters(query)
                self._send_json(get_skills_and_roles(filters, force=force))
                return
            if path == "/api/salaries":
                filters, force = _parse_filters(query)
                self._send_json(get_salary_insights(filters, force=force))
                return
            if path == "/api/pipeline":
                force = query.get("force", ["0"])[0] == "1"
                self._send_json(get_pipeline_health(force=force))
                return
            if path == "/api/demand":
                force = query.get("force", ["0"])[0] == "1"
                self._send_json(get_daily_skill_demand(force=force))
                return
            if path == "/api/ml/benchmark":
                self._send_json(get_ml_benchmark_summary())
                return
            if path == "/api/scrapers/health":
                force = query.get("force", ["0"])[0] == "1"
                self._send_json(get_scraper_health(force=force))
                return

            self.send_error(HTTPStatus.NOT_FOUND, f"Unknown route: {path}")
        except Exception:  # noqa: BLE001 - log details, never leak them (P4.3)
            logger.exception("Dashboard request failed on {}", path)
            self._send_json({"error": "Internal server error"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


def serve_dashboard(host: str = "127.0.0.1", port: int = 8505) -> BoundedThreadingHTTPServer:
    server = BoundedThreadingHTTPServer(
        (host, port), DashboardHandler, max_concurrent_requests=DASHBOARD_MAX_CONCURRENT
    )
    logger.info("Dashboard listening at http://{}:{}", host, port)
    return server
