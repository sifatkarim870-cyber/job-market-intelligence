"""Mirror the corpus from Hugging Face down to this laptop.

Why
---
The laptop is a system of record, not a cache. It holds the local Postgres that
CI cannot reach, including the tables the flat shards have no equivalent for --
``salary.salary_history``, ``bridge.*``, ``audit.*``, ``ops.*`` -- so it needs
its own copy of everything. And it needs to take that copy *whenever the machine
is actually on*: a laptop that sleeps through a 03:00 cron must still sync when
it wakes, which is why this is scheduled to run at logon and to catch up on a
missed run (see ``scripts/register_backup_task.ps1``).

What it pulls
-------------
1. ``dumps/local_full.dump`` -- a full ``pg_dump -Fc`` archive of the local
   database, restorable with ``pg_restore``. This is the *complete* copy; the
   Parquet shards are the queryable ones.
2. The Parquet shards are enumerated with one Hugging Face tree listing
   (``list_repo_tree``), and row counts come from each shard's Parquet footer
   over one HTTP Range GET -- no DuckDB, no per-shard HEAD request, and no
   column data transferred.
3. A manifest with sizes and optional hashes, so "did today's backup land?" is
   answerable without reading data.

Cost discipline
---------------
I/O and network, not compute: no model, no re-encoding, no SQL over the corpus.
Footer reads run with bounded concurrency and a shared request-rate cap, retry
429/5xx with backoff (honouring ``Retry-After``), and append completed row
counts to a durable local cache. An interrupted pull resumes from that cache
instead of starting its footer pass over; a normal pull reuses cached counts for
shards whose path, size and blob id are unchanged. Downloads are skipped when
the local size already matches, and ``--max-age-hours`` lets a scheduler fire
hourly while real work still happens once a day.

Usage:
    python scripts/sync_corpus_from_hf.py
    python scripts/sync_corpus_from_hf.py --skip-dumps --max-age-hours 20
    python scripts/sync_corpus_from_hf.py --full-verify
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import struct
import sys
import threading
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import requests
from requests.adapters import HTTPAdapter

DEFAULT_REPO = "Shifat2110724169/job-market-intel-corpus"
DEFAULT_TOKEN_FILE = Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None
DEFAULT_DEST = Path(r"D:\Research_Project\JobMarketAnalysisPlatform\DataBase\corpus_backup")
MANIFEST_NAME = "manifest.json"
FOOTER_CACHE_NAME = "footer_rows.jsonl"

#: Attempts per HTTP request. A footer is a single small Range GET, so the
#: retry budget is per shard rather than per whole-corpus query.
_REQUEST_ATTEMPTS = 7

#: Suffix size requested for the Parquet footer. Shard footers are ~15-25 KB;
#: if one is larger, a second exact-range request finishes the read.
FOOTER_PROBE_BYTES = 64 * 1024

#: Concurrent footer-only Range reads. One range request per shard; no column
#: data and no HfFileSystem metadata round-trips.
FOOTER_CONCURRENCY = 16

#: Global cap on footer range requests across all threads. Pacing to 30 req/s
#: keeps a full tree pass under the Hub's rate limit instead of relying on 429
#: backoff as the normal path.
FOOTER_REQUEST_RATE = 30.0

_LOG_LOCK = threading.Lock()


def _log(msg: str) -> None:
    line = f"[{datetime.now(UTC):%Y-%m-%d %H:%M:%SZ}] {msg}"
    with _LOG_LOCK:
        print(line, flush=True)


def resolve_token(explicit: str | None, token_file: Path | None) -> str | None:
    """Explicit arg -> token file -> HF_TOKEN / HUGGING_FACE_HUB_TOKEN."""
    if explicit:
        return explicit.strip()
    for candidate in (token_file, DEFAULT_TOKEN_FILE):
        if candidate and candidate.exists():
            text = candidate.read_text(encoding="utf-8").strip()
            if text:
                return text
    return os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")


def sha256(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(chunk):
            digest.update(block)
    return digest.hexdigest()


class RequestPacer:
    """Thread-safe token bucket for a global request-rate cap."""

    def __init__(self, rate: float) -> None:
        self._interval = (1.0 / rate) if rate and rate > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            target = max(now, self._next)
            self._next = target + self._interval
            delay = target - now
        if delay > 0:
            time.sleep(delay)

    def defer(self, seconds: float) -> None:
        """Hold every worker back for at least ``seconds`` (e.g. Retry-After)."""
        if seconds <= 0:
            return
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


class _RequestStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.retries = 0
        self.rate_limited = 0

    def record_request(self) -> None:
        with self._lock:
            self.requests += 1

    def record_retry(self, *, rate_limited: bool = False) -> None:
        with self._lock:
            self.retries += 1
            if rate_limited:
                self.rate_limited += 1


def _status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _is_transient_exception(exc: BaseException) -> bool:
    status = _status_code(exc)
    if status is not None:
        return status == 429 or status >= 500
    return isinstance(exc, (requests.RequestException, TimeoutError, ConnectionError))


def _retry_after_seconds(value: str | None, attempt: int, *, base: float, cap: float) -> float:
    """Seconds to wait for 429: numeric/date Retry-After, else exponential."""
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                seconds = (when - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                seconds = None
        if seconds is not None:
            return min(cap, max(0.0, seconds))
    return min(cap, base * (2**attempt))


def _exception_retry_wait(exc: BaseException, attempt: int) -> float:
    if _status_code(exc) == 429:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) or {}
        return _retry_after_seconds(headers.get("Retry-After"), attempt, base=5.0, cap=90.0)
    return min(60.0, 1.5 * (2**attempt))


def _blob_id(item: object) -> str | None:
    """Stable content identity from a RepoFile entry, preferring LFS sha256."""
    lfs = getattr(item, "lfs", None)
    if lfs is not None:
        lfs_sha = getattr(lfs, "sha256", None)
        if lfs_sha:
            return str(lfs_sha)
    blob = getattr(item, "blob_id", None)
    return str(blob) if blob else None


def remote_files(repo_id: str, token: str | None) -> list[dict]:
    """Every file in the dataset with its size, via one recursive tree listing.

    ``list_repo_tree`` is paginated metadata only. It replaces the old
    ``read_parquet(hf://...)`` path that issued a HEAD request per shard (and
    collapsed into HTTP 429 under normal Hub rate limits). Transient listing
    failures are retried with backoff and Retry-After support.
    """
    from huggingface_hub import HfApi

    api = HfApi(token=token)
    last_exc: Exception | None = None
    for attempt in range(_REQUEST_ATTEMPTS):
        try:
            entries = api.list_repo_tree(repo_id, repo_type="dataset", recursive=True)
            files: list[dict] = []
            for item in entries:
                path = getattr(item, "path", None)
                size = getattr(item, "size", None)
                if path is None or size is None:
                    continue  # RepoFolder has no size
                entry = {"path": str(path), "bytes": int(size or 0)}
                blob = _blob_id(item)
                if blob:
                    entry["blob_id"] = blob
                files.append(entry)
            return files
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == _REQUEST_ATTEMPTS - 1 or not _is_transient_exception(exc):
                raise
            wait = _exception_retry_wait(exc, attempt)
            _log(
                f"HF tree listing retry {attempt + 2}/{_REQUEST_ATTEMPTS} in {wait:.1f}s "
                f"after {type(exc).__name__}: {str(exc)[:120]}"
            )
            time.sleep(wait)
    raise RuntimeError(f"could not list {repo_id} after {_REQUEST_ATTEMPTS} attempts: {last_exc}")


def download_dumps(files: list[dict], dest: Path, repo_id: str, token: str | None, force: bool) -> list[dict]:
    """Fetch the pg_dump archives; skip any whose local size already matches."""
    from huggingface_hub import hf_hub_download

    dest.mkdir(parents=True, exist_ok=True)
    fetched: list[dict] = []
    for entry in files:
        path = entry["path"]
        if not path.startswith("dumps/") or not path.endswith(".dump"):
            continue
        target = dest / Path(path).name
        if target.exists() and not force and target.stat().st_size == entry["bytes"]:
            _log(f"skip {target.name} (already {entry['bytes'] / 1e6:.1f} MB)")
            fetched.append({**entry, "local": str(target), "skipped": True})
            continue
        _log(f"fetch {path} ({entry['bytes'] / 1e6:.1f} MB)")
        cached = hf_hub_download(repo_id=repo_id, filename=path, repo_type="dataset", token=token)
        shutil.copy2(cached, target)
        fetched.append({**entry, "local": str(target), "skipped": False})
    return fetched


def _http_session(token: str | None) -> requests.Session:
    session = requests.Session()
    # Range responses must be raw bytes: transparent content-encoding would
    # make Content-Range offsets disagree with the bytes parsed as Parquet.
    session.headers["Accept-Encoding"] = "identity"
    if token:
        session.headers["Authorization"] = f"Bearer {token}"
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
    session.mount("https://", adapter)
    return session


def _get_with_retry(  # noqa: C901 - one linear retry ladder per response class
    session: requests.Session,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    attempts: int = _REQUEST_ATTEMPTS,
    pacer: RequestPacer | None = None,
    stats: _RequestStats | None = None,
    label: str | None = None,
) -> requests.Response:
    """GET with bounded retries, honouring 429 Retry-After and 5xx.

    Each attempt is paced by the shared pacer (when supplied). A 429 defers the
    whole pacer, not just this worker, so one throttled response does not leave
    the other footer readers hammering the Hub.
    """
    last_exc: Exception | None = None
    name = label or url.rsplit("/", 1)[-1]
    for attempt in range(attempts):
        if pacer is not None:
            pacer.wait()
        if stats is not None:
            stats.record_request()
        try:
            response = session.get(url, headers=headers, timeout=(15, 180))
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == attempts - 1:
                raise
            wait = min(60.0, 1.5 * (2**attempt))
            if stats is not None:
                stats.record_retry()
            _log(f"footer retry {name} after {type(exc).__name__}; sleeping {wait:.1f}s ({attempt + 2}/{attempts})")
            if pacer is not None:
                pacer.defer(wait)
            else:
                time.sleep(wait)
            continue

        if response.status_code == 429:
            wait = _retry_after_seconds(response.headers.get("Retry-After"), attempt, base=5.0, cap=90.0)
            response.close()
            if attempt == attempts - 1:
                raise requests.HTTPError(f"429 Too Many Requests for {url}")
            if stats is not None:
                stats.record_retry(rate_limited=True)
            _log(f"footer 429 {name}; sleeping {wait:.1f}s before retry {attempt + 2}/{attempts}")
            if pacer is not None:
                pacer.defer(wait)
            else:
                time.sleep(wait)
            continue

        if response.status_code >= 500:
            if attempt == attempts - 1:
                response.raise_for_status()
            wait = min(60.0, 2.0 * (2**attempt))
            response.close()
            if stats is not None:
                stats.record_retry()
            _log(f"footer {response.status_code} {name}; sleeping {wait:.1f}s before retry {attempt + 2}/{attempts}")
            if pacer is not None:
                pacer.defer(wait)
            else:
                time.sleep(wait)
            continue

        response.raise_for_status()
        return response
    if last_exc is not None:
        raise last_exc
    raise requests.HTTPError(f"request failed without a response: {url}")


def _content_range_total(value: str | None) -> int | None:
    """Total object size from a ``Content-Range: bytes a-b/total`` header."""
    if not value or "/" not in value:
        return None
    total = value.rsplit("/", 1)[1].strip()
    return int(total) if total.isdigit() else None


def parse_footer(data: bytes) -> pq.FileMetaData:
    """Read Parquet metadata from bytes that end with the file's footer."""
    if len(data) < 8 or data[-4:] != b"PAR1":
        raise ValueError("not a Parquet file (missing trailing PAR1)")
    footer_length = struct.unpack("<I", data[-8:-4])[0]
    needed = footer_length + 8
    if footer_length <= 0 or needed > len(data):
        raise ValueError(f"truncated Parquet footer: need {needed} bytes, have {len(data)}")
    return pq.read_metadata(pa.BufferReader(b"PAR1" + data[-needed:]))


