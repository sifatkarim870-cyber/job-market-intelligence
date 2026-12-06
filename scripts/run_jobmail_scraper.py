#!/usr/bin/env python
"""Run the JobMail scraper (South Africa). Plain HTTP -- no browser."""

from __future__ import annotations

import argparse
import sys

from job_market_intel.common.runner import runner_exit_code
from job_market_intel.scrapers.jobmail import JobMailPipeline, JobMailSettings


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape JobMail (South Africa).")
    ap.add_argument("--no-db", action="store_true", help="Fetch and report; do not persist.")
    ap.add_argument("--max-jobs", type=int, default=None, help="Cap postings fetched this run.")
    ap.add_argument("--max-details", type=int, default=None, help="Cap detail requests.")
    ap.add_argument("--pages", type=int, default=None, help="Listing pages to walk.")
    ap.add_argument("--page-size", type=int, default=None, help="Postings per listing page.")
    ap.add_argument("--delay", type=float, default=None, help="Seconds between requests.")
    args = ap.parse_args()

    overrides = {}
    if args.max_jobs is not None:
        overrides["max_jobs_per_run"] = args.max_jobs
    if args.max_details is not None:
        overrides["max_details_per_run"] = args.max_details
    if args.pages is not None:
        overrides["max_list_pages"] = args.pages
    if args.page_size is not None:
        overrides["page_size"] = args.page_size
    if args.delay is not None:
        overrides["inter_request_delay_seconds"] = args.delay
    settings = JobMailSettings(**overrides)

    result = JobMailPipeline(settings=settings).run(store_db=not args.no_db)
    print("\n" + "=" * 66)
    print("JOBMAIL - RUN SUMMARY")
    print("=" * 66)
    print(f"Postings fetched:        {result.raw_count}")
    print(f"Fetch failures:          {result.fetch_failures}")
    print(f"Parsed:                  {result.parsed_count}")
    print(f"Cleaned:                 {result.cleaned_count}")
    print(f"Batch validation:        {'PASSED' if result.validation_passed else 'FAILED'}")
    print(f"Carrying a salary:       {result.with_salary}")
    print(f"Salary but no figure:    {result.salary_undisclosed}")
    print(f"Location names a city:   {result.with_city}")
    print(f"Location names a county: {result.with_province}")
    print("Browser:                 not used (server-rendered)")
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
    print("=" * 66)

    persisted = result.inserted_count + result.updated_count + result.unchanged_count
    if not args.no_db and not result.validation_passed and persisted == 0:
        print("\nERROR: the run persisted 0 rows and batch validation FAILED.")
        return 1
    return runner_exit_code(result, store_db=not args.no_db)


if __name__ == "__main__":
    sys.exit(main())
