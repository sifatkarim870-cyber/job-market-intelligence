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
   ``bridge.*`` rows from loser ``job_id``s to the winner; missing winner salary
   data is filled from the loser before deletion.
3. Deletes loser rows from ``bridge.*``, ``salary.job_salaries``,
   ``core.job_descriptions``, and ``core.jobs``.

``--dry-run`` builds the exact duplicate map and a JSON report listing every
affected loser/winner row and every child/FK row (``--report PATH``); it makes
no changes. ``--apply`` runs the same mapping in batches.

Usage:
    python scripts/dedup_source_natural_keys.py --dry-run --report report.json
    python scripts/dedup_source_natural_keys.py --apply
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
from pathlib import Path

from loguru import logger
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.db.engine import get_engine

#: Child tables whose rows are re-pointed (or deleted) when a loser is removed.
FK_TABLES = (
    "core.jobs.is_duplicate_of",
    "core.jobs.winner_self_reference",
    "salary.salary_history",
    "audit.job_status_history",
    "audit.job_field_changes",
    "bridge.job_skills",
    "bridge.job_benefits",
    "bridge.job_languages",
    "bridge.job_categories_map",
    "salary.job_salaries",
    "core.job_descriptions",
)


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


def _create_dup_map(conn: Connection, batch_limit: int | None = None) -> None:
    """Materialise the winner/loser mapping in temp table ``_dup_map``."""
    limit_clause = f"LIMIT {int(batch_limit)}" if batch_limit else ""
    conn.execute(text("DROP TABLE IF EXISTS _dup_map"))
    conn.execute(
        text(
            f"""
            CREATE TEMP TABLE _dup_map ON COMMIT DROP AS
            WITH target_groups AS (
                SELECT source_id, source_job_id
                FROM core.jobs
                GROUP BY source_id, source_job_id
                HAVING COUNT(*) > 1
                ORDER BY source_id, source_job_id
                {limit_clause}
            ),
            ranked AS (
                SELECT
                    j.job_id,
                    j.source_id,
                    j.source_job_id,
                    j.posting_date,
                    j.posting_date_source,
                    j.first_scraped_at,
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
                SELECT
                    source_id, source_job_id, job_id AS winner_id, posting_date AS winner_date,
                    last_scraped_at AS winner_last_scraped_at,
                    posting_date_source AS winner_date_source
                FROM ranked
                WHERE rn = 1
            )
            SELECT
                r.source_id,
                r.source_job_id,
                r.job_id AS loser_id,
                r.posting_date AS loser_date,
                r.last_scraped_at AS loser_last_scraped_at,
                r.posting_date_source AS loser_date_source,
                w.winner_id,
                w.winner_date,
                w.winner_last_scraped_at,
                w.winner_date_source
            FROM ranked r
            JOIN winners w
              ON w.source_id = r.source_id AND w.source_job_id = r.source_job_id
            WHERE r.rn > 1
            """
        )
    )
    conn.execute(text("CREATE INDEX ON _dup_map (loser_id)"))
    conn.execute(text("CREATE INDEX ON _dup_map (winner_id)"))


