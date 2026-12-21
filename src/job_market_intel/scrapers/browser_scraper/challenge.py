"""Reporting for a bot challenge that a site config declares non-fatal.

A handful of boards answer a datacenter IP (a GitHub Actions runner) with a
managed challenge while serving ordinary pages to a residential IP. Their CI
run can never succeed, so failing the whole browser matrix on them every day
is noise. A site opts in with ``challenge_non_fatal`` in its site config; the
runner then calls :func:`report_non_fatal_challenge` and exits 0.

The report is deliberately loud: a log banner, a ``::warning::`` annotation
and a GitHub step-summary note, plus ``blocked=true`` on ``$GITHUB_OUTPUT`` so
the workflow can skip the export for a run that collected nothing. Nothing is
persisted or exported, so a challenge can never look like a successful scrape.
"""

from __future__ import annotations

import os
import sys

from .exceptions import BrowserChallengeError

__all__ = ["report_non_fatal_challenge"]


def report_non_fatal_challenge(source_code: str, exc: BrowserChallengeError) -> None:
    """Say BLOCKED where CI can see it: log, step summary, annotation, output."""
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
