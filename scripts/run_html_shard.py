"""Run one shard of enabled HTML scrapers from config/sources.json.

Used by `.github/workflows/scrape_html.yml` so 10,000+ HTML sources can run
across a bounded number of GitHub Actions matrix jobs (<= 256) without
exceeding the platform's matrix or GITHUB_OUTPUT limits.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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


def _run_source(source: dict[str, Any], *, max_jobs: str = "", timeout_cap: float | None = None) -> bool:
    code = str(source["code"])
    script = str(source["script"])
    timeout_sec = max(60, int(source.get("timeout", 15)) * 60)
    if timeout_cap is not None:
        # Never let one slow source run past the shard's hard deadline: a
        # job cancelled by the 90-minute ceiling never reaches its export steps.
        timeout_sec = max(1, min(timeout_sec, int(timeout_cap)))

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


def rotate_sources(selected: list[dict[str, Any]], rotation_offset: int) -> list[dict[str, Any]]:
    """Rotate a shard's source order so skipped tails are covered on later runs."""
    if not selected:
        return []
    offset = rotation_offset % len(selected)
    return selected[offset:] + selected[:offset]


def _write_step_summary(shard: int, total_shards: int, selected: int, skipped: int) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    started = selected - skipped
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(
                f"### HTML shard {shard + 1}/{total_shards}\n\n"
                f"| selected | started | skipped (time budget) |\n|---:|---:|---:|\n"
                f"| {selected} | {started} | {skipped} |\n\n"
            )
    except OSError as exc:  # pragma: no cover - summary is best effort
        logger.warning("could not write GITHUB_STEP_SUMMARY: {}", exc)


def run_selected(
    selected: list[dict[str, Any]],
    *,
    max_jobs: str = "",
    workers: int = 1,
    max_minutes: float = 0.0,
    hard_max_minutes: float = 0.0,
) -> int:
    """Run the selected sources, at most ``workers`` in parallel.

    ``max_minutes`` is the soft budget: once elapsed, no new sources are started
    (0 disables it). ``hard_max_minutes`` is the hard budget: in-flight sources
    are killed at that deadline (their per-source timeout is capped to the
    remaining time), so the script always returns in time for the job's
    persist/extract/export steps. Returns how many sources were skipped.
    """
    if not selected:
        return 0
    started_at = time.monotonic()
    deadline = started_at + max_minutes * 60 if max_minutes > 0 else None
    hard_deadline = started_at + hard_max_minutes * 60 if hard_max_minutes > 0 else None
    pending: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
    for source in selected:
        pending.put(source)

    skipped = 0
    lock = threading.Lock()

    def _worker() -> None:
        nonlocal skipped
        while True:
            try:
                source = pending.get_nowait()
            except queue.Empty:
                return
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                with lock:
                    skipped += 1
                continue
            cap: float | None = None
            if hard_deadline is not None:
                remaining = hard_deadline - now
                if remaining <= 5:
                    with lock:
                        skipped += 1
                    continue
                cap = remaining
            _run_source(source, max_jobs=max_jobs, timeout_cap=cap)

    pool_size = max(1, min(workers, len(selected)))
    if pool_size == 1:
        _worker()
        return skipped
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        futures = [pool.submit(_worker) for _ in range(pool_size)]
        for future in futures:
            future.result()
    return skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a shard of enabled HTML scrapers.")
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--total-shards", type=int, default=1)
    parser.add_argument("--only", type=str, default="")
    parser.add_argument("--max-jobs", type=str, default="")
    parser.add_argument("--sources-file", type=Path, default=DEFAULT_SOURCES_PATH)
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Sources to run in parallel within this shard (each source is a separate site).",
    )
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=70.0,
        help="Soft wall-clock budget: stop starting new sources after this (0 = unlimited).",
    )
    parser.add_argument(
        "--hard-max-minutes",
        type=float,
        default=78.0,
        help="Hard wall-clock budget: kill in-flight sources after this so export steps always run (0 = unlimited).",
    )
    parser.add_argument(
        "--rotation-offset",
        type=int,
        default=0,
        help="Rotate this shard's source order by this offset (e.g. derived from the workflow run id).",
    )
    args = parser.parse_args(argv)

    data = json.loads(args.sources_file.read_text(encoding="utf-8"))
    selected = select_shard_sources(
        data.get("sources", []),
        shard=args.shard,
        total_shards=args.total_shards,
        only=args.only.strip(),
    )
    selected = rotate_sources(selected, args.rotation_offset)
    logger.info(
        "Shard {}/{} selected {} HTML source(s) (workers={}, budget={}/{}min, rotation={}).",
        args.shard + 1,
        args.total_shards,
        len(selected),
        max(1, args.workers),
        args.max_minutes,
        args.hard_max_minutes,
        args.rotation_offset,
    )
    if not selected:
        _write_step_summary(args.shard, args.total_shards, 0, 0)
        return 0

    skipped = run_selected(
        selected,
        max_jobs=args.max_jobs.strip(),
        workers=max(1, args.workers),
        max_minutes=max(0.0, args.max_minutes),
        hard_max_minutes=max(0.0, args.hard_max_minutes),
    )
    started = len(selected) - skipped
    logger.info(
        "SHARD_SUMMARY shard={}/{} selected={} started={} skipped={}",
        args.shard + 1,
        args.total_shards,
        len(selected),
        started,
        skipped,
    )
    if skipped:
        logger.warning(
            "Shard {}/{} stopped at time budget; {} source(s) not started (covered by rotation next run).",
            args.shard + 1,
            args.total_shards,
            skipped,
        )
    _write_step_summary(args.shard, args.total_shards, len(selected), skipped)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