def _fetch_report(conn: Connection) -> dict:
    """Collect exact affected rows grouped by child/FK table."""

    def rows(sql: str) -> list[dict]:
        return [dict(r) for r in conn.execute(text(sql)).mappings().all()]

    dup_map = rows(
        """
        SELECT source_id, source_job_id, winner_id, winner_date, winner_last_scraped_at,
               winner_date_source, loser_id, loser_date, loser_last_scraped_at, loser_date_source
        FROM _dup_map
        ORDER BY source_id, source_job_id, loser_id
        """
    )
    affected = {
        "core.jobs.is_duplicate_of": rows(
            """
            SELECT j.job_id, j.posting_date, j.is_duplicate_of AS old_target,
                   m.winner_id AS new_target, m.loser_id
            FROM core.jobs j
            JOIN _dup_map m ON j.is_duplicate_of = m.loser_id
            WHERE j.job_id <> m.winner_id
            ORDER BY j.job_id, j.posting_date
            """
        ),
        "core.jobs.winner_self_reference": rows(
            """
            SELECT j.job_id, j.posting_date, j.is_duplicate_of AS old_target, m.loser_id
            FROM core.jobs j
            JOIN _dup_map m
              ON j.job_id = m.winner_id AND j.posting_date = m.winner_date
             AND j.is_duplicate_of = m.loser_id
            ORDER BY j.job_id, j.posting_date
            """
        ),
        "salary.salary_history": rows(
            """
            SELECT s.salary_history_id, s.job_id AS loser_id, s.posting_date AS loser_date,
                   m.winner_id, m.winner_date
            FROM salary.salary_history s
            JOIN _dup_map m ON s.job_id = m.loser_id AND s.posting_date = m.loser_date
            ORDER BY s.salary_history_id
            """
        ),
        "audit.job_status_history": rows(
            """
            SELECT a.history_id, a.job_id AS loser_id, a.posting_date AS loser_date,
                   m.winner_id, m.winner_date
            FROM audit.job_status_history a
            JOIN _dup_map m ON a.job_id = m.loser_id AND a.posting_date = m.loser_date
            ORDER BY a.history_id
            """
        ),
        "audit.job_field_changes": rows(
            """
            SELECT a.change_id, a.job_id AS loser_id, a.posting_date AS loser_date,
                   m.winner_id, m.winner_date
            FROM audit.job_field_changes a
            JOIN _dup_map m ON a.job_id = m.loser_id AND a.posting_date = m.loser_date
            ORDER BY a.change_id
            """
        ),
        "bridge.job_skills": rows(
            """
            SELECT b.job_id AS loser_id, b.posting_date AS loser_date, b.skill_id,
                   b.requirement_type, b.confidence_score, b.extracted_by,
                   m.winner_id, m.winner_date,
                   EXISTS (
                       SELECT 1 FROM bridge.job_skills w
                       WHERE w.job_id = m.winner_id AND w.skill_id = b.skill_id
                         AND w.requirement_type = b.requirement_type
                   ) AS collides
            FROM bridge.job_skills b
            JOIN _dup_map m ON b.job_id = m.loser_id AND b.posting_date = m.loser_date
            ORDER BY b.job_id, b.posting_date, b.skill_id, b.requirement_type
            """
        ),
        "bridge.job_benefits": rows(
            """
            SELECT b.job_id AS loser_id, b.posting_date AS loser_date, b.benefit_id,
                   m.winner_id, m.winner_date,
                   EXISTS (
                       SELECT 1 FROM bridge.job_benefits w
                       WHERE w.job_id = m.winner_id AND w.benefit_id = b.benefit_id
                   ) AS collides
            FROM bridge.job_benefits b
            JOIN _dup_map m ON b.job_id = m.loser_id AND b.posting_date = m.loser_date
            ORDER BY b.job_id, b.posting_date, b.benefit_id
            """
        ),
        "bridge.job_languages": rows(
            """
            SELECT b.job_id AS loser_id, b.posting_date AS loser_date, b.language_id,
                   b.proficiency_level, b.is_required, m.winner_id, m.winner_date,
                   EXISTS (
                       SELECT 1 FROM bridge.job_languages w
                       WHERE w.job_id = m.winner_id AND w.language_id = b.language_id
                   ) AS collides
            FROM bridge.job_languages b
            JOIN _dup_map m ON b.job_id = m.loser_id AND b.posting_date = m.loser_date
            ORDER BY b.job_id, b.posting_date, b.language_id
            """
        ),
        "bridge.job_categories_map": rows(
            """
            SELECT b.job_id AS loser_id, b.posting_date AS loser_date, b.job_category_id,
                   b.is_primary, m.winner_id, m.winner_date,
                   EXISTS (
                       SELECT 1 FROM bridge.job_categories_map w
                       WHERE w.job_id = m.winner_id AND w.job_category_id = b.job_category_id
                   ) AS collides
            FROM bridge.job_categories_map b
            JOIN _dup_map m ON b.job_id = m.loser_id AND b.posting_date = m.loser_date
            ORDER BY b.job_id, b.posting_date, b.job_category_id
            """
        ),
        "salary.job_salaries": rows(
            """
            SELECT s.job_salary_id, s.job_id AS loser_id, s.posting_date AS loser_date,
                   s.salary_min, s.salary_max, s.currency_id, s.pay_period,
                   s.salary_disclosed, s.normalized_annual_min_usd, s.normalized_annual_max_usd,
                   m.winner_id, m.winner_date,
                   EXISTS (
                       SELECT 1 FROM salary.job_salaries w WHERE w.job_id = m.winner_id
                   ) AS winner_has_salary,
                   EXISTS (
                       SELECT 1 FROM salary.job_salaries w
                       WHERE w.job_id = m.winner_id
                         AND (w.salary_min IS NOT NULL OR w.salary_max IS NOT NULL)
                   ) AS winner_has_amount
            FROM salary.job_salaries s
            JOIN _dup_map m ON s.job_id = m.loser_id AND s.posting_date = m.loser_date
            ORDER BY s.job_salary_id
            """
        ),
        "core.job_descriptions": rows(
            """
            SELECT d.job_id AS loser_id, d.posting_date AS loser_date,
                   m.winner_id, m.winner_date,
                   EXISTS (
                       SELECT 1 FROM core.job_descriptions w WHERE w.job_id = m.winner_id
                   ) AS winner_has_description
            FROM core.job_descriptions d
            JOIN _dup_map m ON d.job_id = m.loser_id AND d.posting_date = m.loser_date
            ORDER BY d.job_id, d.posting_date
            """
        ),
    }
    return {"duplicate_map": dup_map, "affected_rows": affected}