def _read_remote_footer_rows(
    session: requests.Session,
    repo_id: str,
    path: str,
    *,
    pacer: RequestPacer | None = None,
    stats: _RequestStats | None = None,
    attempts: int = _REQUEST_ATTEMPTS,
) -> int:
    """Fetch one shard's Parquet footer with a suffix Range GET, return row count."""
    from huggingface_hub import hf_hub_url

    url = hf_hub_url(repo_id=repo_id, filename=path, repo_type="dataset", revision="main")
    response = _get_with_retry(
        session,
        url,
        headers={"Range": f"bytes=-{FOOTER_PROBE_BYTES}"},
        attempts=attempts,
        pacer=pacer,
        stats=stats,
        label=path,
    )
    if response.status_code == 200:
        # A CDN that ignored Range returned the whole shard; shards are small,
        # so parsing it is still cheaper than another round-trip.
        return int(parse_footer(response.content).num_rows)

    data = response.content
    if len(data) >= 8 and data[-4:] == b"PAR1":
        footer_length = struct.unpack("<I", data[-8:-4])[0]
        needed = footer_length + 8
        if footer_length > 0 and needed <= len(data):
            return int(parse_footer(data).num_rows)
    else:
        footer_length = 0
        needed = 0

    total = _content_range_total(response.headers.get("Content-Range"))
    if total is None:
        raise ValueError(f"cannot read {path}: missing Content-Range total")
    if footer_length <= 0 or needed <= 0:
        raise ValueError(f"cannot read {path}: truncated Parquet footer")
    exact = _get_with_retry(
        session,
        url,
        headers={"Range": f"bytes={total - needed}-{total - 1}"},
        attempts=attempts,
        pacer=pacer,
        stats=stats,
        label=path,
    )
    return int(parse_footer(exact.content).num_rows)


