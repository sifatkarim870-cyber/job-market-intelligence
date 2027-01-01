"""Phase 2B.2: scraper_logs writer + stale failed_scrapes resolver tests.

The scraper_logs table existed but had no writer (a gap found in the audit);
these tests cover both the in-process writer method's SQL/context shape and
the resolve script's dry-run behaviour. No live DB or network required.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
from unittest.mock import Mock

from job_market_intel.scrapers.html_scraper.pipeline import HtmlScraperPipelineRunResult

REPO = pathlib.Path(__file__).resolve().parents[3]
RESOLVE = REPO / "scripts" / "resolve_stale_failed_scrapes.py"


class _FakeSession:
    """Records executed SQL statements + params without a database."""

    def __init__(self):
        self.calls: list[tuple] = []

    def execute(self, stmt, params):
        self.calls.append((str(stmt), dict(params)))
        return Mock()


def _result(**kw):
    return HtmlScraperPipelineRunResult(
        raw_count=kw.get("raw", 3),
        parsed_count=kw.get("parsed", 3),
        validation_passed=kw.get("passed", True),
        cleaned_count=kw.get("cleaned", 3),
        issues=kw.get("issues", []),
        fetch_failures=kw.get("fetch", 0),
    )


def test_write_scraper_log_inserts_level_and_context():
    from job_market_intel.scrapers.html_scraper import pipeline as mod

    session = _FakeSession()
    result = _result(passed=False, issues=["Zero raw links"], fetch=2)
    mod.HtmlScraperPipeline._write_scraper_log(
        session, session_id=7, source_id=42, result=result, report=Mock(passed=False)
    )
    assert len(session.calls) == 1
    sql, params = session.calls[0]
    assert "INSERT INTO ops.scraper_logs" in sql
    assert params["sid"] == 7
    assert params["level"] == "warning"  # lowercase enum per schema CHECK
    assert "validation=failed" in params["msg"]
    ctx = json.loads(params["ctx"])
    assert ctx["source_id"] == 42
    assert ctx["validation_passed"] is False
    assert ctx["fetch_failures"] == 2


def test_write_scraper_log_info_on_success():
    from job_market_intel.scrapers.html_scraper import pipeline as mod

    session = _FakeSession()
    mod.HtmlScraperPipeline._write_scraper_log(
        session, session_id=1, source_id=2, result=_result(), report=Mock(passed=True)
    )
    _, params = session.calls[0]
    assert params["level"] == "info"
    assert "validation=passed" in params["msg"]


def test_write_scraper_log_skips_without_session():
    """session_id is NOT NULL in the schema, so no session -> no log row."""
    from job_market_intel.scrapers.html_scraper import pipeline as mod

    session = _FakeSession()
    mod.HtmlScraperPipeline._write_scraper_log(
        session, session_id=None, source_id=2, result=_result(), report=Mock(passed=True)
    )
    assert session.calls == []


def _load_resolve():
    spec = importlib.util.spec_from_file_location("resolve_stale_failed_scrapes_under_test", RESOLVE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ResolveConn:
    def __init__(self):
        self.executed: list[tuple] = []
        self.effective_rows: object = [(7,), (8,)]  # RETURNING session_id rows

    def execute(self, stmt, params=None):
        self.executed.append((str(stmt), params))
        return Mock(scalar_one=lambda: 50, rowcount=50, fetchall=lambda: self.effective_rows)

    def commit(self):
        pass


class _ResolveEngine:
    def __init__(self, conn):
        self._conn = conn

    def connect(self):
        return _ResolveCtx(self._conn)


class _ResolveCtx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *a):
        return False


def test_resolve_dry_run_uses_before_date(monkeypatch, capsys):
    mod = _load_resolve()
    conn = _ResolveConn()
    monkeypatch.setattr(mod, "create_engine", lambda dsn: _ResolveEngine(conn))
    rc = mod.main(["--dsn", "postgresql://x", "--before", "2026-12-15"])
    assert rc == 0
    kinds = [s for s, _ in conn.executed]
    assert any("SELECT count(*)" in s for s in kinds)
    assert not any("UPDATE ops.failed_scrapes" in s for s in kinds)
    assert "50" in capsys.readouterr().out


def test_resolve_apply_runs_update_and_writes_log(monkeypatch):
    mod = _load_resolve()
    conn = _ResolveConn()
    monkeypatch.setattr(mod, "create_engine", lambda dsn: _ResolveEngine(conn))
    rc = mod.main(["--dsn", "postgresql://x", "--before", "2026-12-15", "--apply"])
    assert rc == 0
    kinds = "\n".join(s for s, _ in conn.executed)
    assert "UPDATE ops.failed_scrapes" in kinds
    assert "INSERT INTO ops.scraper_logs" in kinds
