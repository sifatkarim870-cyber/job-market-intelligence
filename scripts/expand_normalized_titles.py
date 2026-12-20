"""Expand ref.normalized_job_titles with verified missing base & domain titles
and clear old NLLB-600M EU-regulation hallucinated translations in core.jobs.

Usage:
    uv run --no-sync python scripts/expand_normalized_titles.py --dry-run
    uv run --no-sync python scripts/expand_normalized_titles.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from loguru import logger

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _local_dsn() -> str:
    """Resolve the local database DSN from the environment (or repo .env)."""
    dsn = os.environ.get("LOCAL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("Set LOCAL_DATABASE_URL or DATABASE_URL (or provide .env) before running this script")
    return dsn.replace("postgresql+psycopg://", "postgresql://", 1)


# (normalized_title, job_family, seniority_hint)
# seniority_hint: None=unspecified/base, 2=junior, 4=mid, 5=senior, 6=lead
NEW_TITLES: list[tuple[str, str, int | None]] = [
    # Tech / Engineering / Product
    ("Web Developer", "Frontend Engineering", None),
    ("Forward Deployed Engineer", "Full-stack Engineering", None),
    ("Quality Engineer", "QA & Testing", None),
    ("Software Development Engineer", "Full-stack Engineering", None),
    ("Product Marketing Manager", "Product Management", None),
    ("Program Analyst", "Business & Systems Analysis", None),
    ("Digital Services Officer", "IT Services", None),
    # Sales / Business Development / Operations / Management
    ("Sales Representative", "Sales", None),
    ("Inside Sales Representative", "Sales", None),
    ("Sales Specialist", "Sales", None),
    ("Sales Advisor", "Sales", None),
    ("Sales Engineer", "Sales Engineering", None),
    ("Sales Assistant", "Sales", 2),
    ("Sales Manager", "Sales", 5),
    ("Business Development Manager", "Business Development", 5),
    ("Business Development Executive", "Business Development", None),
    ("Enterprise Account Executive", "Sales", 5),
    ("Customer Service Representative", "Customer Support", None),
    ("Operations Manager", "Operations", 5),
    ("Branch Manager", "Operations", 5),
    ("Program Manager", "Program & Project Management", 5),
    ("Project Coordinator", "Program & Project Management", 2),
    ("Assistant Manager", "Operations", 3),
    ("Assistant Store Manager", "Retail Management", 3),
    ("Retail Sales Associate", "Retail Sales", 2),
    ("Food Sales Assistant", "Retail Sales", 2),
    ("Office Administrator", "Administration", None),
    ("Human Resources Manager", "Human Resources", 5),
    ("Marketing Manager", "Marketing", 5),
    ("Marketing Executive", "Marketing", None),
    ("Business Analyst", "Business & Systems Analysis", None),
    ("Engineering Manager", "Engineering Management", 6),
    ("Foreign Trade Specialist", "Supply Chain & Logistics", None),
    # Finance & Accounting
    ("Finance Manager", "Finance & Accounting", 5),
    ("Accounting Manager", "Finance & Accounting", 5),
    ("Financial Controller", "Finance & Accounting", 5),
    # Healthcare & Behavioral Health
    ("Behavior Technician", "Allied Health", 2),
    ("Board Certified Behavior Analyst", "Allied Health", 5),
    ("Psychiatric Mental Health Nurse Practitioner", "Nursing", 5),
    ("Dental Assistant", "Allied Health", 2),
    ("Dental Hygienist", "Allied Health", None),
    ("Pharmacy Intern", "Allied Health", 1),
    ("Optician", "Allied Health", None),
    ("General Care Nurse", "Nursing", None),
    # Trades, Manufacturing, Logistics & Services
    ("Civil Engineer", "Civil & Structural Engineering", None),
    ("Construction Project Manager", "Construction Management", 5),
    ("CNC Operator", "Production", None),
    ("Process Operator", "Production", None),
    ("Production Operator", "Production", None),
    ("Production Supervisor", "Production", 5),
    ("Machine Operator", "Production", None),
    ("Service Technician", "Maintenance & Repair", None),
    ("Field Service Technician", "Maintenance & Repair", None),
    ("Automotive Technician", "Maintenance & Repair", None),
    ("Auto Body Technician", "Maintenance & Repair", None),
    ("Mechanic", "Maintenance & Repair", None),
    ("Industrial Electrician", "Construction Trades", None),
    ("Crane Operator", "Construction Trades", None),
    ("Heavy Truck Driver", "Transportation & Logistics", None),
    ("Chauffeur", "Transportation & Logistics", None),
    ("Warehouse & Storage Technician", "Supply Chain & Logistics", None),
    ("Housekeeper", "Hospitality & Cleaning", None),
    ("Cleaner", "Hospitality & Cleaning", None),
    ("Butcher", "Food Production", None),
    ("Assistant Teacher", "Teaching", 2),
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with psycopg.connect(_local_dsn()) as conn:
        existing = {
            r[0].strip().lower()
            for r in conn.execute("SELECT normalized_title FROM ref.normalized_job_titles").fetchall()
        }
        to_insert = [row for row in NEW_TITLES if row[0].strip().lower() not in existing]

        halluc_count = conn.execute(
            """
            SELECT count(*)
            FROM core.jobs
            WHERE translated_by IS NULL
              AND (
                job_title_en ILIKE '%Commission shall%'
                OR job_title_en ILIKE 'The following information%'
                OR job_title_en ILIKE 'The following conditions%'
                OR job_title_en ILIKE 'The following is a list%'
                OR job_title_en ILIKE 'The following is the list%'
              )
            """
        ).fetchone()[0]

        logger.info("Existing ref.normalized_job_titles: {:,}", len(existing))
        logger.info("New canonical titles to insert: {}", len(to_insert))
        for title, fam, sen in to_insert:
            logger.info("  + {} [{} | seniority={}]", title, fam, sen)
        logger.info("Old NLLB hallucinated job_title_en rows to clear: {:,}", halluc_count)

        if args.dry_run:
            return 0

        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO ref.normalized_job_titles (normalized_title, job_family, seniority_hint)
                VALUES (%s, %s, %s)
                ON CONFLICT (normalized_title) DO NOTHING
                """,
                to_insert,
            )
            cur.execute(
                """
                UPDATE core.jobs
                SET job_title_en = NULL,
                    title_classification_status = NULL,
                    normalized_title_id = NULL,
                    normalized_title_confidence = NULL,
                    title_classified_by = NULL,
                    updated_at = now()
                WHERE translated_by IS NULL
                  AND (
                    job_title_en ILIKE '%Commission shall%'
                    OR job_title_en ILIKE 'The following information%'
                    OR job_title_en ILIKE 'The following conditions%'
                    OR job_title_en ILIKE 'The following is a list%'
                    OR job_title_en ILIKE 'The following is the list%'
                  )
                """
            )
            cleared = cur.rowcount
        conn.commit()
        total_after = conn.execute("SELECT count(*) FROM ref.normalized_job_titles").fetchone()[0]
        logger.info(
            "Inserted {} titles (total now {:,}); cleared {} hallucinated rows",
            len(to_insert),
            total_after,
            cleared,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
