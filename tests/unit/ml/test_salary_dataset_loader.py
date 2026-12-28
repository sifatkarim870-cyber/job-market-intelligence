"""P3.1 unit tests for the salary dataset loader.

The loader's SQL filters are asserted against a fake session (string-level
contract checks) plus the pure post-processing; the temporal split's
"no posting date straddles a boundary" property is asserted on synthetic
data. The live row-count/outlier stats are verified separately as evidence.
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from job_market_intel.ml.datasets import (
    SALARY_MAX_USD,
    SALARY_MIN_USD,
    load_salary_dataset,
    temporal_train_val_test_split,
)


class _FakeResult:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows: list[dict]):
        self._rows = rows
        self.last_sql = ""
        self.last_params: dict | None = None

    def execute(self, stmt, params=None):
        self.last_sql = str(stmt)
        self.last_params = params
        import re

        m = re.search(r"LIMIT\s+(\d+)", self.last_sql, flags=re.IGNORECASE)
        rows = self._rows[: int(m.group(1))] if m else self._rows
        return _FakeResult(rows)


def _row(job_id: int, posting_date: date, annual_min: float, annual_max: float | None = None) -> dict:
    annual_max = annual_max if annual_max is not None else annual_min
    return {
        "job_id": job_id,
        "posting_date": posting_date,
        "title": "Data Engineer",
        "country_code": "US",
        "remote_work_type": "Remote",
        "employment_type": "Full-time",
        "experience_level": "Senior",
        "experience_years_min": 3,
        "is_managerial": 0,
        "annual_min_usd": annual_min,
        "annual_max_usd": annual_max,
        "skills_text": "python",
    }


def test_sql_bounds_both_min_and_max_and_excludes_non_job():
    session = _FakeSession([_row(1, date(2026, 12, 1), 50_000)])
    df = load_salary_dataset(session)
    sql = session.last_sql
    assert "normalized_annual_min_usd IS NOT NULL" in sql
    assert "normalized_annual_min_usd BETWEEN :min_salary AND :max_salary" in sql
    assert (
        "COALESCE(sal.normalized_annual_max_usd, sal.normalized_annual_min_usd)\n                  BETWEEN" in sql
        or ("COALESCE(sal.normalized_annual_max_usd" in sql and "BETWEEN :min_salary AND :max_salary" in sql)
    )
    assert "NOT sal.is_salary_outlier" in sql
    assert "excluded_non_job" in sql
    assert session.last_params["min_salary"] == SALARY_MIN_USD
    assert session.last_params["max_salary"] == SALARY_MAX_USD
    assert not df.empty and len(df) == 1


def test_limit_selects_most_recent_rows_not_oldest():
    rows = [_row(i, date(2026, 1, 1) + timedelta(days=i), 50_000 + i) for i in range(6)]
    session = _FakeSession(list(reversed(rows)))  # newest first, as DESC would return
    df = load_salary_dataset(session, limit=4)
    assert "ORDER BY j.posting_date DESC, j.job_id DESC" in session.last_sql
    assert "LIMIT 4" in session.last_sql
    assert len(df) == 4
    # returned frame is re-sorted ascending
    assert df["posting_date"].is_monotonic_increasing

    session_full = _FakeSession(rows)
    load_salary_dataset(session_full)
    assert "ORDER BY j.posting_date ASC, j.job_id ASC" in session_full.last_sql
    assert "LIMIT" not in session_full.last_sql


def test_result_is_sorted_and_carries_annual_mid_usd():
    rows = [
        _row(1, date(2026, 12, 1), 100_000, 150_000),
        _row(2, date(2026, 11, 1), 80_000),
        _row(3, date(2026, 10, 1), 60_000, 90_000),
    ]
    df = load_salary_dataset(_FakeSession(rows), limit=10)
    assert list(df["posting_date"]) == [date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)]
    assert list(df["annual_mid_usd"]) == [75_000.0, 80_000.0, 125_000.0]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_salary": 0},
        {"min_salary": 1_000_000, "max_salary": 1_000},
        {"limit": 0},
    ],
)
def test_invalid_parameters_are_rejected(kwargs):
    with pytest.raises(ValueError):
        load_salary_dataset(_FakeSession([]), **kwargs)


def test_split_never_straddles_a_posting_date():
    # Two rows per date across 45 dates -> tight date boundaries matter.
    rows = []
    for i in range(45):
        d = date(2026, 1, 1) + timedelta(days=i)
        rows.append(_row(i, d, 60_000))
        rows.append(_row(1000 + i, d, 70_000))
    df = pd.DataFrame(rows)
    train, val, test = temporal_train_val_test_split(df)

    def _dates(frame) -> set:
        return set(frame["posting_date"])

    td, vd, tst = _dates(train), _dates(val), _dates(test)
    assert td.isdisjoint(vd) and (td | vd).isdisjoint(tst)
    assert train["posting_date"].max() <= val["posting_date"].min()
    assert val["posting_date"].max() <= test["posting_date"].min()
    assert len(train) > 0 and len(val) > 0 and len(test) > 0
