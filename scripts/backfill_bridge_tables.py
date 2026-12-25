"""Populate / reconcile the P1.11 job-derived bridge tables from ``core.jobs``.

P1.11 decided the four empty bridge tables as follows:

* ``bridge.job_benefits`` -- POPULATED. Every job carrying a non-empty
  ``core.jobs.benefits_normalized`` string (the 9-tag taxonomy produced by
  ``cleaning.qualification_mappers.extract_normalized_benefits``) gets one
  ``bridge.job_benefits`` row per canonical benefit through the deterministic
  ``BENEFIT_TAG_TO_NAMES`` map (``dental_vision`` -> Dental + Vision
  Insurance; ``wellness_perks`` -> the ``Wellness Perks`` row added by
  ``migrations/p1_11_bridge_tables.sql``). Rows are derived, not re-extracted:
  the stored tag string is the source of truth, so the bridge cannot disagree
  with it.
* ``bridge.job_categories_map`` -- POPULATED as the primary-category
  projection of ``core.jobs.job_category_id`` (``is_primary = true``). No
  secondary-category data exists anywhere in the corpus, so the map carries
  one row per categorised job; the table remains the home for multi-label
  categories if a future source provides them.
* ``bridge.job_languages`` and ``bridge.company_industries`` -- RETIRED and
  dropped by the migration (no language-requirement/proficiency source; no
  industry data: ``ref.industries``, ``industry_id`` and
  ``primary_industry_id`` are empty, raw payloads discarded).

This script reconciles both populated tables against ``core.jobs`` in one
transaction: it deletes rows that no longer match the job's current category
or tag set and inserts missing rows. Re-running it is a no-op.

``--dry-run`` builds the exact expected benefit mapping in a temporary table
and reports expected / existing / missing / stale counts without writing.
``--apply`` performs the deletes and inserts and verifies zero missing/stale
rows remain.

Usage:
    python scripts/backfill_bridge_tables.py --dry-run
    python scripts/backfill_bridge_tables.py --apply
"""

from __future__ import annotations

import argparse
import sys

from loguru import logger
from sqlalchemy import Connection, text

from job_market_intel.cleaning.qualification_mappers import BENEFIT_TAG_TO_NAMES
from job_market_intel.db import get_engine

#: The 10 canonical benefit names the map can ever emit (9 tags, dental_vision
#: emits two). Used for the preflight check that the migration has run.
CANONICAL_BENEFIT_NAMES: tuple[str, ...] = tuple(
    dict.fromkeys(name for names in BENEFIT_TAG_TO_NAMES.values() for name in names)
)

_BENEFITS_COUNTS_SQL = """
WITH expected AS (
    SELECT DISTINCT j.job_id, j.posting_date, rb.benefit_id
    FROM core.jobs j
    CROSS JOIN LATERAL unnest(string_to_array(j.benefits_normalized, ',')) AS t(tag)
    JOIN _benefit_tag_map m ON m.tag = btrim(t.tag)
    JOIN ref.benefits rb ON rb.benefit_name = m.benefit_name
    WHERE j.benefits_normalized IS NOT NULL AND btrim(j.benefits_normalized) <> ''
)
SELECT
    (SELECT count(*) FROM expected) AS expected_rows,
    (SELECT count(*) FROM bridge.job_benefits) AS existing_rows,
    (SELECT count(*) FROM expected e
      WHERE NOT EXISTS (
          SELECT 1 FROM bridge.job_benefits b
          WHERE b.job_id = e.job_id AND b.benefit_id = e.benefit_id
      )) AS missing_rows,
    (SELECT count(*) FROM bridge.job_benefits b
      WHERE NOT EXISTS (
          SELECT 1 FROM expected e
          WHERE e.job_id = b.job_id AND e.benefit_id = b.benefit_id
      )) AS stale_rows
"""

_BENEFITS_INSERT_SQL = """
INSERT INTO bridge.job_benefits (job_id, posting_date, benefit_id)
SELECT DISTINCT j.job_id, j.posting_date, rb.benefit_id
FROM core.jobs j
CROSS JOIN LATERAL unnest(string_to_array(j.benefits_normalized, ',')) AS t(tag)
JOIN _benefit_tag_map m ON m.tag = btrim(t.tag)
JOIN ref.benefits rb ON rb.benefit_name = m.benefit_name
WHERE j.benefits_normalized IS NOT NULL AND btrim(j.benefits_normalized) <> ''
ON CONFLICT (job_id, benefit_id) DO NOTHING
"""

#: Deletes bridge rows whose job's *current* tag string no longer maps to that
#: benefit (including jobs with NULL/empty tags or unknown tags). Written
#: against ``core.jobs`` directly rather than a snapshot CTE so a concurrently
#: folded-in job that already has correct bridge rows is never treated stale.
_BENEFITS_DELETE_SQL = """
DELETE FROM bridge.job_benefits b
USING core.jobs j
WHERE b.job_id = j.job_id
  AND NOT EXISTS (
      SELECT 1
      FROM unnest(string_to_array(j.benefits_normalized, ',')) AS t(tag)
      JOIN _benefit_tag_map m ON m.tag = btrim(t.tag)
      JOIN ref.benefits rb ON rb.benefit_name = m.benefit_name
      WHERE rb.benefit_id = b.benefit_id
  )
"""