def _shard_entries(files: list[dict]) -> dict[str, dict]:
    selected: dict[str, dict] = {}
    for entry in files:
        path = entry.get("path")
        if not isinstance(path, str):
            continue
        if path.startswith(("shards/", "shards_local/")) and path.endswith(".parquet"):
            selected[path] = entry
    return selected


def _load_footer_cache(cache_path: Path) -> dict[str, dict]:
    """Read the append-only footer cache; ignore torn or corrupt tail lines."""
    if not cache_path.exists():
        return {}
    entries: dict[str, dict] = {}
    try:
        with cache_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(obj, dict):
                    continue
                path = obj.get("path")
                size = obj.get("bytes")
                rows = obj.get("rows")
                blob = obj.get("blob_id")
                if not isinstance(path, str):
                    continue
                if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                    continue
                if not isinstance(rows, int) or isinstance(rows, bool) or rows < 0:
                    continue
                if blob is not None and not isinstance(blob, str):
                    continue
                entry: dict = {"bytes": size, "rows": rows}
                if blob:
                    entry["blob_id"] = blob
                entries[path] = entry
    except (OSError, UnicodeDecodeError) as exc:
        _log(f"could not read footer cache {cache_path}: {exc}; starting fresh")
        return {}
    return entries


def _cache_entry_matches(entry: dict | None, file_entry: dict) -> bool:
    if not entry:
        return False
    try:
        size = int(file_entry.get("bytes") or 0)
    except (TypeError, ValueError):
        return False
    if entry.get("bytes") != size:
        return False
    file_blob = file_entry.get("blob_id")
    cached_blob = entry.get("blob_id")
    if isinstance(file_blob, str) and isinstance(cached_blob, str) and file_blob != cached_blob:
        return False
    return True


