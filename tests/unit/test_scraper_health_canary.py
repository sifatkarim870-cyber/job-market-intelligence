"""Phase 2B.4: get_scraper_health canary + logs integration tests.

Patches get_engine with a fake connection so no live DB is involved; the
canary reader globs the (real) reports dir, so the shape is validated without
a network.
"""

from __future__ import annotations

from unittest.mock import Mock

from job_market_intel.dashboard import queries as q


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalar_one(self):
        return self._rows[0] if self._rows else 0


class _FakeConn:
    def __init__(self, session_rows, failure_rows, stale, log_rows):
        self._session_rows = session_rows
        self._failure_rows = failure_rows
        self._stale = stale
        self._log_rows = log_rows

    def execute(self, stmt, params=None):
        s = " ".join(str(stmt).split())
        if "scraping_sessions" in s and "WHERE status = 'running'" in s:
            return _FakeResult([self._stale])
        if "failed_scrapes" in s:
            return _FakeResult(self._failure_rows)
        if "scraper_logs" in s:
            return _FakeResult(self._log_rows)
        return _FakeResult(self._session_rows)


def test_scraper_health_shape_with_canary_and_logs(monkeypatch):
    conn = _FakeConn(
        session_rows=[("completed", 5), ("partial", 1)],
        failure_rows=[("fetch_error", None, 3)],
        stale=1,
        log_rows=[("info", "scrape validation=passed", "2027-01-01 00:00:00+00:00")],
    )
    eng = Mock()
    eng.connect.return_value.__enter__ = lambda self: conn  # noqa: ARG005
    eng.connect.return_value.__exit__ = lambda *a: False
    monkeypatch.setattr(q, "get_engine", lambda: eng)

    out = q.get_scraper_health(force=True)
    assert out["session_statuses"] == {"completed": 5, "partial": 1}
    assert out["stale_running_sessions"] == 1
    assert out["unresolved_failures"][0]["error_type"] == "fetch_error"
    # 2B.4 additions (canary + logs readers return regardless of report presence)
    assert "latest_canary" in out
    assert "present" in out["latest_canary"]
    assert out["recent_scraper_logs"][0]["level"] == "info"
    assert out["recent_scraper_logs"][0]["message"].startswith("scrape validation=")
