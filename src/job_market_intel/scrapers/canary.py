"""Multi-tier live canary smoke runner for Job Market Intelligence scrapers.

Selects a representative, bounded sample of enabled scrapers across tiers
(``api``, ``html_dedicated``, ``html_generic``, ``browser``) from
``config/sources.json`` and executes read-only (``store_db=False``) smoke
scrapes to detect DOM, API schema, DNS, or anti-bot drift early.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

TIERS = ("api", "html_dedicated", "html_generic", "browser")

_POSTINGS_PATTERNS = (
    re.compile(r"Postings fetched:\s*(\d+)"),
    re.compile(r"Raw job records fetched:\s*(\d+)"),
    re.compile(r"Successfully parsed:\s*(\d+)"),
    re.compile(r"Cleaned & normalized:\s*(\d+)"),
    re.compile(r"Parsed:\s*(\d+)"),
    re.compile(r"Cleaned:\s*(\d+)"),
    re.compile(r"fetched=(\d+)"),
    re.compile(r"parsed=(\d+)"),
    re.compile(r"cleaned=(\d+)"),
)

_BLOCK_MARKERS = (
    "403 Forbidden",
    "403 Client Error",
    "429 Client Error",
    "Cloudflare",
    "cf-browser-verification",
    "Just a moment",
    "Attention Required",
    "Access Denied",
    "captcha",
    "bot challenge",
)

_DNS_MARKERS = (
    "Name or service not known",
    "getaddrinfo failed",
    "nodename nor servname",
    "Failed to resolve",
    "No address associated with hostname",
)


@dataclass(frozen=True)
class CanaryResult:
    """Outcome of a single scraper canary probe."""

    code: str
    tier: str
    status: str  # OK | BLOCKED | DNS_FAIL | PARSE_FAIL | EMPTY | TIMEOUT | ERROR
    duration_s: float
    postings_count: int
    returncode: int
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_tier(source: dict[str, Any]) -> str:
    """Map a ``config/sources.json`` entry to one of the four canary tiers."""
    group = str(source.get("group", ""))
    script = str(source.get("script", ""))
    if group == "api":
        return "api"
    if group == "browser":
        return "browser"
    if script.endswith("run_html_scraper.py"):
        return "html_generic"
    return "html_dedicated"


def select_canary_sources(
    sources: list[dict[str, Any]],
    *,
    tier: str = "all",
    limit_per_tier: int | None = 3,
    only: list[str] | None = None,
    include_disabled: bool = False,
    shard_total: int = 0,
    shard_idx: int = 0,
) -> list[tuple[str, dict[str, Any]]]:
    """Select up to ``limit_per_tier`` enabled sources per requested tier.

    ``limit_per_tier=None`` selects **every** enabled source per tier (the
    Phase 2A.3 full sweep). ``include_disabled=True`` additionally allows
    explicitly listed (``only``) sources even when disabled -- used by the
    Phase 2A.6 revive path to probe a quarantined source before re-enabling.

    Round-robin sweep sharding (Phase 2A.7): when ``shard_total > 0``, the
    per-tier bucket is reduced to every ``shard_total``-th enabled source
    starting at offset ``shard_idx``. ``--shard-total 6 --shard-idx 3`` on
    consecutive days walks the ~10,800 generic configs in six ~1,800-site
    batches without overlap. Sharding composes with ``limit_per_tier``
    (shard first, then cap) and is ignored when ``only`` pins exact codes.
    """
    only_set = {c.strip() for c in (only or []) if c.strip()}
    # An explicit --only list means "exactly these sources"; the per-tier
    # limit must not truncate it (three --only api sources must all run).
    full = limit_per_tier is None or bool(only_set)
    target_tiers = TIERS if tier == "all" else (tier,)
    selected: list[tuple[str, dict[str, Any]]] = []

    for t in target_tiers:
        if t not in TIERS:
            raise ValueError(f"Unknown tier {t!r}; expected one of {TIERS + ('all',)}")
        bucket: list[tuple[str, dict[str, Any]]] = []
        position = 0
        for src in sources:
            if not src.get("enabled") and not (include_disabled and only_set and str(src.get("code", "")) in only_set):
                continue
            code = str(src.get("code", ""))
            if only_set and code not in only_set:
                continue
            if classify_tier(src) != t:
                continue
            if shard_total > 0 and not only_set and position % shard_total != shard_idx:
                position += 1
                continue
            position += 1
            bucket.append((t, src))
            if limit_per_tier is not None and not full and len(bucket) >= limit_per_tier:
                break
        selected.extend(bucket)
    return selected


def build_canary_command(source: dict[str, Any], *, python_exe: str | None = None) -> tuple[list[str], dict[str, str]]:
    """Build a read-only, DB-free subprocess command + env for a canary run."""
    py = python_exe or sys.executable
    script = str(source["script"])
    code = str(source["code"])
    env = os.environ.copy()
    # Script paths in config/sources.json are repo-relative ("scripts/run_x.py");
    # resolve against the repo root so the subprocess works from any CWD.
    repo_root = Path(__file__).resolve().parents[3]
    script_path = Path(script) if Path(script).is_absolute() else (repo_root / script)
    env["PYTHONPATH"] = str(repo_root / "src")

    max_env = source.get("max_env")
    if max_env:
        env[str(max_env)] = "3"

    if script.endswith("run_html_scraper.py"):
        cmd = [py, str(script_path), "--source", code, "--max-jobs", "3", "--no-db"]
    elif script.endswith("run_browser_scraper.py"):
        cmd = [py, str(script_path), "--source", code, "--max-jobs", "3", "--no-db"]
    else:
        cmd = [py, str(script_path), "--no-db"]
    return cmd, env


def _extract_count(output: str) -> int:
    counts = [int(m.group(1)) for pat in _POSTINGS_PATTERNS for m in pat.finditer(output)]
    return max(counts, default=0)


def classify_canary_output(output: str, returncode: int) -> tuple[str, int]:
    """Classify subprocess stdout/stderr into a normalized canary status."""
    count = _extract_count(output)
    if count > 0 and returncode == 0:
        return "OK", count
    if any(m in output for m in _DNS_MARKERS):
        return "DNS_FAIL", count
    if any(m in output for m in _BLOCK_MARKERS):
        return "BLOCKED", count
    if returncode != 0:
        return "ERROR", count
    return ("OK", count) if count > 0 else ("EMPTY", 0)


def run_canary_probe(
    tier: str,
    source: dict[str, Any],
    *,
    timeout_s: int = 45,
    python_exe: str | None = None,
) -> CanaryResult:
    """Execute one canary probe in an isolated subprocess."""
    code = str(source["code"])
    cmd, env = build_canary_command(source, python_exe=python_exe)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        elapsed = round(time.monotonic() - t0, 2)
        combined = f"{proc.stdout}\n{proc.stderr}"
        status, count = classify_canary_output(combined, proc.returncode)
        tail = " | ".join(line.strip() for line in combined.strip().splitlines()[-3:] if line.strip())
        return CanaryResult(
            code=code,
            tier=tier,
            status=status,
            duration_s=elapsed,
            postings_count=count,
            returncode=proc.returncode,
            detail=tail[:240],
        )
    except subprocess.TimeoutExpired:
        return CanaryResult(
            code=code,
            tier=tier,
            status="TIMEOUT",
            duration_s=round(time.monotonic() - t0, 2),
            postings_count=0,
            returncode=-1,
            detail=f"Timed out after {timeout_s}s",
        )


def load_sources(sources_path: Path = Path("config/sources.json")) -> list[dict[str, Any]]:
    data = json.loads(sources_path.read_text(encoding="utf-8"))
    return list(data.get("sources", data))