def _append_footer_cache(fh, path: str, entry: dict) -> None:
    fh.write(json.dumps({"path": path, **entry}, separators=(",", ":")) + "\n")
    fh.flush()


def _compact_footer_cache(cache_path: Path, entries: dict[str, dict]) -> None:
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            for path in sorted(entries):
                fh.write(json.dumps({"path": path, **entries[path]}, separators=(",", ":")) + "\n")
        os.replace(tmp, cache_path)
    except OSError as exc:
        _log(f"could not compact footer cache {cache_path}: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def count_remote_rows(  # noqa: C901 - bounded worker loop with resume checkpoint bookkeeping
    files: list[dict],
    repo_id: str,
    *,
    token: str | None = None,
    workers: int = FOOTER_CONCURRENCY,
    request_rate: float = FOOTER_REQUEST_RATE,
    cache_path: Path | None = None,
    attempts: int = _REQUEST_ATTEMPTS,
) -> dict:
    """Sum row counts from Parquet footers -- one Range GET per uncached shard.

    Every footer read is a GET (not a HEAD) and is paced by a shared token
    bucket with bounded concurrency. Completed counts are appended to
    ``cache_path`` as JSONL and flushed immediately, so an interruption leaves
    a resumable checkpoint; on a clean finish the cache is compacted to the
    live shard set and reused by later pulls when path, size and blob id match.
    Persistent per-shard failures raise loudly rather than report a partial sum.
    """
    selected = _shard_entries(files)
    if not selected:
        return {"shard_files": 0, "rows": None, "bytes": 0}

    paths = sorted(selected)
    total_bytes = sum(int(selected[p].get("bytes") or 0) for p in paths)
    cache = _load_footer_cache(cache_path) if cache_path is not None else {}
    cached_rows: dict[str, int] = {}
    pending: list[str] = []
    for path in paths:
        entry = cache.get(path)
        if cache_path is not None and _cache_entry_matches(entry, selected[path]):
            assert entry is not None
            cached_rows[path] = int(entry["rows"])
        else:
            pending.append(path)

    started = time.time()
    total_rows = sum(cached_rows.values())
    cache_hits = len(cached_rows)
    stats = _RequestStats()
    pacer = RequestPacer(request_rate)
    failures: list[tuple[str, Exception]] = []

    cache_fh = None
    if cache_path is not None and pending:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_fh = cache_path.open("a", encoding="utf-8", newline="\n")
        except OSError as exc:
            _log(f"could not open footer cache {cache_path}: {exc}; continuing without resume cache")

    local = threading.local()
    sessions: list[requests.Session] = []
    sessions_lock = threading.Lock()

    def _worker(path: str) -> int:
        session = getattr(local, "session", None)
        if session is None:
            session = _http_session(token)
            local.session = session
            with sessions_lock:
                sessions.append(session)
        return _read_remote_footer_rows(
            session,
            repo_id,
            path,
            pacer=pacer,
            stats=stats,
            attempts=attempts,
        )

    if pending:
        _log(
            f"counting {len(paths)} remote shards: {cache_hits} cached, {len(pending)} footer Range GETs "
            f"({workers} workers, {request_rate:g} req/s cap)"
        )
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="hf-footer")
        futures = {executor.submit(_worker, path): path for path in pending}
        completed = 0
        interrupted = False
        try:
            for future in concurrent.futures.as_completed(futures):
                path = futures[future]
                try:
                    rows = int(future.result())
                except Exception as exc:  # noqa: BLE001
                    failures.append((path, exc))
                    _log(f"remote footer failed for {path}: {type(exc).__name__}: {str(exc)[:160]}")
                    continue
                if rows < 0:
                    failures.append((path, ValueError(f"negative row count {rows}")))
                    continue
                total_rows += rows
                cached_rows[path] = rows
                cache_entry: dict = {"bytes": int(selected[path].get("bytes") or 0), "rows": rows}
                blob = selected[path].get("blob_id")
                if isinstance(blob, str) and blob:
                    cache_entry["blob_id"] = blob
                cache[path] = cache_entry
                if cache_fh is not None:
                    try:
                        _append_footer_cache(cache_fh, path, cache_entry)
                    except OSError as exc:
                        _log(f"could not append footer cache {cache_path}: {exc}; continuing without resume cache")
                        cache_fh.close()
                        cache_fh = None
                completed += 1
                if completed % 500 == 0:
                    elapsed = max(time.time() - started, 0.001)
                    _log(
                        f"footer progress {completed}/{len(pending)}: {len(cached_rows)} counted, "
                        f"{len(failures)} failed, {completed / elapsed:.1f} shards/s, "
                        f"{stats.requests} GETs, {stats.retries} retries"
                    )
        except BaseException:
            interrupted = True
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)
        finally:
            if cache_fh is not None:
                cache_fh.close()
            if not interrupted:
                for session in sessions:
                    session.close()
    else:
        _log(f"counting {len(paths)} remote shards: all {cache_hits} cached; no footer requests needed")

    elapsed = time.time() - started
    if failures:
        first_path, first_exc = failures[0]
        raise RuntimeError(
            f"could not read {len(failures)} of {len(paths)} remote shard footer(s) "
            f"(last error for {first_path}: {type(first_exc).__name__}: {first_exc})"
        )

    if cache_path is not None and pending:
        compacted = {p: cache[p] for p in paths if p in cache and _cache_entry_matches(cache.get(p), selected[p])}
        _compact_footer_cache(cache_path, compacted)

    _log(
        f"remote shard rows: {total_rows:,} ({len(paths)} shards, {cache_hits} cached, "
        f"{len(pending)} footer GETs, {stats.requests} HTTP requests, {stats.retries} retries "
        f"({stats.rate_limited} rate-limited), {elapsed:.1f}s)"
    )
    return {"shard_files": len(paths), "rows": int(total_rows), "bytes": total_bytes}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--token", default=None)
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument(
        "--footer-workers",
        type=int,
        default=FOOTER_CONCURRENCY,
        help="concurrent footer Range GETs (default %(default)s)",
    )
    parser.add_argument(
        "--footer-rate",
        type=float,
        default=FOOTER_REQUEST_RATE,
        help="global footer request rate cap in req/s; 0 disables pacing (default %(default)s)",
    )
    parser.add_argument("--skip-dumps", action="store_true")
    parser.add_argument("--force", action="store_true", help="re-download despite matching sizes")
    parser.add_argument("--full-verify", action="store_true", help="sha256 the downloads")
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=0.0,
        help="exit early when the manifest is fresher than this",
    )
    args = parser.parse_args(argv)
    if args.footer_workers < 1:
        parser.error("--footer-workers must be >= 1")
    if args.footer_rate < 0:
        parser.error("--footer-rate must be >= 0")

    dest: Path = args.dest
    manifest_path = dest / MANIFEST_NAME

    if args.max_age_hours > 0 and manifest_path.exists():
        try:
            last = datetime.fromisoformat(json.loads(manifest_path.read_text(encoding="utf-8"))["synced_at"])
            age = (datetime.now(UTC) - last).total_seconds() / 3600
            if age < args.max_age_hours:
                _log(f"last sync {age:.1f}h ago; nothing to do")
                return 0
        except Exception as exc:  # noqa: BLE001 - a bad manifest must not block a sync
            _log(f"manifest unreadable ({exc}); syncing anyway")

    token = resolve_token(args.token, args.token_file)
    if not token:
        _log("no Hugging Face token found (arg, token file, or HF_TOKEN)")
        return 1

    started = time.time()
    _log(f"syncing {args.repo} -> {dest}")
    files = remote_files(args.repo, token)
    _log(f"{len(files)} files in the dataset")
    dest.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "repo": args.repo,
        "synced_at": datetime.now(UTC).isoformat(),
        "dumps": [],
        "shards": {},
    }
    if not args.skip_dumps:
        report["dumps"] = download_dumps(files, dest / "dumps", args.repo, token, args.force)
    try:
        report["shards"] = count_remote_rows(
            files,
            args.repo,
            token=token,
            workers=args.footer_workers,
            request_rate=args.footer_rate,
            cache_path=dest / FOOTER_CACHE_NAME,
        )
    except KeyboardInterrupt:
        _log("pull interrupted; footer progress is saved and the next run will resume")
        return 130
    except RuntimeError as exc:
        _log(f"pull FAILED: {exc}")
        return 1

    if args.full_verify:
        for entry in report["dumps"]:
            entry["sha256"] = sha256(Path(entry["local"]))
            _log(f"sha256 {Path(entry['local']).name}: {entry['sha256'][:16]}...")

    report["elapsed_s"] = round(time.time() - started, 1)
    manifest_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    _log(f"done in {report['elapsed_s']}s: dumps={len(report['dumps'])} rows={report['shards'].get('rows')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
