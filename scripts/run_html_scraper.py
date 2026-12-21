#!/usr/bin/env python
"""Run the generic HTML scraper framework for a specific site.

Usage:
    uv run python scripts/run_html_scraper.py --source-code skilljobs --max-jobs 30
    uv run python scripts/run_html_scraper.py --source-code skilljobs --no-db --max-jobs 10
    SOURCE_CODE=skilljobs uv run python scripts/run_html_scraper.py --no-db
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from job_market_intel.common.runner import runner_exit_code
from job_market_intel.scrapers.html_scraper import HtmlScraperPipeline, HtmlScraperSettings
from job_market_intel.scrapers.html_scraper.config import load_site_config


def _print_rate_limit_footer(pipeline: object) -> None:
    """Emit machine-readable 429/retry counters parsed by run_html_shard.py."""
    summary: dict[str, object] = {}
    getter = getattr(pipeline, "rate_limit_summary", None)
    if callable(getter):
        try:
            value = getter()
        except Exception:  # pragma: no cover - footer must never break a run
            value = {}
        if isinstance(value, dict):
            summary = value
    print("HTML_SCRAPER_RATE_LIMIT " + json.dumps(summary, sort_keys=True))


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the generic HTML scraper for a site.")
    ap.add_argument(
        "--source-code",
        default=os.environ.get("SOURCE_CODE", ""),
        help="Site source_code (matches sites/<code>.json). Defaults to $SOURCE_CODE.",
    )
    ap.add_argument("--no-db", action="store_true", help="Fetch and report; do not persist.")
    ap.add_argument("--max-jobs", type=int, default=None, help="Max jobs fetched this run.")
    ap.add_argument("--max-pages", type=int, default=None, help="Max listing pages.")
    ap.add_argument("--delay", type=float, default=None, help="Seconds between requests.")
    args = ap.parse_args()

    if not args.source_code:
        ap.error("--source-code is required (or set SOURCE_CODE in the environment)")

    settings = HtmlScraperSettings()
    site_config = load_site_config(args.source_code, settings.sites_dir)
    if args.max_pages is not None:
        site_config = site_config.model_copy(update={"max_pages": args.max_pages})
    if args.delay is not None:
        site_config = site_config.model_copy(update={"inter_request_delay_seconds": args.delay})

    pipeline = HtmlScraperPipeline(
        source_code=args.source_code,
        settings=settings,
        site_config=site_config,
    )
    try:
        result = pipeline.run(store_db=not args.no_db, max_jobs=args.max_jobs)
    except Exception:
        _print_rate_limit_footer(pipeline)
        raise

    print("\n" + "=" * 64)
    print(f"HTML SCRAPER - {args.source_code.upper()} - RUN SUMMARY")
    print("=" * 64)
    print(f"Postings fetched:        {result.raw_count}")
    print(f"Fetch failures:          {result.fetch_failures}")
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
    _print_rate_limit_footer(pipeline)

    # A run that persisted nothing while reporting a failed batch validation is
    # broken, not quiet. Exiting 0 there is a green tick on a source that
    # collected nothing. A run that persisted *some* rows stays green, because a
    # degraded feed is still a working feed.
    persisted = result.inserted_count + result.updated_count + result.unchanged_count
    if not args.no_db and not result.validation_passed and persisted == 0:
        print(
            "\nERROR: the run persisted 0 rows and batch validation FAILED. "
            "This is breakage, not a quiet board -- exiting non-zero so CI "
            "cannot report success on a source that collected nothing."
        )
        return 1

    return runner_exit_code(result, store_db=not args.no_db)


if __name__ == "__main__":
    sys.exit(main())
