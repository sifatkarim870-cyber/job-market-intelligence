"""Collapse the 1,435 duplicate natural-key groups created by the date fallback.

Before 2026-11-08, an undated posting was stamped with ``date.today()`` on every
scrape. Because ``posting_date`` is part of ``uq_jobs_source_natural_key``, each
re-scrape inserted a new row for the same ``(source_id, source_job_id)``. The
live corpus has 1,435 such groups / 3,488 rows.

This script:

1. picks one canonical row per group -- a publisher date beats a scrape-date
   fallback, then the earliest first scrape, then the lowest job_id;
2. moves the children that matter (salary history, audit changes, bridge skill
   links, and a missing canonical salary) onto the canonical row;
3. writes an archive of every deleted job + description + salary to JSONL;
4. deletes the duplicate rows (children cascade);
5. verifies zero groups remain.

Usage:
    python scripts/dedup_jobs.py --dry-run
    python scripts/dedup_jobs.py --archive corpus_backup/dedup_2026-11-08.jsonl
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys

from loguru import logger
from sqlalchemy import create_engine, text

LOCAL_DSN = "postgresql+psycopg://app_user:changeme@localhost:5432/job_market_intelligence"

RANKED = """
CREATE TEMP TABLE dup_map ON COMMIT DROP AS
WITH ranked AS (
    SELECT j.job_id, j.posting_date, j.source_id, j.source_job_id,
           row_number() OVER (
               PARTITION BY j.source_id, j.source_job_id
               ORDER BY (j.posting_date <> j.first_scraped_at::date) DESC,
                        j.first_scraped_at ASC, j.job_id ASC
           ) AS rn
      FROM core.jobs j
)
SELECT d.job_id     AS dup_id,
       d.posting_date AS dup_date,
       k.job_id     AS keep_id,
       k.posting_date AS keep_date,
       d.source_id,
       d.source_job_id
  FROM ranked d
  JOIN ranked k
    ON k.source_id = d.source_id
   AND k.source_job_id = d.source_job_id
   AND k.rn = 1
 WHERE d.rn > 1
