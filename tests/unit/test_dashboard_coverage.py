"""P3.8: dashboard query helper + analytics import coverage (no database)."""

from __future__ import annotations

from job_market_intel.analytics import refresh_skill_demand_daily
from job_market_intel.dashboard.queries import DashboardFilters, _build_where
from job_market_intel.dashboard.server import _parse_filters


def test_cached_reuses_within_ttl_and_honours_force(monkeypatch):
    from job_market_intel.dashboard import queries as q

    q._CACHE.clear()
    clock = {"t": 0.0}
    monkeypatch.setattr(q.time, "monotonic", lambda: clock["t"])
    calls: list[int] = []

    def fn() -> int:
        calls.append(len(calls))
        return 42

    assert q._cached(("key",), 10.0, fn) == 42
    assert q._cached(("key",), 10.0, fn) == 42
    assert len(calls) == 1  # second hit served from cache

    assert q._cached(("key",), 10.0, fn, force=True) == 42
    assert len(calls) == 2  # force bypasses cache

    clock["t"] = 15.0  # past TTL
    assert q._cached(("key",), 10.0, fn) == 42
    assert len(calls) == 3


def test_build_where_emits_sql_and_params():
    filters = DashboardFilters(
        days=30, country="US", source="remoteok", language="en", remote_type="Remote", experience_level="Senior"
    )
    where, params = _build_where(filters)
    assert where.startswith("WHERE ")
    assert "j.first_scraped_at >= NOW() - (:days * INTERVAL '1 day')" in where
    assert ":country" in where and ":source" in where and ":language" in where
    assert params == {
        "days": 30,
        "country": "US",
        "source": "remoteok",
        "language": "en",
        "remote_type": "Remote",
        "experience_level": "Senior",
    }


def test_build_where_skips_all_and_handles_null_language():
    where, params = _build_where(DashboardFilters(days=0))
    assert where == "" and params == {}
    where, params = _build_where(DashboardFilters(days=0, language="__NULL__"))
    assert "language_code IS NULL" in where
    assert "language" not in params


def test_parse_filters_defaults_and_force():
    filters, force = _parse_filters({})
    assert filters.days == 30
    assert filters.country == "ALL"
    assert force is False

    filters, force = _parse_filters({"days": ["7"], "country": ["US"], "force": ["1"]})
    assert filters.days == 7 and filters.country == "US"
    assert force is True

    filters, force = _parse_filters({"days": ["not-a-number"]})
    assert filters.days == 30


def test_dashboard_filters_cache_key_is_full_and_stable():
    a = DashboardFilters(days=7, country="US")
    b = DashboardFilters(days=7, country="US")
    c = DashboardFilters(days=30, country="US")
    assert a.cache_key("overview") == b.cache_key("overview")
    assert a.cache_key("overview") != a.cache_key("salary")
    assert a.cache_key("overview") != c.cache_key("overview")


def test_analytics_module_exposes_refresh_entrypoint():
    assert callable(refresh_skill_demand_daily)


def test_get_ml_benchmark_summary_reads_or_reports_not_run(monkeypatch, tmp_path):
    import json

    from job_market_intel.dashboard import queries as q

    # REPORTS_DIR is anchored to the module (CWD-independent, Phase 2B.4);
    # redirect it to tmp_path for this test.
    monkeypatch.setattr(q, "REPORTS_DIR", tmp_path)
    artifact = tmp_path / "ml_artifacts" / "salary_benchmark.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(json.dumps({"best_model": "hist_gbrt"}), encoding="utf-8")

    assert q.get_ml_benchmark_summary() == {"best_model": "hist_gbrt"}

    artifact.unlink()
    assert q.get_ml_benchmark_summary() == {"status": "not_run", "results": []}
