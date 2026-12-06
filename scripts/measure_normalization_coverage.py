"""Print (and optionally save) the normalization coverage table.

This is the number that belongs in the dataset card: one row per derived field,
with count and percentage of the live corpus. It is deliberately a query, not a
hand-maintained table.

Usage:
    python scripts/measure_normalization_coverage.py
    python scripts/measure_normalization_coverage.py --output reports/coverage.md
"""

from __future__ import annotations

import argparse
import pathlib

from sqlalchemy import text

from job_market_intel.db import get_engine


def measure() -> list[tuple[str, int, int]]:
    with get_engine().connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                SELECT
                  (SELECT count(*) FROM core.jobs) AS jobs,
                  (SELECT count(*) FROM core.job_descriptions
                    WHERE description_en IS NOT NULL) AS desc_en,
                  (SELECT count(*) FROM core.jobs
                    WHERE title_classification_status IS NOT NULL) AS title_done,
                  (SELECT count(*) FROM core.jobs
                    WHERE normalized_title_id IS NOT NULL) AS title_matched,
                  (SELECT count(*) FROM core.jobs
                    WHERE skills_normalized IS NOT NULL AND skills_normalized <> '') AS skills,
                  (SELECT count(*) FROM core.jobs WHERE location_id IS NOT NULL) AS location,
                  (SELECT count(*) FROM core.jobs WHERE job_category_id IS NOT NULL) AS category,
                  (SELECT count(*) FROM core.jobs WHERE experience_level_id IS NOT NULL) AS experience,
                  (SELECT count(*) FROM salary.job_salaries
                    WHERE salary_min IS NOT NULL OR salary_max IS NOT NULL) AS salary_amounts,
                  (SELECT count(*) FROM salary.job_salaries
                    WHERE normalized_annual_min_usd IS NOT NULL
                       OR normalized_annual_max_usd IS NOT NULL) AS salary_usd,
                  (SELECT count(*) FROM salary.job_salaries) AS salary_rows
                """
                )
            )
            .mappings()
            .one()
        )
    total = int(row["jobs"])
    return [
        ("Jobs", total, total),
        ("Descriptions in English", int(row["desc_en"]), total),
        ("Title classification attempted", int(row["title_done"]), total),
        ("Title matched to taxonomy", int(row["title_matched"]), total),
        ("Skills extracted", int(row["skills"]), total),
        ("Location resolved", int(row["location"]), total),
        ("Job category assigned", int(row["category"]), total),
        ("Experience level assigned", int(row["experience"]), total),
        ("Salary amount disclosed", int(row["salary_amounts"]), total),
        ("Salary normalized to USD", int(row["salary_usd"]), total),
        ("Salary rows (all jobs)", int(row["salary_rows"]), total),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path)
    args = parser.parse_args(argv)

    rows = measure()
    lines = [
        "| Field | Count | Coverage |",
        "|---|---:|---:|",
    ]
    for label, count, total in rows:
        pct = (100.0 * count / total) if total else 0.0
        lines.append(f"| {label} | {count:,} | {pct:.1f}% |")
    table = "\n".join(lines)
    print(table)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(table + "\n", encoding="utf-8")
        print(f"\nwritten to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
