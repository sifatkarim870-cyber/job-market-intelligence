"""Clean up hallucinated/mis-tagged no_match rows and apply instant Stage-2 matches.

1. Clears old NLLB-600M EU-regulation hallucinated job_title_en values regardless
   of translated_by so they can be re-translated cleanly.
2. Re-tags high-precision Dutch/German/French postings that were mis-labeled as
   language_code='en' (e.g. '(m/v/d)', '(m/w/d)', '(h/f)', 'technieker', etc.)
   and clears their untranslated job_title_en.
3. Runs fast Stage-2 exact / core-exact lookup against ref.normalized_job_titles
   for all remaining title_classification_status='no_match' rows.

Usage:
    uv run --no-sync python scripts/cleanup_no_match_titles.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from loguru import logger

from job_market_intel.normalization.title_classification import (
    DEFAULT_CLASSIFIED_BY,
    clean_title,
    extract_core_title,
)

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _local_dsn() -> str:
    """Resolve the local database DSN from the environment (or repo .env)."""
    dsn = os.environ.get("LOCAL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("Set LOCAL_DATABASE_URL or DATABASE_URL (or provide .env) before running this script")
    return dsn.replace("postgresql+psycopg://", "postgresql://", 1)


def main() -> int:
    with psycopg.connect(_local_dsn()) as conn:
        with conn.cursor() as cur:
            # 1. Clear all remaining EU-regulation hallucinations
            cur.execute(
                """
                UPDATE core.jobs
                SET job_title_en = NULL,
                    translated_by = NULL,
                    title_classification_status = NULL,
                    normalized_title_id = NULL,
                    normalized_title_confidence = NULL,
                    title_classified_by = NULL,
                    updated_at = now()
                WHERE job_title_en ILIKE '%Commission shall%'
                   OR job_title_en ILIKE 'The Commission has%'
                   OR job_title_en ILIKE 'The following information%'
                   OR job_title_en ILIKE 'The following conditions%'
                   OR job_title_en ILIKE 'The following is a list%'
                   OR job_title_en ILIKE 'The following is the list%'
                """
            )
            halluc_cleared = cur.rowcount

            # 2. Re-tag high-precision mis-labeled 'en' rows to nl / de / fr
            retag_rules = [
                (
                    "nl",
                    r"(\(m/v/d\)|\(m/v\)|technieker|schrijnwerker|medewerker|regio |werkplaats|"
                    r"administratief|verkoop|magazijn|boekhouder|verkoper|monteur)",
                ),
                ("de", r"\((m/w/d|f/m/d|w/m/d|m/f/d)\)"),
                ("fr", r"\(h/f\)"),
            ]
            retagged = 0
            for lang, pattern in retag_rules:
                cur.execute(
                    """
                    UPDATE core.jobs
                    SET language_code = %s,
                        job_title_en = NULL,
                        translated_by = NULL,
                        title_classification_status = NULL,
                        normalized_title_id = NULL,
                        normalized_title_confidence = NULL,
                        title_classified_by = NULL,
                        updated_at = now()
                    WHERE title_classification_status = 'no_match'
                      AND language_code = 'en'
                      AND job_title ~* %s
                    """,
                    (lang, pattern),
                )
                retagged += cur.rowcount

            # 3. Fast Stage-2 exact / core-exact lookup on remaining no_match rows
            tax = {
                r[1].strip().lower(): r[0]
                for r in cur.execute(
                    "SELECT normalized_title_id, normalized_title FROM ref.normalized_job_titles"
                ).fetchall()
            }
            rows = cur.execute(
                """
                SELECT job_id, posting_date, COALESCE(job_title_en, job_title)
                FROM core.jobs
                WHERE title_classification_status = 'no_match'
                  AND COALESCE(job_title_en, job_title) IS NOT NULL
                """
            ).fetchall()

            updates: list[tuple[int, float, int, object]] = []
            for jid, pd, raw_title in rows:
                ct = clean_title(raw_title).lower()
                if not ct:
                    continue
                if ct in tax:
                    updates.append((tax[ct], 1.0, jid, pd))
                else:
                    core = extract_core_title(ct)
                    if core in tax:
                        updates.append((tax[core], 0.95, jid, pd))

            if updates:
                cur.execute(
                    """
                    CREATE TEMP TABLE stage2_title_hits (
                        normalized_title_id integer,
                        confidence numeric(4,2),
                        job_id bigint,
                        posting_date date
                    ) ON COMMIT DROP
                    """
                )
                with cur.copy(
                    "COPY stage2_title_hits (normalized_title_id, confidence, job_id, posting_date) FROM STDIN"
                ) as cp:
                    for row in updates:
                        cp.write_row(row)

                cur.execute(
                    """
                    UPDATE core.jobs j
                    SET normalized_title_id = s.normalized_title_id,
                        title_classification_status = 'matched',
                        normalized_title_confidence = s.confidence,
                        title_classified_by = %s,
                        updated_at = now()
                    FROM stage2_title_hits s
                    WHERE j.job_id = s.job_id
                      AND j.posting_date = s.posting_date
                    """,
                    (DEFAULT_CLASSIFIED_BY,),
                )
                stage2_matched = cur.rowcount
            else:
                stage2_matched = 0

        conn.commit()
        counts = conn.execute(
            """
            SELECT title_classification_status, count(*)
            FROM core.jobs
            GROUP BY 1
            ORDER BY 2 DESC
            """
        ).fetchall()
    logger.info(
        "Cleared {} hallucinated rows, retagged {} mis-labeled en rows, Stage-2 matched {} no_match rows.",
        halluc_cleared,
        retagged,
        stage2_matched,
    )
    logger.info("Updated status_counts: {}", counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
