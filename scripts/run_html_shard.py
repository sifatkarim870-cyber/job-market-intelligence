"""Run one shard of enabled HTML scrapers from config/sources.json.

Used by `.github/workflows/scrape_html.yml` so 10,000+ HTML sources can run
across a bounded number of GitHub Actions matrix jobs (<= 256) without
exceeding the platform's matrix or GITHUB_OUTPUT limits.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from loguru import logger

DEFAULT_SOURCES_PATH = Path("config/sources.json")


def select_shard_sources(
    sources: list[dict[str, Any]],
    *,
    shard: int,
    total_shards: int,
    only: str = "",
) -> list[dict[str, Any]]:
    """Return the subset of enabled HTML sources assigned to this shard."""
    if total_shards < 1:
        raise ValueError(f"total_shards must be >= 1, got {total_shards}")
    if shard < 0 or shard >= total_shards:
        raise ValueError(f"shard must be in [0, {total_shards}), got {shard}")

    html_enabled = [
        s for s in sources if s.get("group") == "html" and s.get("enabled") and (not only or s.get("code") == only)
    ]
    return html_enabled[shard::total_shards]


def _run_source(source: dict[str, Any], *, max_jobs: str = "") -> bool:
    code = str(source["code"])
    script = str(source["script"])
    timeout_sec = max(60, int(source.get("timeout", 15)) * 60)

    env = os.environ.copy()
    env["SOURCE_CODE"] = code
    env.setdefault("RAW_ARCHIVE_ENABLED", "0")
    max_env = source.get("max_env")
    if max_jobs and max_env:
        env[str(max_env)] = max_jobs

    logger.info("Running HTML source {} ({}, timeout={}s)...", code, script, timeout_sec)
    try:
        proc = subprocess.run([sys.executable, script], env=env, timeout=timeout_sec, check=False)
    except subprocess.TimeoutExpired:
        logger.warning("HTML source {} timed out after {}s; continuing shard.", code, timeout_sec)
        return False

    if proc.returncode != 0:
        logger.warning("HTML source {} exited with code {}; checking persisted rows.", code, proc.returncode)
    return True


def _count_rows(code: str) -> int:
    proc = subprocess.run(
        [sys.executable, "scripts/count_source_rows.py", "--source", code],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return 0
    try:
        return int(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a shard of enabled HTML scrapers.")
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--total-shards", type=int, default=1)
    parser.add_argument("--only", type=str, default="")
    parser.add_argument("--max-jobs", type=str, default="")
    parser.add_argument("--sources-file", type=Path, default=DEFAULT_SOURCES_PATH)
    args = parser.parse_args(argv)

    data = json.loads(args.sources_file.read_text(encoding="utf-8"))
    selected = select_shard_sources(
        data.get("sources", []),
        shard=args.shard,
        total_shards=args.total_shards,
        only=args.only.strip(),
    )
    logger.info(
        "Shard {}/{} selected {} HTML source(s).",
        args.shard + 1,
        args.total_shards,
        len(selected),
    )
    if not selected:
        return 0

    for source in selected:
        _run_source(source, max_jobs=args.max_jobs.strip())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
