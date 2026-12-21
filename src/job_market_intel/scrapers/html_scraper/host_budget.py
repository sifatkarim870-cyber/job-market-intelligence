"""Per-host request budget shared by sibling HTML scraper processes.

A shard runs up to six source subprocesses at once, and many boards packed in
one shard can live on the same vendor API host (``apply.workable.com``,
``boards-api.greenhouse.io``, ...). ``run_html_shard.py`` creates a temporary
budget directory per shard and passes it through
``HTML_SCRAPER_HOST_BUDGET_DIR``. Every request through
:meth:`HtmlScraperClient._transport_with_retry` reserves the next slot for its
host family in a small state file guarded by an exclusive lock file, so the
sibling processes cannot burst the same vendor host. A 429 answer pushes the
host's next allowed slot forward for every process in the shard.

Without ``HTML_SCRAPER_HOST_BUDGET_DIR`` (local runs, unit tests) the budget is
a no-op.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

#: Environment variable naming the shard's shared budget directory.
BUDGET_DIR_ENV = "HTML_SCRAPER_HOST_BUDGET_DIR"

#: Known ATS vendor families and their domains. Used for source weights and for
#: classifying hosts; only families in :data:`SHARED_HOST_VENDORS` share one API
#: host across tenants.
_VENDOR_DOMAINS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("workable", ("workable.com",)),
    ("greenhouse", ("greenhouse.io",)),
    ("ashby", ("ashbyhq.com",)),
    ("lever", ("lever.co",)),
    ("smartrecruiters", ("smartrecruiters.com",)),
    ("rippling", ("rippling.com",)),
    ("teamtailor", ("teamtailor.com",)),
    ("recruitee", ("recruitee.com",)),
    ("bamboohr", ("bamboohr.com",)),
    ("breezy", ("breezy.hr",)),
    ("personio", ("personio.de", "personio.com")),
    ("jazzhr", ("applytojob.com", "jazzhr.com")),
    ("workday", ("myworkdayjobs.com",)),
    ("jobscore", ("jobscore.com",)),
    ("jobvite", ("jobvite.com",)),
    ("icims", ("icims.com",)),
)

#: Vendors whose boards all answer on one shared API host (``apply.workable.com``,
#: ``boards-api.greenhouse.io``, ``api.ashbyhq.com``, ...). Those boards share an
#: affinity key, worker cap, and request budget.
#:
#: The other known ATS families (BambooHR, Breezy, JazzHR, Personio, Recruitee,
#: Teamtailor, Workday) give every tenant its own host
#: (``tenant.bamboohr.com``, ``tenant.wd1.myworkdayjobs.com``, ...). Grouping
#: them as one vendor family both serialized 189 independent Workday tenants
#: behind a 2-worker cap and packed them into two shards (P0.7b run
#: 50890708004 skipped 60 sources in those two shards), so they use exact-host
#: affinity and the per-host worker cap instead.
SHARED_HOST_VENDORS: frozenset[str] = frozenset(
    {"workable", "greenhouse", "ashby", "lever", "smartrecruiters", "rippling", "jobscore"}
)

#: Minimum seconds between requests from one shard to a shared vendor API host.
#: Workable 429s in run 50890708004 began after ~56 requests at the old 0.5s
#: spacing (2 req/s per shard); 1.2s stays at 50 req/min, under its observed
#: ~60/min limit, and still lets 439 boards finish in ~9 minutes per shard.
HOST_REQUEST_INTERVALS: dict[str, float] = {
    "workable": 1.2,
    "greenhouse": 0.1,
    "ashby": 0.2,
    "lever": 0.2,
    "smartrecruiters": 0.2,
    "rippling": 0.2,
    "jobscore": 0.2,
}

#: Spacing for any other exact host when a shared budget directory is in use.
#: It only matters when two sibling sources hit the same host; a lone board on
#: its own domain never waits.
DEFAULT_REQUEST_INTERVAL_SECONDS = 0.05

#: Estimated worker-seconds per source board for shard packing, measured from
#: run 50890708004 (P0.7b verification) and rounded up. Workday carries the
#: 429-retry cost: measured mean 131s, p90 282s, max 460s across 129 completed
#: boards, so 140s per board keeps its 189 boards balanced across shards.
VENDOR_SOURCE_WEIGHTS: dict[str, float] = {
    "workable": 16.0,
    "greenhouse": 14.0,
    "smartrecruiters": 40.0,
    "bamboohr": 20.0,
    "ashby": 16.0,
    "workday": 140.0,
    "lever": 20.0,
    "teamtailor": 18.0,
    "breezy": 22.0,
    "jazzhr": 16.0,
    "recruitee": 16.0,
    "personio": 12.0,
    "rippling": 14.0,
    "jobscore": 14.0,
}

#: Default weight for a board on a custom host (run-4 mean was ~44s).
DEFAULT_SOURCE_WEIGHT = 50.0

#: Maximum concurrent sources per shared-host vendor family *within one shard*.
#: Vendor request spacing in the shared budget is the second politeness layer;
#: this cap keeps a shard from parking all six workers on one vendor host.
VENDOR_WORKER_CAPS: dict[str, int] = {
    "workable": 2,
    "greenhouse": 4,
    "smartrecruiters": 3,
    "ashby": 3,
    "lever": 2,
    "rippling": 2,
    "jobscore": 2,
}

#: Maximum concurrent sources for an exact host (tenant ATS host or custom
#: board host) within one shard.
DEFAULT_HOST_WORKER_CAP = 2

#: Wall-clock seconds a single vendor chunk may be estimated to occupy its
#: share of a shard's workers. A vendor group whose weight / cap exceeds this
#: is split across shards (e.g. Greenhouse, Workable, SmartRecruiters).
VENDOR_CHUNK_MAX_WALL_SECONDS = 3400.0

_SAFE_NAME_RE = re.compile(r"[^a-z0-9._-]+")
_STALE_LOCK_SECONDS = 10.0
_LOCK_WAIT_SECONDS = 0.005
_LOCK_TIMEOUT_SECONDS = 5.0


def host_of(url_or_host: str) -> str:
    """Return a lower-cased host (without ``www.``) for a URL or bare host."""
    value = (url_or_host or "").strip()
    if not value:
        return ""
    if "://" in value:
        host = urlparse(value).hostname or ""
    else:
        host = urlparse(f"//{value}").hostname or ""
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


# Backwards-compatible private alias used by earlier helpers/tests.
_host_of = host_of


def vendor_for_host(host: str) -> str | None:
    """Return the vendor family for a host, or ``None`` when it is not one."""
    normalized = host_of(host)
    if not normalized:
        return None
    for vendor, domains in _VENDOR_DOMAINS:
        if any(normalized == domain or normalized.endswith("." + domain) for domain in domains):
            return vendor
    return None


def affinity_key_for_host(host: str) -> str:
    """Affinity key used for shard assignment and the worker cap.

    Shared-host ATS boards group under ``vendor:<family>``; tenant-subdomain
    ATS boards and custom boards group under ``host:<exact host>``.
    """
    normalized = host_of(host)
    if not normalized:
        return ""
    vendor = vendor_for_host(normalized)
    if vendor in SHARED_HOST_VENDORS:
        return f"vendor:{vendor}"
    return f"host:{normalized}"


def affinity_key_for_url(url: str) -> str:
    """Affinity key for a URL (vendor family when known, else exact host)."""
    return affinity_key_for_host(host_of(url))


def affinity_display(affinity: str) -> str:
    """Human-readable host label for a step-summary cell."""
    if affinity.startswith("vendor:"):
        vendor = affinity.split(":", 1)[1]
        domains = dict(_VENDOR_DOMAINS).get(vendor, ())
        return domains[0] if domains else vendor
    if affinity.startswith("host:"):
        return affinity.split(":", 1)[1]
    return affinity


def source_weight_for_affinity(affinity: str) -> float:
    """Estimated worker-seconds for one source belonging to ``affinity``."""
    if affinity.startswith("vendor:"):
        return VENDOR_SOURCE_WEIGHTS.get(affinity.split(":", 1)[1], DEFAULT_SOURCE_WEIGHT)
    if affinity.startswith("host:"):
        vendor = vendor_for_host(affinity.split(":", 1)[1])
        if vendor is not None:
            return VENDOR_SOURCE_WEIGHTS.get(vendor, DEFAULT_SOURCE_WEIGHT)
    return DEFAULT_SOURCE_WEIGHT


def worker_cap_for_affinity(affinity: str) -> int:
    """Maximum concurrent sources for ``affinity`` within one shard."""
    if affinity.startswith("vendor:"):
        return VENDOR_WORKER_CAPS.get(affinity.split(":", 1)[1], DEFAULT_HOST_WORKER_CAP)
    return DEFAULT_HOST_WORKER_CAP


def budget_key_for_url(url: str) -> tuple[str, float]:
    """Return ``(state-file key, minimum spacing seconds)`` for a URL."""
    host = host_of(url)
    if not host:
        return "", 0.0
    vendor = vendor_for_host(host)
    if vendor in SHARED_HOST_VENDORS:
        return f"vendor:{vendor}", HOST_REQUEST_INTERVALS.get(vendor, DEFAULT_REQUEST_INTERVAL_SECONDS)
    return f"host:{host}", DEFAULT_REQUEST_INTERVAL_SECONDS


def _state_paths(budget_dir: str | Path, key: str) -> tuple[Path, Path]:
    root = Path(budget_dir)
    root.mkdir(parents=True, exist_ok=True)
    safe = _SAFE_NAME_RE.sub("_", key.lower()).strip("_") or "host"
    return root / f"{safe}.next", root / f"{safe}.lock"


def _acquire_lock(lock_path: Path, timeout: float = _LOCK_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > _STALE_LOCK_SECONDS:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(_LOCK_WAIT_SECONDS)
        except OSError:
            return False


def _release_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def reserve_slot(budget_dir: str | Path | None, url: str, *, now: float | None = None) -> float:
    """Reserve the next request slot for ``url``'s host; return seconds to wait."""
    if not budget_dir:
        return 0.0
    key, interval = budget_key_for_url(url)
    if not key or interval <= 0:
        return 0.0
    state_path, lock_path = _state_paths(budget_dir, key)
    if not _acquire_lock(lock_path):
        return 0.0
    try:
        current = time.time() if now is None else now
        try:
            next_allowed = float(state_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            next_allowed = 0.0
        slot = max(current, next_allowed)
        try:
            state_path.write_text(f"{slot + interval:.6f}", encoding="utf-8")
        except OSError:
            pass
    finally:
        _release_lock(lock_path)
    current = time.time() if now is None else now
    return max(0.0, slot - current)


def penalize_host(budget_dir: str | Path | None, url: str, seconds: float, *, now: float | None = None) -> None:
    """Push the host's next allowed slot at least ``seconds`` into the future."""
    if not budget_dir or seconds <= 0:
        return
    key, _ = budget_key_for_url(url)
    if not key:
        return
    state_path, lock_path = _state_paths(budget_dir, key)
    if not _acquire_lock(lock_path):
        return
    try:
        current = time.time() if now is None else now
        try:
            next_allowed = float(state_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            next_allowed = 0.0
        try:
            state_path.write_text(f"{max(next_allowed, current + seconds):.6f}", encoding="utf-8")
        except OSError:
            pass
    finally:
        _release_lock(lock_path)
