"""Deduplicate cross-partition (source_id, source_job_id) rows in core.jobs.

PostgreSQL range-partitioned tables (partitioned by ``posting_date``) cannot
enforce a global ``UNIQUE (source_id, source_job_id)`` constraint without
including ``posting_date``. When a board refreshes a posting's date, or when CI
shards are merged with a shifted ``posting_date``, the same
``(source_id, source_job_id)`` can land in multiple monthly partitions.

This script:
1. Ranks each ``(source_id, source_job_id)`` group, keeping the most recently
   scraped / latest-dated / highest-``job_id`` row as the winner.
2. Re-points ``core.jobs.is_duplicate_of``, ``salary.salary_history``,
   ``audit.job_status_history``, ``audit.job_field_changes``, and non-colliding
   ``bridge.job_skills`` rows from loser ``job_id``s to the winner.
3. Deletes loser rows from ``bridge.job_skills``, ``salary.job_salaries``,
   ``core.job_descriptions``, and ``core.jobs``.

Usage:
    python scripts/dedup_source_natural_keys.py --dry-run
    python scripts/dedup_source_natural_keys.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Connection

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.db.engine import get_engine


def count_duplicate_groups(conn: Connection) -> tuple[int, int]:
    """Return ``(duplicate_group_count, extra_row_count)``."""
    row = conn.execute(
        text(
            """
            SELECT COUNT(*) AS groups, COALESCE(SUM(cnt - 1), 0) AS extra_rows
            FROM (
                SELECT source_id, source_job_id, COUNT(*) AS cnt
                FROM core.jobs
                GROUP BY source_id, source_job_id
                HAVING COUNT(*) > 1
            ) t
            """
        )
    ).one()
    return int(row[0]), int(row[1])


def deduplicate_source_keys(
    conn: Connection, *, dry_run: bool = True, batch_limit: int | None = None
) -> dict[str, int]:
    """Merge child references and delete cross-partition duplicate rows."""
    groups, extra = count_duplicate_groups(conn)
    if groups == 0:
        return {"groups": 0, "losers_deleted": 0}

    if dry_run:
        return {"groups": groups, "losers_would_delete": extra}

    limit_clause = f"LIMIT {int(batch_limit)}" if batch_limit else ""
    conn.execute(
        text(
            f"""
            CREATE TEMP TABLE _dup_map ON COMMIT DROP AS
            WITH target_groups AS (
                SELECT source_id, source_job_id
                FROM core.jobs
                GROUP BY source_id, source_job_id
                HAVING COUNT(*) > 1
                {limit_clause}
            ),
            ranked AS (
                SELECT
                    j.job_id,
                    j.source_id,
                    j.source_job_id,
                    j.posting_date,
                    j.last_scraped_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY j.source_id, j.source_job_id
                        ORDER BY
                            j.last_scraped_at DESC NULLS LAST,
                            j.posting_date DESC NULLS LAST,
                            j.job_id DESC
                    ) AS rn
                FROM core.jobs j
                JOIN target_groups tg
                  ON tg.source_id = j.source_id AND tg.source_job_id = j.source_job_id
            ),
            winners AS (
                SELECT source_id, source_job_id, job_id AS winner_id, posting_date AS winner_date
                FROM ranked
                WHERE rn = 1
            )
            SELECT
                r.job_id AS loser_id,
                r.posting_date AS loser_date,
                w.winner_id,
                w.winner_date
            FROM ranked r
            JOIN winners w
              ON w.source_id = r.source_id AND w.source_job_id = r.source_job_id
            WHERE r.rn > 1
            """
        )
    )
    conn.execute(text("CREATE INDEX ON _dup_map (loser_id)"))

    repointed_dup = conn.execute(
        text(
            """
            UPDATE core.jobs j
            SET is_duplicate_of = m.winner_id
            FROM _dup_map m
            WHERE j.is_duplicate_of = m.loser_id
              AND j.job_id <> m.winner_id
            """
        )
    ).rowcount

    # Migrate non-colliding skills from losers to winners.
    migrated_skills = conn.execute(
        text(
            """
            INSERT INTO bridge.job_skills (
                job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by
            )
            SELECT DISTINCT ON (m.winner_id, bs.skill_id)
                m.winner_id, m.winner_date, bs.skill_id, bs.requirement_type, bs.confidence_score, bs.extracted_by
            FROM bridge.job_skills bs
            JOIN _dup_map m ON m.loser_id = bs.job_id
            ON CONFLICT DO NOTHING
            """
        )
    ).rowcount

    deleted_skills = conn.execute(
        text("DELETE FROM bridge.job_skills bs USING _dup_map m WHERE bs.job_id = m.loser_id")
    ).rowcount

    repointed_sal_hist = conn.execute(
        text(
            "UPDATE salary.salary_history s "
            "SET job_id = m.winner_id, posting_date = m.winner_date "
            "FROM _dup_map m WHERE s.job_id = m.loser_id AND s.posting_date = m.loser_date"
        )
    ).rowcount

    repointed_stat_hist = conn.execute(
        text(
            "UPDATE audit.job_status_history a "
            "SET job_id = m.winner_id, posting_date = m.winner_date "
            "FROM _dup_map m WHERE a.job_id = m.loser_id AND a.posting_date = m.loser_date"
        )
    ).rowcount

    repointed_field_chg = conn.execute(
        text(
            "UPDATE audit.job_field_changes f "
            "SET job_id = m.winner_id, posting_date = m.winner_date "
            "FROM _dup_map m WHERE f.job_id = m.loser_id AND f.posting_date = m.loser_date"
        )
    ).rowcount

    deleted_salaries = conn.execute(
        text(
            """
            DELETE FROM salary.job_salaries sal
            USING _dup_map m
            WHERE sal.job_id = m.loser_id AND sal.posting_date = m.loser_date
            """
        )
    ).rowcount

    deleted_descriptions = conn.execute(
        text(
            """
            DELETE FROM core.job_descriptions jd
            USING _dup_map m
            WHERE jd.job_id = m.loser_id AND jd.posting_date = m.loser_date
            """
        )
    ).rowcount

    deleted_jobs = conn.execute(
        text(
            """
            DELETE FROM core.jobs j
            USING _dup_map m
            WHERE j.job_id = m.loser_id AND j.posting_date = m.loser_date
            """
        )
    ).rowcount

    return {
        "groups": groups,
        "repointed_is_duplicate_of": int(repointed_dup or 0),
        "migrated_skills": int(migrated_skills or 0),
        "deleted_skills": int(deleted_skills or 0),
        "repointed_salary_history": int(repointed_sal_hist or 0),
        "repointed_status_history": int(repointed_stat_hist or 0),
        "repointed_field_changes": int(repointed_field_chg or 0),
        "deleted_salaries": int(deleted_salaries or 0),
        "deleted_descriptions": int(deleted_descriptions or 0),
        "losers_deleted": int(deleted_jobs or 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    eng = get_engine()
    if args.dry_run:
        with eng.connect() as conn:
            summary = deduplicate_source_keys(conn, dry_run=True)
    else:
        total_deleted = 0
        batches = 0
        while True:
            with eng.begin() as conn:
                batch_summary = deduplicate_source_keys(conn, dry_run=False, batch_limit=200)
            deleted_now = batch_summary.get("losers_deleted", 0)
            total_deleted += deleted_now
            if deleted_now == 0:
                break
            batches += 1
            logger.info("Batch {} deleted {} duplicate rows (total={})", batches, deleted_now, total_deleted)
        with eng.connect() as conn:
            remaining_groups, remaining_extra = count_duplicate_groups(conn)
        summary = {
            "batches": batches,
            "losers_deleted": total_deleted,
            "remaining_groups": remaining_groups,
            "remaining_extra_rows": remaining_extra,
        }

    logger.info("dedup_source_natural_keys summary: {}", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