def _summary_from_report(report: dict) -> dict[str, int]:
    dup_map = report["duplicate_map"]
    affected = report["affected_rows"]
    skills = affected["bridge.job_skills"]
    benefits = affected["bridge.job_benefits"]
    languages = affected["bridge.job_languages"]
    categories = affected["bridge.job_categories_map"]
    salaries = affected["salary.job_salaries"]
    descriptions = affected["core.job_descriptions"]

    def colliding(items: list[dict]) -> int:
        return sum(1 for row in items if row["collides"])

    def migratable(items: list[dict], key_columns: tuple[str, ...]) -> int:
        keys = {(row["winner_id"], *(row[col] for col in key_columns)) for row in items if not row["collides"]}
        return len(keys)

    salary_by_winner: dict[tuple[int, object], dict[str, bool]] = {}
    for row in salaries:
        key = (row["winner_id"], row["winner_date"])
        info = salary_by_winner.setdefault(
            key,
            {
                "winner_has_salary": bool(row["winner_has_salary"]),
                "winner_has_amount": bool(row["winner_has_amount"]),
                "loser_has_amount": False,
            },
        )
        if row["salary_min"] is not None or row["salary_max"] is not None:
            info["loser_has_amount"] = True
    salary_repointed = sum(1 for info in salary_by_winner.values() if not info["winner_has_salary"])
    salary_amount_merged = sum(
        1
        for info in salary_by_winner.values()
        if info["winner_has_salary"] and not info["winner_has_amount"] and info["loser_has_amount"]
    )
    description_repointed = len(
        {(row["winner_id"], row["winner_date"]) for row in descriptions if not row["winner_has_description"]}
    )
    return {
        "groups": len({(r["source_id"], r["source_job_id"]) for r in dup_map}),
        "extra_rows": len(dup_map),
        "losers": len(dup_map),
        "winners": len({(r["winner_id"], r["winner_date"]) for r in dup_map}),
        "repointed_is_duplicate_of": len(affected["core.jobs.is_duplicate_of"]),
        "cleared_winner_self_references": len(affected["core.jobs.winner_self_reference"]),
        "repointed_salary_history": len(affected["salary.salary_history"]),
        "repointed_status_history": len(affected["audit.job_status_history"]),
        "repointed_field_changes": len(affected["audit.job_field_changes"]),
        "migrated_skills": migratable(skills, ("skill_id", "requirement_type")),
        "colliding_skills": colliding(skills),
        "deleted_skills": len(skills),
        "migrated_benefits": migratable(benefits, ("benefit_id",)),
        "colliding_benefits": colliding(benefits),
        "deleted_benefits": len(benefits),
        "migrated_languages": migratable(languages, ("language_id",)),
        "colliding_languages": colliding(languages),
        "deleted_languages": len(languages),
        "migrated_categories": migratable(categories, ("job_category_id",)),
        "colliding_categories": colliding(categories),
        "deleted_categories": len(categories),
        "loser_salaries_total": len(salaries),
        "loser_salaries_repointed_to_missing_winner": salary_repointed,
        "loser_salary_amounts_merged_into_winner": salary_amount_merged,
        "deleted_salaries": len(salaries) - salary_repointed,
        "loser_descriptions_total": len(descriptions),
        "loser_descriptions_winner_missing": description_repointed,
        "repointed_descriptions": description_repointed,
        "deleted_descriptions": len(descriptions) - description_repointed,
        "losers_deleted": len(dup_map),
    }


