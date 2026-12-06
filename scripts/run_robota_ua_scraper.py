#!/usr/bin/env python
"""Run the Robota.ua (Ukraine) scraper.

Usage:
    python scripts/run_robota_ua_scraper.py [--no-db] [--max-jobs N] [--pages N]
"""

from __future__ import annotations

import argparse
import sys

from job_market_intel.common.runner import runner_exit_code
from job_market_intel.scrapers.robota_ua import RobotaUaPipeline, RobotaUaSettings


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape Robota.ua (Ukraine).")
    ap.add_argument("--no-db", action="store_true", help="Fetch and report; do not persist.")
    ap.add_argument("--max-jobs", type=int, default=None, help="Cap postings fetched this run.")
    ap.add_argument("--pages", type=int, default=None, help="GraphQL pages to walk.")
    args = ap.parse_args()

    overrides: dict = {}
    if args.max_jobs is not None:
        overrides["max_jobs_per_run"] = args.max_jobs
    if args.pages is not None:
        overrides["max_pages"] = args.pages
    settings = RobotaUaSettings(**overrides)

    store_db = not args.no_db
    result = RobotaUaPipeline(settings=settings).run(store_db=store_db)

    print("\n" + "=" * 64)
    print("ROBOTA.UA (UKRAINE) - RUN SUMMARY")
    print("=" * 64)
    print(f"GraphQL pages scraped:   {result.pages_scraped}")
    print(f"Postings fetched:        {result.raw_count}")
    print(f"Parsed:                  {result.parsed_count}")
    print(f"Cleaned:                 {result.cleaned_count}")
    print(f"Batch validation:        {'PASSED' if result.validation_passed else 'FAILED'}")
    if args.no_db:
        print("DRY-RUN MODE (--no-db): Database storage skipped.")
    else:
        print(f"Inserted:                {result.inserted_count}")
        print(f"Updated:                 {result.updated_count}")
        print(f"Unchanged:               {result.unchanged_count}")
        print(f"Failed to persist:       {result.failed_count}")
    if result.issues:
        print(f"Issues ({len(result.issues)}):")
        for issue in result.issues[:5]:
            print(f"  - {issue}")
    print("=" * 64)

    return runner_exit_code(result, store_db=not args.no_db)


if __name__ == "__main__":
    sys.exit(main())
