"""Backfill the P1.10 PII redaction policy across stored description text.

Scans ``core.job_descriptions`` and, for every row with stored analytical text,
runs the same scrub the ingestion path now applies (see
``cleaning.pii_redaction`` and ``db/job_repository.save_cleaned_job``): email
addresses, ``mailto:`` links and phone numbers in ``description_clean`` and
``description_en`` are replaced with ``[REDACTED]`` and the row is marked
``pii_scrubbed = true`` with ``pii_scrubbed_at``.

The pre-P1.10 corpus was written unscrubbed (baseline: 0 rows flagged; 90,383
descriptions with an email, 32,801 with a phone-shaped number on 2026-12-24),
so this closes that gap in one idempotent pass -- re-running finds no matches
and changes nothing, while still ensuring every description row carries the
``pii_scrubbed`` completeness marker. Personal names and unrecognised formats
are deliberately NOT scrubbed (documented decision - see
``cleaning/pii_redaction.py``).

Usage:
    python scripts/backfill_pii_scrub.py --dry-run
    python scripts/backfill_pii_scrub.py --apply
"""

from __future__ import annotations

import argparse
import sys

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.cleaning.pii_redaction import contains_pii, scrub_pii
from job_market_intel.db import get_engine

BATCH = 1000


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)
    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")

    engine = get_engine()
    with Session(engine) as session:
        rows = session.execute(
            text(
                "SELECT jd.job_id, jd.posting_date, jd.description_clean, jd.description_en, jd.pii_scrubbed "
                "FROM core.job_descriptions jd "
                "WHERE (jd.description_clean IS NOT NULL AND btrim(jd.description_clean) <> '') "
                "   OR (jd.description_en IS NOT NULL AND btrim(jd.description_en) <> '') "
                "ORDER BY jd.job_id"
            )
        ).all()
        if args.limit:
            rows = rows[: args.limit]

        updates: list[dict[str, object]] = []
        found_pii = 0
        changed = 0
        already_flagged = 0
        for job_id, posting_date, clean, en, flagged in rows:
            has_pii = contains_pii(clean) or contains_pii(en)
            scrubbed_clean = scrub_pii(clean)
            scrubbed_en = scrub_pii(en)
            text_changed = scrubbed_clean != clean or scrubbed_en != en
            if has_pii:
                found_pii += 1
            dirty = text_changed or not flagged
            if not dirty:
                already_flagged += 1
                continue
            if text_changed:
                changed += 1
            new_word_count = None
            if scrubbed_clean and scrubbed_clean != (clean or ""):
                new_word_count = len(scrubbed_clean.split())
            updates.append(
                {
                    "job_id": job_id,
                    "posting_date": posting_date,
                    "clean": scrubbed_clean,
                    "en": scrubbed_en,
                    "word_count": new_word_count,
                }
            )

        logger.info(
            "candidates: {:,} description rows with stored text; with email/phone PII: {:,}; "
            "text changed by redaction: {:,}; rows needing a write (redacted or unflagged): {:,}; "
            "already scrubbed+flagged: {:,}",
            len(rows),
            found_pii,
            changed,
            len(updates),
            already_flagged,
        )
        if args.dry_run:
            logger.info("--dry-run: nothing written")
            return 0

        for start in range(0, len(updates), BATCH):
            chunk = updates[start : start + BATCH]
            session.execute(
                text(
                    "UPDATE core.job_descriptions SET "
                    "description_clean = :clean, "
                    "description_en = :en, "
                    "word_count = COALESCE(:word_count, word_count), "
                    "pii_scrubbed = true, pii_scrubbed_at = now(), updated_at = now() "
                    "WHERE job_id = :job_id AND posting_date = :posting_date"
                ),
                chunk,
            )
            session.commit()
            logger.info("committed {:,}/{:,}", min(start + BATCH, len(updates)), len(updates))
        logger.info("applied: {:,} rows scrubbed/flagged", len(updates))
    return 0


if __name__ == "__main__":
    sys.exit(main())
