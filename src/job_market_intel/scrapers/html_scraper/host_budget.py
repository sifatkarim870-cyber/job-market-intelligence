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

#: Vendor-hosted ATS families whose boards share a rate-limiting host.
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

#: Minimum seconds between requests from one shard to the vendor families
#: measured as rate-limiting in CI (run 50758280979: apply.workable.com
#: 63,752 retry lines; boards-api.greenhouse.io and Workday tenants next).
HOST_REQUEST_INTERVALS: dict[str, float] = {
    "workable": 0.5,
    "greenhouse": 0.1,
    "ashby": 0.2,
    "lever": 0.2,
    "smartrecruiters": 0.2,
    "rippling": 0.2,
    "teamtailor": 0.25,
    "recruitee": 0.25,
    "bamboohr": 0.25,
    "breezy": 0.25,
    "personio": 0.25,
    "jazzhr": 0.25,
    "workday": 0.2,
    "jobscore": 0.2,
}

#: Spacing for any other exact host when a shared budget directory is in use.
#: It only matters when two sibling sources hit the same host; a lone board on
#: its own domain never waits.
DEFAULT_REQUEST_INTERVAL_SECONDS = 0.05

#: Estimated worker-seconds per source board for shard packing, measured from
#: run 50758280979 (P0.6) and rounded up. Workable is re-estimated for the
#: inline widget feed (one listing request per board instead of up to 60
#: detail requests) at 16s, the same conservative class as Greenhouse.
VENDOR_SOURCE_WEIGHTS: dict[str, float] = {
    "workable": 16.0,
    "greenhouse": 14.0,
    "smartrecruiters": 40.0,
    "bamboohr": 20.0,
    "ashby": 16.0,
    "workday": 65.0,
    "lever": 20.0,
    "teamtailor": 18.0,
    "breezy": 22.0,
    "jazzhr": 16.0,
    "recruitee": 16.0,
    "personio": 12.0,
    "rippling": 14.0,
    "jobscore": 14.0,
}

#: Default weight for a board on a custom host (run-3 mean was ~43s).
DEFAULT_SOURCE_WEIGHT = 50.0

#: Maximum concurrent sources per vendor family *within one shard*. Vendor
#: request spacing in the shared budget is the second politeness layer; this
#: cap keeps a shard from parking all six workers on one vendor host.
VENDOR_WORKER_CAPS: dict[str, int] = {
    "workable": 3,
    "greenhouse": 4,
    "smartrecruiters": 3,
    "bamboohr": 3,
    "ashby": 3,
    "workday": 2,
    "lever": 2,
    "teamtailor": 3,
    "breezy": 2,
    "jazzhr": 2,
    "recruitee": 2,
    "personio": 2,
    "rippling": 2,
    "jobscore": 2,
}

#: Maximum concurrent sources for an exact non-vendor host within one shard.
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
    """Affinity key used for shard assignment and the worker cap."""
    normalized = host_of(host)
    if not normalized:
        return ""
    vendor = vendor_for_host(normalized)
    return f"vendor:{vendor}" if vendor else f"host:{normalized}"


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
    if vendor is not None:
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
