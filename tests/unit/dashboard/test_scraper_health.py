"""Unit tests for scraper health dashboard queries."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from job_market_intel.dashboard import queries


def test_get_scraper_health_aggregates_ops_tables() -> None:
    mock_conn = MagicMock()
    mock_conn.execute.return_value.all.side_effect = [
        [("completed", 6359), ("running", 653)],  # session statuses
        [("fetch_error", None, 50)],  # unresolved failures
        [("info", "scrape validation=passed", "2027-01-01 00:00:00+00:00")],  # recent logs (2B.4)
    ]
    mock_conn.execute.return_value.scalar_one.return_value = 653

    mock_engine = MagicMock()
    mock_engine.connect.return_value.__enter__.return_value = mock_conn

    with patch.object(queries, "get_engine", return_value=mock_engine):
        data = queries.get_scraper_health(stale_hours=6, force=True)

    assert data["session_statuses"] == {"completed": 6359, "running": 653}
    assert data["stale_running_sessions"] == 653
    assert data["unresolved_failures"] == [{"error_type": "fetch_error", "http_status": None, "count": 50}]
    # Phase 2B.4 additions (canary reader is CWD-independent; logs are surfaced)
    assert "latest_canary" in data and "present" in data["latest_canary"]
    assert data["recent_scraper_logs"] == [
        {"level": "info", "message": "scrape validation=passed", "logged_at": "2027-01-01 00:00:00+00:00"}
    ]


def test_reap_stale_scraping_sessions_dry_run() -> None:
    mock_conn = MagicMock()
    mock_conn.execute.return_value.scalar_one.return_value = 653
    mock_engine = MagicMock()
    mock_engine.connect.return_value.__enter__.return_value = mock_conn

    with patch.object(queries, "get_engine", return_value=mock_engine):
        res = queries.reap_stale_scraping_sessions(stale_hours=6, dry_run=True)

    assert res == {"dry_run": True, "stale_hours": 6, "would_reap": 653, "reaped": 0}