"""


def _counts(conn) -> dict[str, int]:
    row = (
        conn.execute(
            text(
                """
            SELECT (SELECT count(*) FROM dup_map) AS dup_rows,
                   (SELECT count(DISTINCT (source_id, source_job_id)) FROM dup_map) AS groups,
                   (SELECT count(*) FROM dup_map m
                      JOIN salary.job_salaries d
                        ON d.job_id = m.dup_id AND d.posting_date = m.dup_date
                     WHERE d.salary_min IS NOT NULL OR d.salary_max IS NOT NULL) AS dup_salary_amounts,
                   (SELECT count(*) FROM dup_map m
                      JOIN salary.salary_history h
                        ON h.job_id = m.dup_id AND h.posting_date = m.dup_date) AS salary_history,
                   (SELECT count(*) FROM dup_map m
                      JOIN audit.job_field_changes a
                        ON a.job_id = m.dup_id AND a.posting_date = m.dup_date) AS audit_changes,
                   (SELECT count(*) FROM dup_map m
                      JOIN bridge.job_skills s
                        ON s.job_id = m.dup_id AND s.posting_date = m.dup_date) AS skill_links
            """
            )
        )
        .mappings()
        .one()
    )
    return {k: int(v) for k, v in row.items()}


def _archive(conn, path: pathlib.Path) -> int:
    rows = conn.execute(
        text(
            """
            SELECT m.dup_id, m.dup_date, m.keep_id, m.keep_date,
                   m.source_id, m.source_job_id,
                   row_to_json(j)::text AS job_json,
                   row_to_json(d)::text AS description_json,
                   row_to_json(s)::text AS salary_json
              FROM dup_map m
              JOIN core.jobs j
                ON j.job_id = m.dup_id AND j.posting_date = m.dup_date
              LEFT JOIN core.job_descriptions d
                ON d.job_id = m.dup_id AND d.posting_date = m.dup_date
              LEFT JOIN salary.job_salaries s
                ON s.job_id = m.dup_id AND s.posting_date = m.dup_date
             ORDER BY m.dup_id
            """
        )
    ).all()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            record = {
                "duplicate_job_id": row.dup_id,
                "duplicate_posting_date": str(row.dup_date),
                "kept_job_id": row.keep_id,
                "kept_posting_date": str(row.keep_date),
                "source_id": row.source_id,
                "source_job_id": row.source_job_id,
                "job": json.loads(row.job_json),
                "description": json.loads(row.description_json) if row.description_json else None,
                "salary": json.loads(row.salary_json) if row.salary_json else None,
                "archived_at": dt.datetime.now(dt.UTC).isoformat(),
            }
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=LOCAL_DSN)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--archive",
        type=pathlib.Path,
        default=pathlib.Path(__file__).resolve().parents[1]
        / "corpus_backup"
        / f"dedup_{dt.datetime.now(dt.UTC):%Y%m%d}.jsonl",
    )
    args = parser.parse_args(argv)

    engine = create_engine(args.dsn)
    with engine.begin() as conn:
        conn.execute(text(RANKED))
        before = _counts(conn)
        logger.info("duplicate map: {}", before)
        if before["dup_rows"] == 0:
            logger.info("nothing to deduplicate")
            return 0

        if args.dry_run:
            logger.info("--dry-run: no archive written, nothing updated or deleted")
            return 0

        archived = _archive(conn, args.archive)
        logger.info("archived {:,} duplicate rows to {}", archived, args.archive)

        # A missing canonical salary is the only child-data gap measured
        # (1 group of 1,435); copy it before the duplicate row is deleted.
        merged_salary = conn.execute(
            text(
                """
                UPDATE salary.job_salaries k
                   SET salary_min = d.salary_min,
                       salary_max = d.salary_max,
                       currency_id = d.currency_id,
                       pay_period = d.pay_period,
                       salary_disclosed = d.salary_disclosed,
                       normalized_annual_min_usd = d.normalized_annual_min_usd,
                       normalized_annual_max_usd = d.normalized_annual_max_usd,
                       updated_at = now()
                  FROM dup_map m
                  JOIN salary.job_salaries d
                    ON d.job_id = m.dup_id AND d.posting_date = m.dup_date
                 WHERE k.job_id = m.keep_id AND k.posting_date = m.keep_date
                   AND k.salary_min IS NULL AND k.salary_max IS NULL
                   AND (d.salary_min IS NOT NULL OR d.salary_max IS NOT NULL)
                """
            )
        ).rowcount

        # Repoint non-cascading history/audit rows before the parent delete.
        history = conn.execute(
            text(
                """
                UPDATE salary.salary_history h
                   SET job_id = m.keep_id, posting_date = m.keep_date
                  FROM dup_map m
                 WHERE h.job_id = m.dup_id AND h.posting_date = m.dup_date
                """
            )
        ).rowcount
        audit = conn.execute(
            text(
                """
                UPDATE audit.job_field_changes a
                   SET job_id = m.keep_id, posting_date = m.keep_date
                  FROM dup_map m
                 WHERE a.job_id = m.dup_id AND a.posting_date = m.dup_date
                """
            )
        ).rowcount

        skills = conn.execute(
            text(
                """
                INSERT INTO bridge.job_skills
                    (job_id, posting_date, skill_id, requirement_type,
                     confidence_score, extracted_by)
                SELECT m.keep_id, m.keep_date, s.skill_id, s.requirement_type,
                       s.confidence_score, s.extracted_by
                  FROM dup_map m
                  JOIN bridge.job_skills s
                    ON s.job_id = m.dup_id AND s.posting_date = m.dup_date
                ON CONFLICT DO NOTHING
                """
            )
        ).rowcount

        deleted = conn.execute(
            text(
                """
                DELETE FROM core.jobs j
                 USING dup_map m
                 WHERE j.job_id = m.dup_id AND j.posting_date = m.dup_date
                """
            )
        ).rowcount

        remaining = conn.execute(
            text(
                """
                SELECT count(*) FROM (
                    SELECT 1 FROM core.jobs
                     GROUP BY source_id, source_job_id HAVING count(*) > 1
                ) x
                """
            )
        ).scalar_one()

        logger.info(
            "deleted {:,} rows; salary merged {:,}; history {:,}; audit {:,}; "
            "skill links {:,}; duplicate groups remaining: {}",
            deleted,
            merged_salary,
            history,
            audit,
            skills,
            remaining,
        )
        if remaining:
            raise SystemExit(f"dedup incomplete: {remaining} duplicate groups remain")
    return 0


if __name__ == "__main__":
    sys.exit(main())
