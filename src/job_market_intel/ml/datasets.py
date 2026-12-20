"""Dataset loaders and strict temporal splitting for ML pipelines."""

from __future__ import annotations

from datetime import date

import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session


def load_salary_dataset(
    session: Session,
    *,
    min_date: date = date(2024, 1, 1),
    limit: int | None = None,
) -> pd.DataFrame:
    """Load deduplicated, USD-normalized salary postings from PostgreSQL.

    Filters to ``is_duplicate_of IS NULL``, ``salary_disclosed = true``,
    ``normalized_annual_min_usd > 0``, and ``posting_date >= min_date``.
    """
    limit_sql = f"LIMIT {int(limit)}" if limit is not None else ""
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
              AND sal.salary_disclosed = true
              AND sal.normalized_annual_min_usd IS NOT NULL
              AND sal.normalized_annual_min_usd BETWEEN 1000 AND 1000000
            ORDER BY j.posting_date ASC, j.job_id ASC
            {limit_sql}
            """
            ),
            {"min_date": min_date},
        )
        .mappings()
        .all()
    )

    df = pd.DataFrame([dict(r) for r in rows])
    if df.empty:
        return df
    df["annual_mid_usd"] = (df["annual_min_usd"] + df["annual_max_usd"]) / 2.0
    return df


def temporal_train_val_test_split(
    df: pd.DataFrame,
    *,
    date_col: str = "posting_date",
    val_frac: float = 0.15,
    test_frac: float = 0.15,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Chronologically split ``df`` into ``(train, val, test)`` without leakage."""
    if not (0.0 < val_frac < 0.5 and 0.0 < test_frac < 0.5 and val_frac + test_frac < 0.9):
        raise ValueError("Invalid val_frac / test_frac")
    if df.empty:
        return df.copy(), df.copy(), df.copy()

    ordered = df.sort_values(date_col, kind="mergesort").reset_index(drop=True)
    n = len(ordered)
    n_test = max(1, int(round(n * test_frac)))
    n_val = max(1, int(round(n * val_frac)))
    n_train = max(1, n - n_val - n_test)

    train = ordered.iloc[:n_train].copy()
    val = ordered.iloc[n_train : n_train + n_val].copy()
    test = ordered.iloc[n_train + n_val :].copy()
    return train, val, test
