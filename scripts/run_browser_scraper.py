#!/usr/bin/env python
"""Run the generic browser (Selenium) scraper for a specific site.

Usage:
    uv run python scripts/run_browser_scraper.py --source-code ethiojobs --max-jobs 20
    uv run python scripts/run_browser_scraper.py --source-code ethiojobs --no-db
    SOURCE_CODE=ethiojobs uv run python scripts/run_browser_scraper.py --no-db
"""

from __future__ import annotations

import argparse
import os
import sys

from job_market_intel.common.runner import runner_exit_code
from job_market_intel.scrapers.browser_scraper import (
    BrowserScraperPipeline,
    BrowserScraperSettings,
)
from job_market_intel.scrapers.browser_scraper.config import load_browser_site_config
from job_market_intel.scrapers.browser_scraper.exceptions import BrowserChallengeError


def _report_blocked(source_code: str, exc: BrowserChallengeError) -> None:
    """Say BLOCKED where CI can see it: log, step summary and annotation.

    Only reached for a site marked ``challenge_non_fatal`` in its site config:
    the board refused this client (a datacenter IP, usually) with a bot
    challenge that will never clear in CI. The exit status is 0 and
    ``blocked=true`` is written to $GITHUB_OUTPUT so the workflow skips the
    export for this run; nothing was collected, so nothing is exported.
    """
    print("\n" + "=" * 64)
    print(f"BROWSER SCRAPER - {source_code.upper()} - BLOCKED BY BOT CHALLENGE (non-fatal)")
    print("=" * 64)
    print(f"The site served a bot challenge instead of its listing: {exc}")
    print("challenge_non_fatal is set for this source, so the run exits 0 and the")
    print("browser matrix stays green. No rows were collected or persisted.")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write(f"### `{source_code}`: BLOCKED by bot challenge (non-fatal)\n\n")
                handle.write(f"- {exc}\n- 0 rows persisted; no export.\n")
        except OSError as err:  # best effort: reporting must not fail the run
            print(f"could not write GITHUB_STEP_SUMMARY: {err}", file=sys.stderr)
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        try:
            with open(output_path, "a", encoding="utf-8") as handle:
                handle.write("blocked=true\n")
        except OSError as err:
            print(f"could not write GITHUB_OUTPUT: {err}", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title={source_code} blocked by bot challenge::{exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the generic browser scraper for a site.")
    ap.add_argument(
        "--source-code",
        default=os.environ.get("SOURCE_CODE", ""),
        help="Site source_code (matches sites/<code>.json). Defaults to $SOURCE_CODE.",
    )
    ap.add_argument("--no-db", action="store_true", help="Fetch and report; do not persist.")
    ap.add_argument("--max-jobs", type=int, default=None, help="Max jobs fetched this run.")
    ap.add_argument("--max-pages", type=int, default=None, help="Max listing pages.")
    ap.add_argument("--delay", type=float, default=None, help="Seconds between requests.")
    ap.add_argument("--headful", action="store_true", help="Run with a visible browser window.")
    args = ap.parse_args()

    if not args.source_code:
        ap.error("--source-code is required (or set SOURCE_CODE in the environment)")

    settings = BrowserScraperSettings()
    site_config = load_browser_site_config(args.source_code, settings.sites_dir)
    if args.max_pages is not None:
        site_config = site_config.model_copy(update={"max_pages": args.max_pages})
    if args.delay is not None:
        site_config = site_config.model_copy(update={"inter_request_delay_seconds": args.delay})
    if args.headful:
        site_config = site_config.model_copy(update={"headless": False})

    try:
        result = BrowserScraperPipeline(
            source_code=args.source_code,
            settings=settings,
            site_config=site_config,
        ).run(store_db=not args.no_db, max_jobs=args.max_jobs)
    except BrowserChallengeError as exc:
        if not site_config.challenge_non_fatal:
            raise
        _report_blocked(args.source_code, exc)
        return 0

    print("\n" + "=" * 64)
    print(f"BROWSER SCRAPER - {args.source_code.upper()} - RUN SUMMARY")
    print("=" * 64)
    print(f"Postings fetched:        {result.raw_count}")
    print(f"Fetch failures:          {result.fetch_failures}")
    print(f"Parsed:                  {result.parsed_count}")
    print(f"Cleaned:                 {result.cleaned_count}")
    print(f"Validation passed:       {result.validation_passed}")
    if not args.no_db:
        print(f"Inserted:                {result.inserted_count}")
        print(f"Updated:                 {result.updated_count}")
        print(f"Unchanged:               {result.unchanged_count}")
        print(f"Failed:                  {result.failed_count}")
    if result.issues:
        print("-" * 64)
        for issue in result.issues[:10]:
            print(f"  - {issue}")

    store_db = not args.no_db
    if store_db and not result.validation_passed and result.inserted_count == 0:
        print(
            "ERROR: the run persisted 0 rows and batch validation FAILED. This is "
            "breakage, not a quiet board -- exiting non-zero so CI cannot report "
            "success on a source that collected nothing."
        )
        return 1
    return runner_exit_code(result, store_db=not args.no_db)


if __name__ == "__main__":
    sys.exit(main())
