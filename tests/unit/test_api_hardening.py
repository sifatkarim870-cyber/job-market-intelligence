"""P4.1: API hardening -- per-endpoint scopes, constant-time compare, no raw exceptions."""

from __future__ import annotations

import json

from job_market_intel.api import server as srvm
from job_market_intel.api.auth import AuthenticatedCaller, verify_api_key_hash


def _caller(*scopes: str) -> AuthenticatedCaller:
    return AuthenticatedCaller(api_key_id=1, user_id=2, email="a@example.com", role_name="analyst", scopes=scopes)


def _sha_upper(key: str) -> str:
    import hashlib

    return hashlib.sha256(key.encode("utf-8")).hexdigest().upper()


def test_verify_api_key_hash_constant_time_accepts_any_digest_case():
    assert verify_api_key_hash("secret-k", _sha_upper("secret-k"))
    assert not verify_api_key_hash("wrong", _sha_upper("secret-k"))


def test_endpoint_scope_map():
    assert srvm._endpoint_scope("/v1/jobs/summary") == "jobs:read"
    assert srvm._endpoint_scope("/v1/skills/demand") == "skills:read"
    assert srvm._endpoint_scope("/v1/ml/benchmark") == "ml:read"
    assert srvm._endpoint_scope("/v1/health") is None
    assert srvm._scope_allowed(_caller("jobs:read"), "/v1/jobs/summary")
    assert not srvm._scope_allowed(_caller("skills:read"), "/v1/jobs/summary")


class _Headers:
    def __init__(self, values: dict[str, str]):
        self._values = values

    def get(self, key: str, default: str = "") -> str:
        return self._values.get(key, default)


class _FakeWFile:
    def __init__(self):
        self.data = bytearray()

    def write(self, b: bytes) -> None:
        self.data += b


class _Handler(srvm.ApiRequestHandler):
    def __init__(self, path: str, caller: AuthenticatedCaller | None):
        self.path = path
        self.headers = _Headers({})
        self.wfile = _FakeWFile()
        self.status = 0
        self._caller = caller

    def _authorize(self):
        return self._caller

    def log_message(self, *args):  # noqa: D102
        pass

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, *args) -> None:  # noqa: D102
        pass

    def end_headers(self) -> None:  # noqa: D102
        pass

    def json_body(self) -> dict:
        return json.loads(self.wfile.data.decode("utf-8"))


def test_health_is_open():
    h = _Handler("/v1/health", None)
    h.do_GET()
    assert h.status == 200
    assert h.json_body() == {"status": "ok"}


def test_missing_scope_returns_403(monkeypatch):
    monkeypatch.setattr(srvm, "get_overview_metrics", lambda filters: {"metric": 1})
    h = _Handler("/v1/jobs/summary", _caller("skills:read"))
    h.do_GET()
    assert h.status == 403
    assert "Forbidden" in h.json_body()["error"]


def test_satisfied_scope_returns_200(monkeypatch):
    monkeypatch.setattr(srvm, "get_overview_metrics", lambda filters: {"metric": 1})
    h = _Handler("/v1/jobs/summary", _caller("jobs:read"))
    h.do_GET()
    assert h.status == 200
    body = h.json_body()
    assert body["caller"] == "analyst"
    assert body["data"] == {"metric": 1}


def test_internal_error_never_leaks_exception_text(monkeypatch):
    def _boom():
        raise RuntimeError("secret-db-internals-123")

    monkeypatch.setattr(srvm, "get_daily_skill_demand", _boom)
    h = _Handler("/v1/skills/demand", _caller("skills:read"))
    h.do_GET()
    assert h.status == 500
    raw = json.dumps(h.json_body())
    assert "Internal server error" in h.json_body()["error"]
    assert "secret-db-internals-123" not in raw


def test_unknown_protected_path_with_valid_key_is_403_not_404():
    h = _Handler("/v1/does-not-exist", _caller("jobs:read"))
    h.do_GET()
    assert h.status == 403  # scope gate fires before routing
