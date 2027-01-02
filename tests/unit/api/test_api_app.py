"""Unit tests for the authenticated REST API and dashboard query additions."""

from __future__ import annotations

import hashlib
from http import HTTPStatus
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from job_market_intel.api.auth import AuthenticatedCaller, verify_api_key_hash
from job_market_intel.api.server import serve_api


def test_verify_api_key_hash_sha256() -> None:
    secret = "test-secret-123"  # secret-scan-ignore: intentional test fixture, not a credential
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    assert verify_api_key_hash(secret, digest) is True
    assert verify_api_key_hash("wrong", digest) is False
    assert verify_api_key_hash("", digest) is False


def test_api_health_and_unauthorized_rejection(monkeypatch) -> None:
    server = serve_api(host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=5) as resp:
            assert resp.status == HTTPStatus.OK

        req = Request(f"http://127.0.0.1:{port}/v1/ml/benchmark")
        try:
            urlopen(req, timeout=5)
            raise AssertionError("Expected 401 Unauthorized")
        except HTTPError as err:
            assert err.code == HTTPStatus.UNAUTHORIZED

        monkeypatch.setattr(
            "job_market_intel.api.server.ApiRequestHandler._authorize",
            lambda self: AuthenticatedCaller(
                api_key_id=1, user_id=1, email="a@b.c", role_name="admin", scopes=("ml:read",)
            ),
        )
        with urlopen(f"http://127.0.0.1:{port}/v1/ml/benchmark", timeout=5) as resp:
            assert resp.status == HTTPStatus.OK
    finally:
        server.shutdown()
        server.server_close()