_CATEGORIES_COUNTS_SQL = """
SELECT
    (SELECT count(*) FROM core.jobs WHERE job_category_id IS NOT NULL) AS expected_rows,
    (SELECT count(*) FROM bridge.job_categories_map) AS existing_rows,
    (SELECT count(*) FROM core.jobs j
      WHERE j.job_category_id IS NOT NULL
        AND NOT EXISTS (
            SELECT 1 FROM bridge.job_categories_map b
            WHERE b.job_id = j.job_id
              AND b.job_category_id = j.job_category_id
              AND b.posting_date = j.posting_date
              AND b.is_primary
        )) AS missing_rows,
    (SELECT count(*) FROM bridge.job_categories_map b
      JOIN core.jobs j ON j.job_id = b.job_id
      WHERE b.job_category_id IS DISTINCT FROM j.job_category_id
         OR b.posting_date IS DISTINCT FROM j.posting_date
         OR b.is_primary IS NOT TRUE) AS stale_rows
"""

_CATEGORIES_DELETE_SQL = """
DELETE FROM bridge.job_categories_map b
USING core.jobs j
WHERE b.job_id = j.job_id
  AND (b.job_category_id IS DISTINCT FROM j.job_category_id
       OR b.posting_date IS DISTINCT FROM j.posting_date
       OR b.is_primary IS NOT TRUE)
"""

_CATEGORIES_INSERT_SQL = """
INSERT INTO bridge.job_categories_map (job_id, posting_date, job_category_id, is_primary)
SELECT j.job_id, j.posting_date, j.job_category_id, true
FROM core.jobs j
WHERE j.job_category_id IS NOT NULL
ON CONFLICT (job_id, job_category_id) DO NOTHING
"""


def _prepare(conn: Connection) -> list[str]:
    """Create the temp tag->benefit map and return any missing ref.benefits rows."""
    conn.execute(
        text(
            "CREATE TEMP TABLE IF NOT EXISTS _benefit_tag_map ("
            "tag text NOT NULL, benefit_name text NOT NULL) ON COMMIT DROP"
        )
    )
    conn.execute(text("DELETE FROM _benefit_tag_map"))
    conn.execute(
        text("INSERT INTO _benefit_tag_map (tag, benefit_name) VALUES (:tag, :benefit_name)"),
        [{"tag": tag, "benefit_name": name} for tag, names in BENEFIT_TAG_TO_NAMES.items() for name in names],
    )
    present = {
        row[0]
        for row in conn.execute(
            text("SELECT benefit_name FROM ref.benefits WHERE benefit_name = ANY(CAST(:names AS text[]))"),
            {"names": list(CANONICAL_BENEFIT_NAMES)},
        ).all()
    }
    return sorted(set(CANONICAL_BENEFIT_NAMES) - present)


def _counts(conn: Connection, sql: str) -> dict[str, int]:
    row = conn.execute(text(sql)).mappings().one()
    return {key: int(row[key]) for key in ("expected_rows", "existing_rows", "missing_rows", "stale_rows")}


def _log_counts(label: str, benefits: dict[str, int], categories: dict[str, int]) -> None:
    logger.info(
        "{}: bridge.job_benefits expected={:,} existing={:,} missing={:,} stale={:,}",
        label,
        benefits["expected_rows"],
        benefits["existing_rows"],
        benefits["missing_rows"],
        benefits["stale_rows"],
    )
    logger.info(
        "{}: bridge.job_categories_map expected={:,} existing={:,} missing={:,} stale={:,}",
        label,
        categories["expected_rows"],
        categories["existing_rows"],
        categories["missing_rows"],
        categories["stale_rows"],
    )


def backfill(conn: Connection, *, apply: bool) -> int:
    """Reconcile the two job-derived bridge tables inside the caller's
    transaction; return 0 on success. The caller owns BEGIN/COMMIT, which lets
    integration tests run it inside their rolled-back connection."""
    missing_names = _prepare(conn)
    if missing_names:
        logger.error(
            "ref.benefits lacks {} canonical benefit row(s) ({}); apply "
            "migrations/p1_11_bridge_tables.sql before running this backfill",
            len(missing_names),
            ", ".join(missing_names),
        )
        return 1

    before_benefits = _counts(conn, _BENEFITS_COUNTS_SQL)
    before_categories = _counts(conn, _CATEGORIES_COUNTS_SQL)
    _log_counts("before", before_benefits, before_categories)

    if not apply:
        logger.info("--dry-run: nothing written")
        return 0

    deleted_benefits = int(conn.execute(text(_BENEFITS_DELETE_SQL)).rowcount or 0)
    inserted_benefits = int(conn.execute(text(_BENEFITS_INSERT_SQL)).rowcount or 0)
    deleted_categories = int(conn.execute(text(_CATEGORIES_DELETE_SQL)).rowcount or 0)
    inserted_categories = int(conn.execute(text(_CATEGORIES_INSERT_SQL)).rowcount or 0)

    after_benefits = _counts(conn, _BENEFITS_COUNTS_SQL)
    after_categories = _counts(conn, _CATEGORIES_COUNTS_SQL)
    _log_counts("after", after_benefits, after_categories)
    logger.info(
        "applied: job_benefits deleted={:,} inserted={:,}; job_categories_map deleted={:,} inserted={:,}",
        deleted_benefits,
        inserted_benefits,
        deleted_categories,
        inserted_categories,
    )

    remaining = (
        after_benefits["missing_rows"]
        + after_benefits["stale_rows"]
        + after_categories["missing_rows"]
        + after_categories["stale_rows"]
    )
    if remaining:
        logger.error("reconcile incomplete: {} missing/stale row(s) remain", remaining)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")
    engine = get_engine()
    # One transaction for the whole reconcile (the temp tag map is ON COMMIT
    # DROP); dry-run executes only reads and rolls the temp table away.
    with engine.begin() as conn:
        return backfill(conn, apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
