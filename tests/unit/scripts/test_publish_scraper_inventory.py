"""Phase 2A.1: scraper inventory report generation tests (no DB required).

Covers the pieces of scripts/publish_scraper_inventory.py that do not need a
live database: direct-test-reference matching (including underscore codes),
registry parsing, and the readonly render. DB-backed behavior is exercised by
running the script read-only against the live corpus (see docs plan 2A.1).
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "publish_scraper_inventory.py"


def _load():
    spec = importlib.util.spec_from_file_location("publish_scraper_inventory_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mod():
    return _load()


def test_test_refs_matches_underscore_codes(mod, tmp_path):
    """'test_acbar_jobs.py' must count as a direct ref for acbar_jobs."""
    codes = {"acbar_jobs", "remoteok", "greenhouse", "myjob", "occ_com_mx"}
    fake = tmp_path / "tests"
    (fake / "unit" / "scrapers" / "greenhouse").mkdir(parents=True)
    (fake / "unit" / "scrapers" / "greenhouse" / "test_parser.py").write_text("", encoding="utf-8")
    (fake / "unit" / "scrapers" / "remoteok").mkdir(parents=True)
    (fake / "unit" / "scrapers" / "remoteok" / "test_remoteok.py").write_text("", encoding="utf-8")
    (fake / "unit" / "validation").mkdir(parents=True)
    (fake / "unit" / "validation" / "test_acbar_jobs_validator.py").write_text("", encoding="utf-8")
    (fake / "unit" / "validation" / "test_myjob_cleaner.py").write_text("", encoding="utf-8")

    saved = mod.TESTS_DIR
    mod.TESTS_DIR = fake
    try:
        refs = mod._test_refs(codes)
    finally:
        mod.TESTS_DIR = saved

    assert "acbar_jobs" in refs  # test_acbar_jobs_validator.py
    assert "remoteok" in refs  # per-source dir
    assert "greenhouse" in refs  # per-source dir with test_parser.py
    assert "myjob" in refs  # test_myjob_cleaner.py
    assert "occ_com_mx" not in refs  # no match


def test_render_has_signoff_table(mod):
    sources = [
        {
            "code": "demo",
            "group": "api",
            "enabled": True,
            "script": "scripts/run_demo_scraper.py",
            "runner_ok": True,
            "timeout_min": 10,
            "max_env": "DEMO_MAX",
            "has_direct_test": True,
            "db_rows": 120,
            "dup_flag_rows": 1,
            "last_scraped": "2026-12-31 20:00:00+00:00",
            "stale_gt_30d": False,
            "sla_breached_gt_7_d": False,
            "bespoke_package": True,
        }
    ]
    summary = {
        "generated_at": "2027-01-01T00:00:00Z",
        "registry_total": 1,
        "enabled": 1,
        "disabled": 0,
        "runner_missing": [],
        "bespoke_without_direct_test": ["occ_com_mx"],
        "stale_gt_30d_enabled": [],
        "sla_breached_enabled": ["occ_com_mx"],
        "zero_db_rows_enabled": [],
        "db_only_no_registry": [],
        "registry_only_no_rows": [],
    }
    md = mod.render(sources, summary)
    assert "# Scraper Inventory (Phase 2A.1)" in md
    assert "demo" in md
    assert "| demo |" in md
    assert "occ_com_mx" in md  # flagged
    assert "Generic-engine sources" in md  # caveat row
    assert "| 120 |" in md
    assert "Missing runner script | 0 |" in md
    assert "SLA>7d" in md
