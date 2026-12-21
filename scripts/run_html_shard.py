"""Run one shard of enabled HTML scrapers from config/sources.json.

Used by `.github/workflows/scrape_html.yml` so 10,000+ HTML sources can run
across a bounded number of GitHub Actions matrix jobs (<= 256) without
exceeding the platform's matrix or GITHUB_OUTPUT limits.

P0.7b makes the shard split host-affine: boards that share a vendor API host
(Workable, Greenhouse, Ashby, Lever, SmartRecruiters, ...) are packed into the
same shard by estimated worker-seconds, and only a vendor group too large for
one shard's budget is split into balanced chunks. Within a shard,
`run_selected` also enforces a per-host worker cap and passes a temporary
shared request-budget directory to every source subprocess, so sibling
processes cannot burst the same vendor host. Each source's captured output is
classified (zero-row THROTTLED / DEAD / MARKUP_CHANGED / TIMEOUT) and the 429
counts per host land in the shard's GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from job_market_intel.scrapers.html_scraper import host_budget
from job_market_intel.scrapers.html_scraper.config import HtmlScraperSettings

DEFAULT_SOURCES_PATH = Path("config/sources.json")

_RATE_LIMIT_PREFIX = "HTML_SCRAPER_RATE_LIMIT "
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_RE_429 = re.compile(
    r"(?:HTTP(?:/\d(?:\.\d)?)?\s+(?:Error\s+)?429\b"
    r"|\b429\s+(?:Client Error|Too Many Requests)"
    r"|status(?:_code)?\s*[=:]\s*429\b)",
    re.IGNORECASE,
)
_RE_404_410 = re.compile(
    r"(?:HTTP(?:\s+Error)?\s+(?:404|410)\b"
    r"|:\s*(?:404|410)\s+Client Error"
    r"|\b(?:404|410)\s+(?:Client Error|Not Found|Gone)\b)",
    re.IGNORECASE,
)
_RE_NETWORK_ERROR = re.compile(
    r"(NameResolutionError|Failed to resolve|getaddrinfo failed|nodename nor servname|Name or service not known"
    r"|Temporary failure in name resolution|SSLError|CERTIFICATE_VERIFY_FAILED|ConnectionError|Connection refused"
    r"|Connection reset|RemoteDisconnected|Max retries exceeded|Failed to establish a new connection"
    r"|Connection aborted|Server disconnected)",
    re.IGNORECASE,
)
_RE_NO_POSTINGS = re.compile(r"no postings found", re.IGNORECASE)
_RE_EXCEPTION = re.compile(r"([A-Za-z_][\w.]*(?:Error|Exception)):\s+([^\r\n]+)")

_DEFAULT_SITES_DIR: str | None = None


@dataclass
class SourceOutcome:
    """Result of one started source subprocess in a shard."""

    code: str
    exit_code: int | None = None
    timed_out: bool = False
    persisted: int = 0
    fetched: int = 0
    parsed: int = 0
    zero_row: bool = False
    classification: str = ""
    evidence: str = ""
    rate_limits: dict[str, int] = field(default_factory=dict)
    retry_after_honored: int = 0
    retries: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "persisted": self.persisted,
            "fetched": self.fetched,
            "parsed": self.parsed,
            "zero_row": self.zero_row,
            "classification": self.classification,
            "evidence": self.evidence,
            "rate_limits": dict(self.rate_limits),
            "retry_after_honored": self.retry_after_honored,
            "retries": self.retries,
        }


def _default_sites_dir() -> str:
    global _DEFAULT_SITES_DIR
    if _DEFAULT_SITES_DIR is None:
        _DEFAULT_SITES_DIR = HtmlScraperSettings().sites_dir
    return _DEFAULT_SITES_DIR


def _read_site_config(code: str, sites_dir: str | Path | None = None) -> dict[str, Any]:
    """Read one site JSON's raw dict; missing/invalid configs are an empty dict."""
    if not code or Path(code).name != code or code in {".", ".."}:
        return {}
    directory = Path(sites_dir) if sites_dir is not None else Path(_default_sites_dir())
    try:
        with open(directory / f"{code}.json", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _site_text(meta: dict[str, Any], key: str) -> str:
    value = meta.get(key)
    return value.strip() if isinstance(value, str) else ""


def _is_feed_config(meta: dict[str, Any]) -> bool:
    """Mirror of pipeline._uses_structured_feed on a raw site JSON dict."""
    return bool(
        _site_text(meta, "listing_json_url")
        or _site_text(meta, "listing_sitemap_url")
        or _site_text(meta, "listing_json_path")
        or (_site_text(meta, "listing_json_selector") and _site_text(meta, "listing_json_attr"))
    )


def _source_affinity_and_weight(
    source: dict[str, Any],
    sites_dir: str | Path | None = None,
) -> tuple[str, float]:
    code = str(source.get("code", ""))
    meta = _read_site_config(code, sites_dir)
    url = _site_text(meta, "listing_json_url") or _site_text(meta, "base_url")
    if not url:
        raw_base = source.get("base_url")
        url = raw_base.strip() if isinstance(raw_base, str) else ""
    affinity = host_budget.affinity_key_for_url(url) if url else ""
    if not affinity:
        affinity = f"source:{code}"
    return affinity, host_budget.source_weight_for_affinity(affinity)


def resolve_affinities(
    sources: list[dict[str, Any]],
    sites_dir: str | Path | None = None,
) -> dict[str, str]:
    """Map each source code to its host-affinity key."""
    return {str(source.get("code", "")): _source_affinity_and_weight(source, sites_dir)[0] for source in sources}


def _pack_shards(
    groups: dict[str, list[tuple[int, dict[str, Any], float]]],
    total_shards: int,
) -> list[list[dict[str, Any]]]:
    """Pack affinity groups (splitting oversized groups into chunks) into shards.

    Classic LPT bin packing: deterministic, balanced by estimated
    worker-seconds, and every source lands in exactly one shard.
    """
    chunks: list[dict[str, Any]] = []
    for affinity, items in groups.items():
        total_weight = sum(weight for _, _, weight in items)
        cap = max(1, host_budget.worker_cap_for_affinity(affinity))
        chunk_target = max(1.0, host_budget.VENDOR_CHUNK_MAX_WALL_SECONDS * cap)
        chunk_count = max(1, math.ceil(total_weight / chunk_target))
        chunk_count = min(chunk_count, len(items))
        for chunk_index in range(chunk_count):
            part = items[chunk_index::chunk_count]
            if not part:
                continue
            chunks.append(
                {
                    "affinity": affinity,
                    "index": chunk_index,
                    "weight": sum(weight for _, _, weight in part),
                    "items": part,
                }
            )
    chunks.sort(key=lambda chunk: (-float(chunk["weight"]), str(chunk["affinity"]), int(chunk["index"])))
    heap: list[tuple[float, int]] = [(0.0, shard) for shard in range(total_shards)]
    heapq.heapify(heap)
    assigned: list[list[tuple[int, dict[str, Any]]]] = [[] for _ in range(total_shards)]
    used_affinities: list[set[str]] = [set() for _ in range(total_shards)]
    for chunk in chunks:
        affinity = str(chunk["affinity"])
        skipped: list[tuple[float, int]] = []
        chosen: tuple[float, int] | None = None
        while heap:
            item = heapq.heappop(heap)
            if affinity not in used_affinities[item[1]]:
                chosen = item
                break
            skipped.append(item)
        if chosen is None:
            # More chunks than shards: every shard already carries this
            # affinity, so fall back to the least-loaded one.
            chosen = skipped.pop(0)
        for item in skipped:
            heapq.heappush(heap, item)
        load, shard = chosen
        used_affinities[shard].add(affinity)
        assigned[shard].extend((index, source) for index, source, _ in chunk["items"])
        heapq.heappush(heap, (load + float(chunk["weight"]), shard))
    return [[source for _, source in sorted(bucket, key=lambda pair: pair[0])] for bucket in assigned]


def select_shard_sources(
    sources: list[dict[str, Any]],
    *,
    shard: int,
    total_shards: int,
    only: str = "",
    sites_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return the subset of enabled HTML sources assigned to this shard.

    Assignment is host-affine and weight-balanced: all boards of one vendor
    family (or exact custom host) stay in one shard unless their estimated
    worker-seconds exceed one chunk's budget, in which case the group is split
    into balanced chunks across shards. Order within the shard follows
    ``config/sources.json`` so ``rotate_sources`` keeps its rotation semantics.
    """
    if total_shards < 1:
        raise ValueError(f"total_shards must be >= 1, got {total_shards}")
    if shard < 0 or shard >= total_shards:
        raise ValueError(f"shard must be in [0, {total_shards}), got {shard}")

    html_enabled = [
        source
        for source in sources
        if source.get("group") == "html" and source.get("enabled") and (not only or source.get("code") == only)
    ]
    if not html_enabled:
        return []
    groups: dict[str, list[tuple[int, dict[str, Any], float]]] = {}
    for index, source in enumerate(html_enabled):
        affinity, weight = _source_affinity_and_weight(source, sites_dir)
        groups.setdefault(affinity, []).append((index, source, weight))
    return _pack_shards(groups, total_shards)[shard]


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _error_excerpt(text: str) -> str:
    """Return a short final exception line from a failed source's log, if any."""
    matches = _RE_EXCEPTION.findall(text)
    if not matches:
        return ""
    name, message = matches[-1]
    short_name = name.rsplit(".", 1)[-1]
    return " ".join(f"{short_name}: {message}".split())[:160]


def parse_run_summary(output: str) -> dict[str, Any]:
    """Parse the plain-text RUN SUMMARY lines printed by ``run_html_scraper.py``."""
    text = _ANSI_RE.sub("", output)

    def count(label: str) -> int | None:
        match = re.search(rf"^{re.escape(label)}:\s+(\d+)\s*$", text, re.MULTILINE)
        return int(match.group(1)) if match else None

    validation = re.search(r"^Batch validation:\s+(PASSED|FAILED)\s*$", text, re.MULTILINE)
    return {
        "fetched": count("Postings fetched"),
        "fetch_failures": count("Fetch failures"),
        "parsed": count("Parsed"),
        "cleaned": count("Cleaned"),
        "inserted": count("Inserted"),
        "updated": count("Updated"),
        "unchanged": count("Unchanged"),
        "failed_to_persist": count("Failed to persist"),
        "validation": validation.group(1) if validation else None,
    }


def parse_rate_limit_footer(output: str) -> dict[str, Any]:
    """Parse the machine-readable ``HTML_SCRAPER_RATE_LIMIT`` footer line."""
    payload: dict[str, Any] = {}
    for line in reversed(_ANSI_RE.sub("", output).splitlines()):
        stripped = line.strip()
        if not stripped.startswith(_RATE_LIMIT_PREFIX):
            continue
        try:
            parsed = json.loads(stripped[len(_RATE_LIMIT_PREFIX) :])
        except ValueError:
            continue
        if isinstance(parsed, dict):
            payload = parsed
            break
    hosts: dict[str, int] = {}
    raw_hosts = payload.get("429_by_host")
    if isinstance(raw_hosts, dict):
        for host, count in raw_hosts.items():
            number = _to_int(count)
            if number > 0:
                hosts[str(host)] = number
    return {
        "found": bool(payload),
        "429_by_host": hosts,
        "retry_after_honored": _to_int(payload.get("retry_after_honored")),
        "retries": _to_int(payload.get("retries")),
    }


def classify_zero_row(
    output: str,
    summary: dict[str, Any],
    rate_limits: dict[str, Any],
    *,
    is_feed: bool,
    timed_out: bool = False,
    timeout_sec: int = 0,
) -> tuple[str, str] | None:
    """Classify a source that persisted zero rows; ``None`` when rows persisted.

    * ``THROTTLED`` -- HTTP 429 observed (footer counters or log marker).
    * ``DEAD`` -- HTTP 404/410, DNS/connection/TLS failure, or a structured
      feed that answered successfully but contained no postings.
    * ``MARKUP_CHANGED`` -- the default: HTTP 200 but zero links/records or
      every record dropped by parsing/quality/validation.
    * ``TIMEOUT`` -- the shard killed the source at its deadline.
    """
    persisted = sum(_to_int(summary.get(key)) for key in ("inserted", "updated", "unchanged"))
    if persisted > 0:
        return None
    text = _ANSI_RE.sub("", output)
    if timed_out:
        return "TIMEOUT", f"killed after {timeout_sec}s"
    by_host = rate_limits.get("429_by_host") or {}
    if not isinstance(by_host, dict):
        by_host = {}
    total_429 = sum(_to_int(count) for count in by_host.values())
    if total_429 > 0:
        top_host, top_count = max(by_host.items(), key=lambda pair: (_to_int(pair[1]), str(pair[0])))
        return "THROTTLED", f"{total_429} x HTTP 429 (top {top_host} x{_to_int(top_count)})"
    if _RE_429.search(text):
        return "THROTTLED", "HTTP 429 in run log"
    match_404 = _RE_404_410.search(text)
    if match_404:
        code_match = re.search(r"\b(404|410)\b", match_404.group(0))
        return "DEAD", f"HTTP {code_match.group(1)}" if code_match else "HTTP 404/410"
    match_network = _RE_NETWORK_ERROR.search(text)
    if match_network:
        return "DEAD", f"network error: {match_network.group(1)}"
    fetched = summary.get("fetched")
    failures = summary.get("fetch_failures")
    if is_feed:
        if _RE_NO_POSTINGS.search(text):
            return "DEAD", "valid-but-empty feed"
        if (
            not _RE_EXCEPTION.search(text)
            and fetched == 0
            and _to_int(failures) == 0
            and summary.get("validation") is not None
        ):
            return "DEAD", "valid-but-empty feed"
    if _RE_NO_POSTINGS.search(text):
        return "MARKUP_CHANGED", "no postings discovered (HTTP 200)"
    return "MARKUP_CHANGED", _zero_row_evidence(text, summary)


def _zero_row_evidence(text: str, summary: dict[str, Any]) -> str:
    """Short evidence string for a MARKUP_CHANGED zero-row source."""
    details: list[str] = []
    fetched = summary.get("fetched")
    failures = summary.get("fetch_failures")
    if fetched is not None:
        details.append(f"fetched={fetched}")
    if failures is not None:
        details.append(f"fetch_failures={failures}")
    if summary.get("parsed") is not None:
        details.append(f"parsed={summary['parsed']}")
    dropped = re.search(r"dropped (\d+) record\(s\) that are not postings", text)
    if dropped:
        details.append(f"quality_dropped={dropped.group(1)}")
    if summary.get("validation"):
        details.append(f"validation={summary['validation']}")
    excerpt = _error_excerpt(text)
    if excerpt:
        details.append(f"error={excerpt[:100]}")
    return ", ".join(details) or "zero rows persisted"


def _run_source(
    source: dict[str, Any],
    *,
    max_jobs: str = "",
    timeout_cap: float | None = None,
    host_budget_dir: str = "",
    sites_dir: str | Path | None = None,
) -> SourceOutcome:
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
    if host_budget_dir:
        env[host_budget.BUDGET_DIR_ENV] = host_budget_dir
    max_env = source.get("max_env")
    if max_jobs and max_env:
        env[str(max_env)] = max_jobs

    logger.info("Running HTML source {} ({}, timeout={}s)...", code, script, timeout_sec)
    timed_out = False
    exit_code: int | None = None
    stdout = ""
    stderr = ""
    try:
        proc = subprocess.run(
            [sys.executable, script],
            env=env,
            timeout=timeout_sec,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stdout = _as_text(getattr(proc, "stdout", None))
        stderr = _as_text(getattr(proc, "stderr", None))
        exit_code = getattr(proc, "returncode", None)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = _as_text(exc.stdout) or _as_text(getattr(exc, "output", None))
        stderr = _as_text(exc.stderr)
        logger.warning("HTML source {} timed out after {}s; continuing shard.", code, timeout_sec)

    # Output is captured so the summary/429 footer can be parsed, then echoed
    # so the shard job log keeps every line of the source's own log.
    if stdout:
        sys.stdout.write(stdout)
        if not stdout.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    if stderr:
        sys.stderr.write(stderr)
        if not stderr.endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()

    if exit_code not in (None, 0):
        logger.warning("HTML source {} exited with code {}; checking persisted rows.", code, exit_code)

    combined = f"{stdout}\n{stderr}"
    summary = parse_run_summary(combined)
    footer = parse_rate_limit_footer(combined)
    meta = _read_site_config(code, sites_dir)
    verdict = classify_zero_row(
        combined,
        summary,
        footer,
        is_feed=_is_feed_config(meta),
        timed_out=timed_out,
        timeout_sec=timeout_sec,
    )
    classification, evidence = verdict if verdict is not None else ("", "")
    outcome = SourceOutcome(
        code=code,
        exit_code=exit_code,
        timed_out=timed_out,
        persisted=sum(_to_int(summary.get(key)) for key in ("inserted", "updated", "unchanged")),
        fetched=_to_int(summary.get("fetched")),
        parsed=_to_int(summary.get("parsed")),
        zero_row=verdict is not None,
        classification=classification,
        evidence=evidence,
        rate_limits=dict(footer.get("429_by_host") or {}),
        retry_after_honored=_to_int(footer.get("retry_after_honored")),
        retries=_to_int(footer.get("retries")),
    )
    if outcome.zero_row:
        logger.warning(
            "HTML source {} zero-row classification: {} ({})",
            code,
            outcome.classification,
            outcome.evidence,
        )
    return outcome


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


def _coerce_outcome(code: str, result: Any) -> dict[str, Any]:
    if isinstance(result, SourceOutcome):
        return result.as_dict()
    base = SourceOutcome(code=code).as_dict()
    if isinstance(result, dict):
        base.update(result)
        base["code"] = code
    return base


class _ShardScheduler:
    """Shared worker queue honouring per-affinity worker caps and deadlines."""

    def __init__(
        self,
        pending: list[tuple[dict[str, Any], str, int]],
        *,
        budget_dir: str,
        sites_dir: str | Path | None,
        deadline: float | None,
        hard_deadline: float | None,
        max_jobs: str,
        outcomes: list[dict[str, Any]] | None,
    ) -> None:
        self._pending = pending
        self._budget_dir = budget_dir
        self._sites_dir = sites_dir
        self._deadline = deadline
        self._hard_deadline = hard_deadline
        self._max_jobs = max_jobs
        self._outcomes = outcomes
        self._cond = threading.Condition()
        self._running: dict[str, int] = {}
        self.skipped = 0

    def _finish(self, affinity: str) -> None:
        """Release one running slot (caller holds ``_cond``)."""
        left = self._running.get(affinity, 0) - 1
        if left > 0:
            self._running[affinity] = left
        else:
            self._running.pop(affinity, None)
        self._cond.notify_all()

    def _pick(self) -> tuple[dict[str, Any], str] | None:
        """Pop the next source whose affinity has a free slot (holds ``_cond``)."""
        for index, (source, affinity, cap_limit) in enumerate(self._pending):
            if self._running.get(affinity, 0) < cap_limit:
                self._pending.pop(index)
                self._running[affinity] = self._running.get(affinity, 0) + 1
                return source, affinity
        return None

    def _acquire(self) -> tuple[dict[str, Any], str] | None:
        """Wait for a runnable source; ``None`` when nothing is left to start."""
        with self._cond:
            while True:
                if not self._pending:
                    return None
                picked = self._pick()
                if picked is not None:
                    return picked
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    self.skipped += len(self._pending)
                    self._pending.clear()
                    self._cond.notify_all()
                    return None
                self._cond.wait(timeout=0.25)

    def _skip(self, affinity: str) -> None:
        with self._cond:
            self.skipped += 1
            self._finish(affinity)

    def _execute(self, source: dict[str, Any], affinity: str) -> None:
        code = str(source.get("code", ""))
        now = time.monotonic()
        if self._deadline is not None and now >= self._deadline:
            self._skip(affinity)
            return
        cap: float | None = None
        if self._hard_deadline is not None:
            remaining = self._hard_deadline - now
            if remaining <= 5:
                self._skip(affinity)
                return
            cap = remaining
        result: Any = None
        try:
            result = _run_source(
                source,
                max_jobs=self._max_jobs,
                timeout_cap=cap,
                host_budget_dir=self._budget_dir,
                sites_dir=self._sites_dir,
            )
        except Exception:  # noqa: BLE001
            logger.exception("HTML source {} could not be run", code)
        with self._cond:
            self._finish(affinity)
            if self._outcomes is not None:
                self._outcomes.append(_coerce_outcome(code, result))

    def worker(self) -> None:
        while True:
            picked = self._acquire()
            if picked is None:
                return
            self._execute(*picked)


def run_selected(
    selected: list[dict[str, Any]],
    *,
    max_jobs: str = "",
    workers: int = 1,
    max_minutes: float = 0.0,
    hard_max_minutes: float = 0.0,
    outcomes: list[dict[str, Any]] | None = None,
    affinities: dict[str, str] | None = None,
    sites_dir: str | Path | None = None,
) -> int:
    """Run the selected sources, at most ``workers`` in parallel.

    ``max_minutes`` is the soft budget: once elapsed, no new sources are started
    (0 disables it). ``hard_max_minutes`` is the hard budget: in-flight sources
    are killed at that deadline (their per-source timeout is capped to the
    remaining time), so the script always returns in time for the job's
    persist/extract/export steps. Returns how many sources were skipped.

    Sources sharing a host affinity are capped at
    :func:`host_budget.worker_cap_for_affinity` concurrent workers within the
    shard, and a temporary shared request-budget directory is passed to every
    subprocess so sibling workers also space their requests to that host.
    """
    if not selected:
        return 0
    started_at = time.monotonic()
    deadline = started_at + max_minutes * 60 if max_minutes > 0 else None
    hard_deadline = started_at + hard_max_minutes * 60 if hard_max_minutes > 0 else None
    if affinities is None:
        affinities = resolve_affinities(selected, sites_dir)

    pending: list[tuple[dict[str, Any], str, int]] = []
    for source in selected:
        code = str(source.get("code", ""))
        affinity = affinities.get(code, f"source:{code}")
        cap_limit = max(1, host_budget.worker_cap_for_affinity(affinity))
        pending.append((source, affinity, cap_limit))

    created_budget_dir = False
    budget_dir = os.environ.get(host_budget.BUDGET_DIR_ENV, "").strip()
    if not budget_dir:
        budget_dir = tempfile.mkdtemp(prefix="html_host_budget_")
        created_budget_dir = True

    scheduler = _ShardScheduler(
        pending,
        budget_dir=budget_dir,
        sites_dir=sites_dir,
        deadline=deadline,
        hard_deadline=hard_deadline,
        max_jobs=max_jobs,
        outcomes=outcomes,
    )
    try:
        pool_size = max(1, min(workers, len(selected)))
        if pool_size == 1:
            scheduler.worker()
        else:
            with ThreadPoolExecutor(max_workers=pool_size) as pool:
                futures = [pool.submit(scheduler.worker) for _ in range(pool_size)]
                for future in futures:
                    future.result()
    finally:
        if created_budget_dir:
            shutil.rmtree(budget_dir, ignore_errors=True)
    return scheduler.skipped


def aggregate_rate_limits(outcomes: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Aggregate per-host 429 counts across all started sources in a shard."""
    hosts: dict[str, dict[str, int]] = {}
    for outcome in outcomes:
        by_host = outcome.get("rate_limits") or {}
        if not isinstance(by_host, dict):
            continue
        for host, count in by_host.items():
            number = _to_int(count)
            if number <= 0:
                continue
            entry = hosts.setdefault(str(host), {"count": 0, "sources": 0})
            entry["count"] += number
            entry["sources"] += 1
    return hosts


def _md_cell(value: Any) -> str:
    return " ".join(str(value or "").split()).replace("|", "\\|")[:200]


def _render_step_summary(
    shard: int,
    total_shards: int,
    selected: int,
    skipped: int,
    outcomes: list[dict[str, Any]] | None = None,
    rate_limits: dict[str, dict[str, int]] | None = None,
) -> str:
    started = selected - skipped
    lines = [
        f"### HTML shard {shard + 1}/{total_shards}",
        "",
        "| selected | started | skipped (time budget) |",
        "|---:|---:|---:|",
        f"| {selected} | {started} | {skipped} |",
        "",
    ]
    if outcomes is None:
        return "\n".join(lines)
    zero_rows = [outcome for outcome in outcomes if outcome.get("zero_row")]
    counts = Counter(str(outcome.get("classification") or "UNKNOWN") for outcome in zero_rows)
    summary_bits = [
        f"{name} {counts[name]}" for name in ("THROTTLED", "DEAD", "MARKUP_CHANGED", "TIMEOUT") if counts.get(name)
    ]
    for name, count in sorted(counts.items()):
        if name not in {"THROTTLED", "DEAD", "MARKUP_CHANGED", "TIMEOUT"}:
            summary_bits.append(f"{name} {count}")
    lines.append(
        f"**Zero-row started sources:** {len(zero_rows)} of {len(outcomes)} started"
        + (f" ({', '.join(summary_bits)})" if summary_bits else "")
    )
    lines.append("")
    if zero_rows:
        lines.append("| source | classification | evidence |")
        lines.append("|---|---|---|")
        for outcome in sorted(zero_rows, key=lambda item: str(item.get("code", ""))):
            lines.append(
                f"| `{outcome.get('code', '')}` | {outcome.get('classification', '')} | "
                f"{_md_cell(outcome.get('evidence', ''))} |"
            )
        lines.append("")
    limits = rate_limits or {}
    if limits:
        lines.append("| host | 429 responses | sources affected |")
        lines.append("|---|---:|---:|")
        for host, info in sorted(limits.items(), key=lambda item: (-_to_int(item[1].get("count", 0)), item[0])):
            lines.append(f"| `{host}` | {_to_int(info.get('count', 0))} | {_to_int(info.get('sources', 0))} |")
        lines.append("")
    else:
        lines.append("**HTTP 429 by host:** none in this shard")
        lines.append("")
    if not zero_rows:
        lines.append("No zero-row sources in this shard.")
        lines.append("")
    return "\n".join(lines)


def _write_step_summary(
    shard: int,
    total_shards: int,
    selected: int,
    skipped: int,
    outcomes: list[dict[str, Any]] | None = None,
    rate_limits: dict[str, dict[str, int]] | None = None,
) -> str:
    text = _render_step_summary(shard, total_shards, selected, skipped, outcomes, rate_limits)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:  # pragma: no cover - summary is best effort
            logger.warning("could not write GITHUB_STEP_SUMMARY: {}", exc)
    return text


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
        markdown = _write_step_summary(args.shard, args.total_shards, 0, 0, outcomes=[], rate_limits={})
        logger.info("STEP_SUMMARY\n{}", markdown)
        return 0

    outcomes: list[dict[str, Any]] = []
    skipped = run_selected(
        selected,
        max_jobs=args.max_jobs.strip(),
        workers=max(1, args.workers),
        max_minutes=max(0.0, args.max_minutes),
        hard_max_minutes=max(0.0, args.hard_max_minutes),
        outcomes=outcomes,
    )
    started = len(selected) - skipped
    rate_limits = aggregate_rate_limits(outcomes)
    zero_rows = [outcome for outcome in outcomes if outcome.get("zero_row")]
    zero_by_class = Counter(str(outcome.get("classification") or "UNKNOWN") for outcome in zero_rows)
    total_429 = sum(int(info["count"]) for info in rate_limits.values())
    logger.info(
        "SHARD_SUMMARY shard={}/{} selected={} started={} skipped={} zero_row={} rate_429={}",
        args.shard + 1,
        args.total_shards,
        len(selected),
        started,
        skipped,
        len(zero_rows),
        total_429,
    )
    if skipped:
        logger.warning(
            "Shard {}/{} stopped at time budget; {} source(s) not started (covered by rotation next run).",
            args.shard + 1,
            args.total_shards,
            skipped,
        )
    markdown = _write_step_summary(
        args.shard,
        args.total_shards,
        len(selected),
        skipped,
        outcomes=outcomes,
        rate_limits=rate_limits,
    )
    logger.info("STEP_SUMMARY\n{}", markdown)
    payload = {
        "shard": args.shard + 1,
        "total_shards": args.total_shards,
        "selected": len(selected),
        "started": started,
        "skipped": skipped,
        "zero_rows_total": len(zero_rows),
        "zero_rows_by_classification": dict(sorted(zero_by_class.items())),
        "zero_rows": [
            {
                "code": outcome.get("code"),
                "classification": outcome.get("classification"),
                "evidence": outcome.get("evidence"),
            }
            for outcome in sorted(outcomes, key=lambda item: str(item.get("code", "")))
            if outcome.get("zero_row")
        ],
        "rate_limits": rate_limits,
        "rate_429_total": total_429,
        "retry_after_honored": sum(_to_int(outcome.get("retry_after_honored")) for outcome in outcomes),
        "retries": sum(_to_int(outcome.get("retries")) for outcome in outcomes),
    }
    logger.info("SHARD_SUMMARY_JSON {}", json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
