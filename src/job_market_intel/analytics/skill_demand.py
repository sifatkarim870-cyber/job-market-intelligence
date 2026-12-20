"""Daily skill-demand aggregation into ``analytics.skill_demand_daily``."""

from __future__ import annotations

from datetime import date

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session


def refresh_skill_demand_daily(
    session: Session,
    *,
    min_date: date = date(2024, 1, 1),
) -> int:
    """Aggregate deduplicated daily skill demand by (skill_id, stat_date, country_id).

    Computes ``job_count`` and ``pct_of_total_postings`` per ``(stat_date, country_id)``
    over non-duplicate jobs (``is_duplicate_of IS NULL``) with a resolved
    ``country_id``, and upserts into ``analytics.skill_demand_daily``.
    """
    result = session.execute(
        text(
            """
            WITH daily_totals AS (
                SELECT
                    j.posting_date AS stat_date,
                    l.country_id,
                    COUNT(*)::numeric AS total_postings
                FROM core.jobs j
                JOIN ref.locations l ON l.location_id = j.location_id
                WHERE j.is_duplicate_of IS NULL
                  AND j.posting_date >= :min_date
                  AND l.country_id IS NOT NULL
                GROUP BY j.posting_date, l.country_id
            ),
            daily_skills AS (
                SELECT
                    bs.skill_id,
                    j.posting_date AS stat_date,
                    l.country_id,
                    COUNT(DISTINCT j.job_id)::integer AS job_count
                FROM bridge.job_skills bs
                JOIN core.jobs j
                  ON j.job_id = bs.job_id AND j.posting_date = bs.posting_date
                JOIN ref.locations l ON l.location_id = j.location_id
                WHERE j.is_duplicate_of IS NULL
                  AND j.posting_date >= :min_date
                  AND l.country_id IS NOT NULL
                GROUP BY bs.skill_id, j.posting_date, l.country_id
            )
            INSERT INTO analytics.skill_demand_daily (
                skill_id, stat_date, country_id, job_count, pct_of_total_postings
            )
            SELECT
                ds.skill_id,
                ds.stat_date,
                ds.country_id,
                ds.job_count,
                ROUND((ds.job_count::numeric / NULLIF(dt.total_postings, 0)), 5)
            FROM daily_skills ds
            JOIN daily_totals dt
              ON dt.stat_date = ds.stat_date AND dt.country_id = ds.country_id
            ON CONFLICT (skill_id, stat_date, country_id) DO UPDATE SET
                job_count = EXCLUDED.job_count,
                pct_of_total_postings = EXCLUDED.pct_of_total_postings
            """
        ),
        {"min_date": min_date},
    )
    upserted = int(result.rowcount or 0)  # type: ignore[attr-defined]
    logger.info("Refreshed analytics.skill_demand_daily: {} rows upserted.", upserted)
    return upserted
