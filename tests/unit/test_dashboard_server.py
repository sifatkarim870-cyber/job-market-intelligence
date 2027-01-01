"""P4.3: dashboard server routing, static serving, and error masking."""

from __future__ import annotations

import json

from job_market_intel.dashboard import server as srv


class _FakeWFile:
    def __init__(self):
        self.data = bytearray()

    def write(self, b: bytes) -> None:
        self.data += b


class _Handler(srv.DashboardHandler):
    def __init__(self, path: str):
        self.path = path
        self.command = "GET"
        self.wfile = _FakeWFile()
        self.status = 0
        self.headers: dict[str, str] = {}

    def log_message(self, *args):  # noqa: D102
        pass

    def send_response(self, code: int, message: str | None = None) -> None:
        self.status = code

    def send_header(self, key: str, value: str) -> None:
        self.headers[key] = value

    def end_headers(self) -> None:  # noqa: D102
        pass

    def send_error(self, code: int, message: str | None = None) -> None:
        self.status = code

    def json_body(self) -> dict:
        return json.loads(self.wfile.data.decode("utf-8"))


def test_api_health_route():
    h = _Handler("/api/health")
    h.do_GET()
    assert h.status == 200
    assert h.json_body() == {"status": "ok"}


def test_overview_route_invokes_query_with_parsed_filters(monkeypatch):
    captured: dict = {}

    def _fake(filters, force=False):
        captured["days"] = filters.days
        captured["force"] = force
        return {"rows": 5}

    monkeypatch.setattr(srv, "get_overview_metrics", _fake)
    h = _Handler("/api/overview?days=7&force=1")
    h.do_GET()
    assert h.status == 200
    assert h.json_body() == {"rows": 5}
    assert captured == {"days": 7, "force": True}


def test_benchmark_route_uses_file_summary(monkeypatch):
    monkeypatch.setattr(srv, "get_ml_benchmark_summary", lambda: {"best_model": "hist_gbrt"})
    h = _Handler("/api/ml/benchmark")
    h.do_GET()
    assert h.status == 200
    assert h.json_body() == {"best_model": "hist_gbrt"}


def test_unknown_route_is_404():
    h = _Handler("/api/does-not-exist")
    h.do_GET()
    assert h.status == 404


def test_failure_never_leaks_exception_text(monkeypatch):
    def _boom(**kwargs):
        raise RuntimeError("secret-dashboard-internals-xyz")

    monkeypatch.setattr(srv, "get_pipeline_health", _boom)
    h = _Handler("/api/pipeline")
    h.do_GET()
    assert h.status == 500
    raw = json.dumps(h.json_body())
    assert h.json_body()["error"] == "Internal server error"
    assert "secret-dashboard-internals-xyz" not in raw


def test_serve_dashboard_uses_bounded_server():
    """Phase 4.2: the dashboard must not spawn unbounded threads."""
    from job_market_intel.api.server import BoundedThreadingHTTPServer

    server = srv.serve_dashboard(host="127.0.0.1", port=0)
    assert isinstance(server, BoundedThreadingHTTPServer)
    server.server_close()


class _HeadersWithGet(dict):
    """dict-based fake that also supports .get() with a default (like email.Message)."""

    def __init__(self, content_length: str):
        super().__init__({"Content-Length": content_length})


def test_oversized_body_is_rejected(monkeypatch):
    """Phase 4.2: a body over the cap is refused before any query runs."""
    reached = {"query": False}

    def _fail(**kwargs):
        reached["query"] = True
        return {}

    monkeypatch.setattr(srv, "get_overview_metrics", _fail)
    h = _Handler("/api/overview")
    h.headers = _HeadersWithGet(str(srv.DASHBOARD_MAX_BODY_BYTES + 1))
    h.do_GET()
    assert h.status == 413
    assert reached["query"] is False  # body rejected before the DB query


def test_normal_get_passes_body_limit(monkeypatch):
    from job_market_intel.dashboard import queries as q

    monkeypatch.setattr(q, "get_overview_metrics", lambda *a, **k: {"ok": True})
    h = _Handler("/api/overview")
    h.headers = _HeadersWithGet("0")
    h.do_GET()
    assert h.status == 200


def test_static_index_served(monkeypatch, tmp_path):
    index = tmp_path / "index.html"
    index.write_text("<h1>dashboard</h1>", encoding="utf-8")
    monkeypatch.setattr(srv, "STATIC_DIR", tmp_path)

    h = _Handler("/")
    h.do_GET()
    assert h.status == 200
    assert h.wfile.data == b"<h1>dashboard</h1>"
    assert h.headers.get("Content-Type", "").startswith("text/html")
