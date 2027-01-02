"""Phase 5.2: v2 skill-extraction batch driver (write path).

Runs ``run_skill_extraction_batch_v2`` over every job with a description
that has no v2-extracted rows yet, writing ``bridge.job_skills`` rows with
the ``rule_based:description_keyword_scan_v2`` label (requirement split +
confidence tiers + structured-text sources, see
``normalization/skill_extraction_v2.py``). v1 rows are untouched.

This is the full-corpus write that was left pending approval alongside the
Phase 3.3 prune. Heavy: ~440k+ jobs × up to ~10 skills each, so it commits
once at the end (session unit of work) and is idempotent (ON CONFLICT DO
NOTHING) -- a re-run scans only jobs the previous run didn't mark
``skills_extracted_at``.

Usage:
    python scripts/run_skill_extraction_batch_v2.py [--dry-run]
"""

from __future__ import annotations

import argparse

from loguru import logger

from job_market_intel.common.config import get_settings
from job_market_intel.common.logger import configure_logging
from job_market_intel.db.session import get_session
from job_market_intel.normalization.skill_extraction_v2 import (
    EXTRACTED_BY_V2,
    fetch_unscanned_jobs_v2,
    run_skill_extraction_batch_v2,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Skill Extraction Batch Job v2 (tiers + required/preferred)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="FETCH + count only; do not write rows or mark descriptions scanned.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="only scan the first N pending jobs (timed slices / resume testing).",
    )
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(log_dir="logs", console_level=settings.log_level, file_level="DEBUG")

    if args.dry_run:
        logger.info("v2 skill extraction batch DRY-RUN starting.")
        with get_session() as session:
            jobs = fetch_unscanned_jobs_v2(session)
        print(f"DRY-RUN: {len(jobs)} jobs pending v2 extraction (label={EXTRACTED_BY_V2}); no rows written.")
        return 0

    logger.info("v2 skill extraction batch starting (limit={}).", args.limit)
    with get_session() as session:
        result = run_skill_extraction_batch_v2(session, limit=args.limit)
    print(
        f"v2 batch complete: {result['jobs_scanned']} jobs scanned, "
        f"{result['skill_associations_created']} skill associations created "
        f"(label={result['label']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
