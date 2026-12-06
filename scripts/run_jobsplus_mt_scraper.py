"""Manual entry point to run the Jobsplus (Malta) scraper pipeline end-to-end.

Usage:
    python scripts/run_jobsplus_mt_scraper.py [--no-db] [--max-jobs N]
"""

from __future__ import annotations

import argparse

from loguru import logger

from job_market_intel.common.config import get_settings
from job_market_intel.common.logger import configure_logging
from job_market_intel.common.runner import runner_exit_code
from job_market_intel.scrapers.jobsplus_mt import (
    JobsplusMtError,
    JobsplusMtPipeline,
    JobsplusMtSettings,
)


def main() -> int:
    """Run the Jobsplus (Malta) pipeline and print a summary."""
    parser = argparse.ArgumentParser(description="Jobsplus (Malta) Job Intelligence Pipeline")
    parser.add_argument(
        "--no-db",
        action="store_true",
        help="Fetch, parse, validate and clean without persisting to PostgreSQL.",
    )
    parser.add_argument("--max-jobs", type=int, help="Override JOBSPLUS_MT_MAX_JOBS_PER_RUN.")
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(log_dir="logs", console_level=settings.log_level, file_level="DEBUG")

    overrides: dict = {}
    if args.max_jobs:
        overrides["max_jobs_per_run"] = args.max_jobs
    pipeline = JobsplusMtPipeline(settings=JobsplusMtSettings(**overrides))
    store_db = not args.no_db

    logger.info("Starting Jobsplus (Malta) pipeline (store_db={}).", store_db)

    try:
        run_result = pipeline.run(store_db=store_db)
    except JobsplusMtError as exc:
        logger.error("Jobsplus (Malta) pipeline run failed: {}", exc)
        return 1

    print()
    print("=" * 70)
    print("JOBSPLUS (MALTA) PIPELINE — RUN SUMMARY")
    print("=" * 70)
    print(f"Raw records discovered:  {run_result.raw_count}")
    print(f"Successfully parsed:     {run_result.parsed_count}")
    print(f"Cleaned & normalized:    {run_result.cleaned_count}")
    print(f"Batch validation:        {'PASSED' if run_result.validation_passed else 'FAILED'}")
    if run_result.issues:
        for issue in run_result.issues:
            print(f"  - {issue}")
    print()
    if store_db:
        print("DATABASE PERSISTENCE & DEDUPLICATION:")
        print(f"  Scraping Session ID:   {run_result.session_id}")
        print(f"  New jobs inserted:     {run_result.inserted_count}")
        print(f"  Jobs updated:          {run_result.updated_count}")
        print(f"  Jobs unchanged:        {run_result.unchanged_count}")
        print(f"  Persistence failures:  {run_result.failed_count}")
    else:
        print("DRY-RUN MODE (--no-db active): Database storage skipped.")
    print("=" * 70)

    logger.info("Jobsplus (Malta) pipeline run finished successfully.")
    return runner_exit_code(run_result, store_db=not args.no_db)


if __name__ == "__main__":
    raise SystemExit(main())
