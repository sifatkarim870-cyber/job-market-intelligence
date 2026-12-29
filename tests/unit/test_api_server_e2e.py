"""P3.8: end-to-end API server tests over real HTTP (no database needed).

The server's unauth paths (/v1/health) and the authorization gate (missing
keys -> 401, before any DB lookup) are exercised over a real socket on an
ephemeral port.
"""

from __future__ import annotations

import http.client
import json
import threading

from job_market_intel.api.server import serve_api


def _request(port: int, path: str, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        return resp.status, json.loads(body or "{}")
    finally:
        conn.close()


def test_health_endpoint_is_open():
    server = serve_api(port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, payload = _request(port, "/v1/health")
        assert status == 200
        assert payload == {"status": "ok"}
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_authorized_endpoints_reject_missing_keys_before_db():
    server = serve_api(port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path in ("/v1/jobs/summary", "/v1/skills/demand", "/v1/ml/benchmark", "/v1/nope"):
            status, payload = _request(port, path)
            assert status == 401, path
            assert "Unauthorized" in payload.get("error", "")
    finally:
        server.shutdown()
        thread.join(timeout=5)
