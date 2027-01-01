"""Dataset loaders and strict temporal splitting for ML pipelines."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

#: P3.1 sample definition: a salary row is kept only when BOTH normalized
#: annual USD bounds fall inside this window. The old loader filtered the
#: minimum alone, so an over-$1M (schema-flagged outlier) or absurd row could
#: still enter the dataset through ``normalized_annual_max_usd`` -- including
#: the $312M baseline outlier.
SALARY_MIN_USD = 1_000.0
SALARY_MAX_USD = 1_000_000.0


def load_salary_dataset(
    session: Session,
    *,
    min_date: date = date(2024, 1, 1),
    limit: int | None = None,
    min_salary: float = SALARY_MIN_USD,
    max_salary: float = SALARY_MAX_USD,
    max_date: date | None = None,
) -> pd.DataFrame:
    """Load deduplicated, USD-normalized salary postings from PostgreSQL.

    Sample definition (P3.1, documented so consumers know exactly what they
    get; Phase 5.4 adds ``max_date``):

    * deduplicated: ``j.is_duplicate_of IS NULL``;
    * a real posting: ``title_classification_status <> 'excluded_non_job'``;
    * disclosed pay with a normalized annual figure:
      ``salary_disclosed = true`` and ``normalized_annual_min_usd IS NOT NULL``;
    * **both** normalized USD bounds inside ``[min_salary, max_salary]``
      (default 1,000–1,000,000), so an unbounded or over-threshold
      ``normalized_annual_max_usd`` cannot leak in; ``is_salary_outlier`` rows
      are excluded as a belt-and-suspenders guard;
    * ``posting_date >= min_date``;
    * ``posting_date <= max_date`` (Phase 5.4, default today). The corpus
      contains **future-dated postings**; ``most_recent`` sampling must not
      select them because they are not yet "observed" (the 2026-12-29
      benchmark's 25k window reached 2027-02-01 -- a real sample defect).

    When ``limit`` is set, the sample is the **most recent** ``limit``
    postings (``ORDER BY posting_date DESC``), not the oldest: the old
    loader's descending-pagination bug returned the oldest 25k rows for
    ``limit=25000``.

    The returned frame is sorted ascending by ``posting_date``/``job_id`` and
    carries ``annual_mid_usd`` for regression targets.
    """
    if min_salary <= 0:
        raise ValueError("min_salary must be > 0")
    if max_salary <= min_salary:
        raise ValueError("max_salary must be > min_salary")
    limit_n = int(limit) if limit is not None else None
    if limit_n is not None and limit_n < 1:
        raise ValueError("limit must be >= 1")
    max_date = max_date or date.today()
    if max_date < min_date:
        raise ValueError("max_date must be >= min_date")

    recent = limit_n is not None
    order = "j.posting_date DESC, j.job_id DESC" if recent else "j.posting_date ASC, j.job_id ASC"
    limit_sql = f"LIMIT {limit_n}" if recent else ""
    rows = (
        session.execute(
            text(
                f"""
            SELECT
                j.job_id,
                j.posting_date,
                COALESCE(NULLIF(trim(j.job_title_en), ''), trim(j.job_title)) AS title,
                COALESCE(c.iso_code_2, 'UNK') AS country_code,
                COALESCE(rwt.label, 'Unspecified') AS remote_work_type,
                COALESCE(et.label, 'Unspecified') AS employment_type,
                COALESCE(el.label, 'Unspecified') AS experience_level,
                COALESCE(j.experience_years_min, 0) AS experience_years_min,
                COALESCE(j.is_managerial, false)::int AS is_managerial,
                sal.normalized_annual_min_usd::float8 AS annual_min_usd,
                COALESCE(sal.normalized_annual_max_usd, sal.normalized_annual_min_usd)::float8 AS annual_max_usd,
                COALESCE((
                    SELECT string_agg(sk.skill_name, ' | ' ORDER BY sk.skill_name)
                    FROM bridge.job_skills bjs
                    JOIN ref.skills sk ON sk.skill_id = bjs.skill_id
                    WHERE bjs.job_id = j.job_id AND bjs.posting_date = j.posting_date
                ), '') AS skills_text
            FROM core.jobs j
            JOIN salary.job_salaries sal
              ON sal.job_id = j.job_id AND sal.posting_date = j.posting_date
            LEFT JOIN ref.locations l ON l.location_id = j.location_id
            LEFT JOIN ref.countries c ON c.country_id = l.country_id
            LEFT JOIN ref.remote_work_types rwt ON rwt.remote_work_type_id = j.remote_work_type_id
            LEFT JOIN ref.employment_types et ON et.employment_type_id = j.employment_type_id
            LEFT JOIN ref.experience_levels el ON el.experience_level_id = j.experience_level_id
            WHERE j.is_duplicate_of IS NULL
              AND COALESCE(j.title_classification_status, '') <> 'excluded_non_job'
              AND j.posting_date >= :min_date
              AND j.posting_date <= :max_date
              AND sal.salary_disclosed = true
              AND sal.normalized_annual_min_usd IS NOT NULL
              AND sal.normalized_annual_min_usd BETWEEN :min_salary AND :max_salary
              AND COALESCE(sal.normalized_annual_max_usd, sal.normalized_annual_min_usd)
                  BETWEEN :min_salary AND :max_salary
              AND NOT sal.is_salary_outlier
            ORDER BY {order}
            {limit_sql}
            """
            ),
            {
                "min_date": min_date,
                "max_date": max_date,
                "min_salary": min_salary,
                "max_salary": max_salary,
            },
        )
        .mappings()
        .all()
    )

    df = pd.DataFrame([dict(r) for r in rows])
    if df.empty:
        return df
    df = df.sort_values(["posting_date", "job_id"], kind="mergesort").reset_index(drop=True)
    df["annual_mid_usd"] = (df["annual_min_usd"] + df["annual_max_usd"]) / 2.0
    return df


def temporal_train_val_test_split(
    df: pd.DataFrame,
    *,
    date_col: str = "posting_date",
    val_frac: float = 0.15,
    test_frac: float = 0.15,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Chronologically split ``df`` into ``(train, val, test)`` without leakage.

    Splits are anchored on whole ``date_col`` values, so a single posting date
    never straddles two splits: the boundary index is the first date at which
    the cumulative row counts reach the target sizes. This closes a small
    leakage hole in the old row-index split, where rows sharing a ``posting_date``
    could fall on both sides of a boundary.
    """
    if not (0.0 < val_frac < 0.5 and 0.0 < test_frac < 0.5 and val_frac + test_frac < 0.9):
        raise ValueError("Invalid val_frac / test_frac")
    if df.empty:
        return df.copy(), df.copy(), df.copy()

    ordered = df.sort_values([date_col, "job_id"], kind="mergesort").reset_index(drop=True)
    n = len(ordered)
    target_test = max(1, int(round(n * test_frac)))
    target_val = max(1, int(round(n * val_frac)))
    target_train = max(1, n - target_val - target_test)

    dates = ordered[date_col].to_numpy()
    unique_dates, counts = np.unique(dates, return_counts=True)
    cum = np.cumsum(counts)

    # With too few distinct dates (or one giant date), an anchored split would
    # degenerate; fall back to the plain row-index chronological split.
    if len(unique_dates) < 3:
        n_test = max(1, int(round(n * test_frac)))
        n_val = max(1, int(round(n * val_frac)))
        n_train = max(1, n - n_val - n_test)
        train = ordered.iloc[:n_train].copy()
        val = ordered.iloc[n_train : n_train + n_val].copy()
        test = ordered.iloc[n_train + n_val :].copy()
        return train, val, test

    # Boundary index (into ``unique_dates``) such that dates[:i] hold at least
    # ``target`` rows; walk forward so each split keeps >= 1 distinct date when
    # the data allows it.
    def _boundary(target: int) -> int:
        idx = int(np.searchsorted(cum, target, side="left"))
        return max(1, min(idx, len(unique_dates) - 1))

    train_dates_end = _boundary(target_train)
    val_dates_end = _boundary(target_train + target_val)

    ordered["_p27_split"] = np.where(
        np.isin(dates, unique_dates[:train_dates_end]),
        0,
        np.where(np.isin(dates, unique_dates[train_dates_end:val_dates_end]), 1, 2),
    )
    train = ordered.loc[ordered["_p27_split"] == 0].drop(columns="_p27_split").copy()
    val = ordered.loc[ordered["_p27_split"] == 1].drop(columns="_p27_split").copy()
    test = ordered.loc[ordered["_p27_split"] == 2].drop(columns="_p27_split").copy()
    return train, val, test
