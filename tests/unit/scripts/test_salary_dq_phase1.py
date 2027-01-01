"""Phase 1.1/1.2: salary-validity flag + DQ scorecard report tests.

Covers the P1.1 quarantine predicate (salary_is_valid), the DQ scorecard
report generation (fetch-less pure render), and that the load path wiring is
syntactically consistent. No database or network required.
"""

from __future__ import annotations

import datetime as _dt

from job_market_intel.normalization.salary_standardization import salary_is_valid


class TestSalaryIsValidFlag:
    def test_valid_when_disclosed_and_positive(self):
        assert salary_is_valid(
            salary_disclosed=True, normalized_min_usd=10.0, normalized_max_usd=20.0, is_salary_outlier=False
        )

    def test_invalid_when_not_disclosed(self):
        assert not salary_is_valid(
            salary_disclosed=False, normalized_min_usd=10.0, normalized_max_usd=20.0, is_salary_outlier=False
        )

    def test_invalid_when_null_bound(self):
        assert not salary_is_valid(
            salary_disclosed=True, normalized_min_usd=None, normalized_max_usd=20.0, is_salary_outlier=False
        )
        assert not salary_is_valid(
            salary_disclosed=True, normalized_min_usd=10.0, normalized_max_usd=None, is_salary_outlier=False
        )

    def test_invalid_when_nonpositive_bound(self):
        assert not salary_is_valid(
            salary_disclosed=True, normalized_min_usd=0.0, normalized_max_usd=20.0, is_salary_outlier=False
        )
        assert not salary_is_valid(
            salary_disclosed=True, normalized_min_usd=-5.0, normalized_max_usd=20.0, is_salary_outlier=False
        )

    def test_invalid_when_outlier(self):
        assert not salary_is_valid(
            salary_disclosed=True, normalized_min_usd=10.0, normalized_max_usd=2_000_000.0, is_salary_outlier=True
        )


def _make_publish_module():
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[3] / "scripts" / "publish_dq_scorecard.py"
    spec = importlib.util.spec_from_file_location("publish_dq_scorecard_under_test", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_publish_dq_scorecard_render(tmp_path):
    mod = _make_publish_module()
    rows = [
        {
            "source_code": "alpha",
            "source_name": "Alpha Jobs",
            "jobs_total": 100,
            "title_matched": 80,
            "category_set": 60,
            "industry_set": 0,
            "country_set": 70,
            "dates_source": 75,
            "skills_set": 55,
            "has_description": 90,
            "salary_rows": 40,
            "salary_disclosed": 40,
            "salary_valid": 34,
            "dup_flagged": 2,
        },
        {
            "source_code": "beta",
            "source_name": "Beta",
            "jobs_total": 50,
            "title_matched": 25,
            "category_set": 10,
            "industry_set": 0,
            "country_set": 50,
            "dates_source": 25,
            "skills_set": 5,
            "has_description": 40,
            "salary_rows": 10,
            "salary_disclosed": 10,
            "salary_valid": 5,
            "dup_flagged": 0,
        },
    ]
    generated_at = _dt.datetime(2027, 1, 1, tzinfo=_dt.UTC).isoformat()
    md, snapshot = mod.render(rows, generated_at)
    assert "# Data Quality Scorecard" in md
    assert "| alpha " in md and "| beta " in md
    assert md.count("|") > 20  # header + corpus rates + a per-source row
    assert snapshot["totals"]["jobs_total"] == 150
    assert snapshot["totals"]["salary_valid"] == 39
    assert snapshot["sources"] == rows
    # render never divides by zero even with a zero-disclosed source
    md2, _ = mod.render([{**rows[0], "salary_disclosed": 0}], generated_at)
    assert "0%" in md2
