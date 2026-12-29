"""P5.1: source registry classification buckets."""

from __future__ import annotations

from datetime import date

from job_market_intel.registry.source_reconcile import SourceRow, build_report, classify


def _row(
    code, *, enabled=True, group="html", db_rows=0, db_active=True, last_row_date=None, site_json=True, in_config=True
):
    return SourceRow(
        code=code,
        enabled=enabled,
        group=group,
        db_rows=db_rows,
        db_active=db_active,
        last_row_date=last_row_date,
        site_json=site_json,
        in_config=in_config,
    )


def test_buckets():
    assert classify(_row("a", db_rows=5)) == "active"
    assert classify(_row("b", db_rows=5, enabled=False)) == "disabled_but_active"
    assert classify(_row("c", db_rows=0, site_json=True)) == "dormant_enabled"
    assert classify(_row("d", db_rows=0, site_json=False)) == "config_only"
    assert classify(_row("e", db_rows=0, enabled=False)) == "disabled_zero_row"
    assert classify(_row("f", db_rows=3, in_config=False)) == "db_only"


def test_build_report_counts_and_archive_candidates():
    rows = [
        _row("active1", db_rows=2),
        _row("active2", db_rows=2),
        _row("dorm", db_rows=0),
        _row("legacy", db_rows=9, enabled=False),
        _row("missing", db_rows=0, site_json=False),
        _row("dbonly", db_rows=3, in_config=False),
    ]
    report = build_report(rows, as_of=date(2026, 12, 30))
    assert report["counts"]["active"] == 2
    assert report["counts"]["dormant_enabled"] == 1
    assert report["counts"]["config_only"] == 1
    assert report["counts"]["disabled_but_active"] == 1
    assert report["counts"]["db_only"] == 1
    cands = report["archive_candidates"]
    assert cands["dormant_enabled"] == ["dorm"]
    assert cands["config_only"] == ["missing"]
    assert cands["db_only"] == ["dbonly"]
    # never archives an active source
    assert all(code != "active1" for values in cands.values() for code in values)