def deduplicate_source_keys(
    conn: Connection,
    *,
    dry_run: bool = True,
    batch_limit: int | None = None,
    report_path: pathlib.Path | None = None,
) -> dict[str, int]:
    """Merge child references and delete cross-partition duplicate rows."""
    groups, extra = count_duplicate_groups(conn)
    if groups == 0:
        return {"groups": 0, "losers_deleted": 0, "extra_rows": 0}

    _create_dup_map(conn, batch_limit=batch_limit)
    if dry_run:
        report = _fetch_report(conn)
        summary = _summary_from_report(report)
        if report_path is not None:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "mode": "dry-run",
                "summary": summary,
                "foreign_key_tables": list(FK_TABLES),
                **report,
            }
            report_path.write_text(json.dumps(payload, indent=1, default=str), encoding="utf-8")
        return summary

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
    cleared_self = conn.execute(
        text(
            """
            UPDATE core.jobs j
            SET is_duplicate_of = NULL
            FROM _dup_map m
            WHERE j.job_id = m.winner_id
              AND j.posting_date = m.winner_date
              AND j.is_duplicate_of = m.loser_id
            """
        )
    ).rowcount

    # Migrate non-colliding bridge rows from losers to winners, then delete all
    # loser rows explicitly so the counts are reported before the parent delete.
    migrated_skills = conn.execute(
        text(
            """
            INSERT INTO bridge.job_skills (
                job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by
            )
            SELECT DISTINCT ON (m.winner_id, b.skill_id, b.requirement_type)
                m.winner_id, m.winner_date, b.skill_id, b.requirement_type, b.confidence_score, b.extracted_by
            FROM bridge.job_skills b
            JOIN _dup_map m ON m.loser_id = b.job_id AND m.loser_date = b.posting_date
            ON CONFLICT DO NOTHING
            """
        )
    ).rowcount
    deleted_skills = conn.execute(
        text(
            "DELETE FROM bridge.job_skills b USING _dup_map m "
            "WHERE b.job_id = m.loser_id AND b.posting_date = m.loser_date"
        )
    ).rowcount

    migrated_benefits = conn.execute(
        text(
            """
            INSERT INTO bridge.job_benefits (job_id, posting_date, benefit_id)
            SELECT DISTINCT ON (m.winner_id, b.benefit_id) m.winner_id, m.winner_date, b.benefit_id
            FROM bridge.job_benefits b
            JOIN _dup_map m ON m.loser_id = b.job_id AND m.loser_date = b.posting_date
            ON CONFLICT DO NOTHING
            """
        )
    ).rowcount
    deleted_benefits = conn.execute(
        text(
            "DELETE FROM bridge.job_benefits b USING _dup_map m "
            "WHERE b.job_id = m.loser_id AND b.posting_date = m.loser_date"
        )
    ).rowcount

    migrated_languages = conn.execute(
        text(
            """
            INSERT INTO bridge.job_languages (
                job_id, posting_date, language_id, proficiency_level, is_required
            )
            SELECT DISTINCT ON (m.winner_id, b.language_id)
                m.winner_id, m.winner_date, b.language_id, b.proficiency_level, b.is_required
            FROM bridge.job_languages b
            JOIN _dup_map m ON m.loser_id = b.job_id AND m.loser_date = b.posting_date
            ON CONFLICT DO NOTHING
            """
        )
    ).rowcount
    deleted_languages = conn.execute(
        text(
            "DELETE FROM bridge.job_languages b USING _dup_map m "
            "WHERE b.job_id = m.loser_id AND b.posting_date = m.loser_date"
        )
    ).rowcount

    migrated_categories = conn.execute(
        text(
            """
            INSERT INTO bridge.job_categories_map (job_id, posting_date, job_category_id, is_primary)
            SELECT DISTINCT ON (m.winner_id, b.job_category_id)
                m.winner_id, m.winner_date, b.job_category_id, b.is_primary
            FROM bridge.job_categories_map b
            JOIN _dup_map m ON m.loser_id = b.job_id AND m.loser_date = b.posting_date
            ON CONFLICT DO NOTHING
            """
        )
    ).rowcount
    deleted_categories = conn.execute(
        text(
            "DELETE FROM bridge.job_categories_map b USING _dup_map m "
            "WHERE b.job_id = m.loser_id AND b.posting_date = m.loser_date"
        )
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

    # Preserve salary data: move one loser salary row to a winner with no row,
    # then fill missing fields on an existing winner salary row.
    repointed_salaries = conn.execute(
        text(
            """
            WITH picked AS (
                SELECT DISTINCT ON (m.winner_id) m.winner_id, m.winner_date, s.job_salary_id
                FROM _dup_map m
                JOIN salary.job_salaries s ON s.job_id = m.loser_id AND s.posting_date = m.loser_date
                WHERE NOT EXISTS (SELECT 1 FROM salary.job_salaries w WHERE w.job_id = m.winner_id)
                ORDER BY m.winner_id, s.updated_at DESC NULLS LAST, s.job_salary_id DESC
            )
            UPDATE salary.job_salaries s
            SET job_id = p.winner_id, posting_date = p.winner_date
            FROM picked p
            WHERE s.job_salary_id = p.job_salary_id
            """
        )
    ).rowcount
    merged_salary_fields = conn.execute(
        text(
            """
            UPDATE salary.job_salaries w
            SET salary_min = COALESCE(w.salary_min, s.salary_min),
                salary_max = COALESCE(w.salary_max, s.salary_max),
                currency_id = COALESCE(w.currency_id, s.currency_id),
                pay_period = COALESCE(w.pay_period, s.pay_period),
                normalized_annual_min_usd = COALESCE(w.normalized_annual_min_usd, s.normalized_annual_min_usd),
                normalized_annual_max_usd = COALESCE(w.normalized_annual_max_usd, s.normalized_annual_max_usd),
                updated_at = now()
            FROM _dup_map m
            JOIN salary.job_salaries s ON s.job_id = m.loser_id AND s.posting_date = m.loser_date
            WHERE w.job_id = m.winner_id AND w.posting_date = m.winner_date
              AND (
                  (w.salary_min IS NULL AND s.salary_min IS NOT NULL)
                  OR (w.salary_max IS NULL AND s.salary_max IS NOT NULL)
                  OR (w.currency_id IS NULL AND s.currency_id IS NOT NULL)
                  OR (w.pay_period IS NULL AND s.pay_period IS NOT NULL)
                  OR (w.normalized_annual_min_usd IS NULL AND s.normalized_annual_min_usd IS NOT NULL)
                  OR (w.normalized_annual_max_usd IS NULL AND s.normalized_annual_max_usd IS NOT NULL)
              )
            """
        )
    ).rowcount

    repointed_descriptions = conn.execute(
        text(
            """
            WITH picked AS (
                SELECT DISTINCT ON (m.winner_id) m.winner_id, m.winner_date, d.job_id
                FROM _dup_map m
                JOIN core.job_descriptions d ON d.job_id = m.loser_id AND d.posting_date = m.loser_date
                WHERE NOT EXISTS (SELECT 1 FROM core.job_descriptions w WHERE w.job_id = m.winner_id)
                ORDER BY m.winner_id, d.updated_at DESC NULLS LAST, d.job_id DESC
            )
            UPDATE core.job_descriptions d
            SET job_id = p.winner_id, posting_date = p.winner_date
            FROM picked p
            WHERE d.job_id = p.job_id
            """
        )
    ).rowcount

    deleted_salaries = conn.execute(
        text(
            "DELETE FROM salary.job_salaries s USING _dup_map m "
            "WHERE s.job_id = m.loser_id AND s.posting_date = m.loser_date"
        )
    ).rowcount
    deleted_descriptions = conn.execute(
        text(
            "DELETE FROM core.job_descriptions d USING _dup_map m "
            "WHERE d.job_id = m.loser_id AND d.posting_date = m.loser_date"
        )
    ).rowcount
    deleted_jobs = conn.execute(
        text("DELETE FROM core.jobs j USING _dup_map m WHERE j.job_id = m.loser_id AND j.posting_date = m.loser_date")
    ).rowcount

    return {
        "groups": groups,
        "repointed_is_duplicate_of": int(repointed_dup or 0),
        "cleared_winner_self_references": int(cleared_self or 0),
        "migrated_skills": int(migrated_skills or 0),
        "deleted_skills": int(deleted_skills or 0),
        "migrated_benefits": int(migrated_benefits or 0),
        "deleted_benefits": int(deleted_benefits or 0),
        "migrated_languages": int(migrated_languages or 0),
        "deleted_languages": int(deleted_languages or 0),
        "migrated_categories": int(migrated_categories or 0),
        "deleted_categories": int(deleted_categories or 0),
        "repointed_salary_history": int(repointed_sal_hist or 0),
        "repointed_status_history": int(repointed_stat_hist or 0),
        "repointed_field_changes": int(repointed_field_chg or 0),
        "repointed_salaries": int(repointed_salaries or 0),
        "merged_salary_fields": int(merged_salary_fields or 0),
        "repointed_descriptions": int(repointed_descriptions or 0),
        "deleted_salaries": int(deleted_salaries or 0),
        "deleted_descriptions": int(deleted_descriptions or 0),
        "losers_deleted": int(deleted_jobs or 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--dsn", default=None, help="override database DSN (default: get_engine())")
    parser.add_argument("--report", type=pathlib.Path, default=None, help="write exact dry-run JSON report here")
    args = parser.parse_args(argv)
    if args.report and not args.dry_run:
        parser.error("--report is only valid with --dry-run")

    eng = create_engine(args.dsn) if args.dsn else get_engine()
    if args.dry_run:
        with eng.connect() as conn:
            summary = deduplicate_source_keys(conn, dry_run=True, report_path=args.report)
        if args.report:
            summary = {**summary, "report": str(args.report)}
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
