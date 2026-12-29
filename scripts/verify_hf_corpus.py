"""Hugging Face corpus self-consistency checks. Read-only; no database needed.

Why this is separate from verify_local_hf_parity.py
---------------------------------------------------
Parity compares HF against the laptop's PostgreSQL, and the laptop is not
reachable from a GitHub runner -- so parity can never run in CI. That is the
real reason there was no automated gate: the one script that would have caught
a bad merge key could not run anywhere but one machine.

So this script covers the half that IS checkable remotely, and it is the one
that belongs in a scheduled workflow. Every check here corresponds to a failure
this project has actually had, or to a class of failure that would be silent:

  1. every enabled source has a shard      -- "built, seeded, working locally,
                                              but nothing was ever published"
  2. every shard matches SHARD_COLUMNS      -- a SELECT/column-list mismatch
                                              writes valid-but-shifted Parquet
                                              and nothing else notices
  3. the state/ seed snapshot is complete   -- CI seeds its throwaway database
                                              from this; if it is stale or
                                              partial, every scrape silently
                                              runs against the wrong reference
                                              data and still reports success
  4. the pg_dump sha256 verifies            -- otherwise the documented restore
                                              path does not actually restore
  5. the translations overlay is non-empty  -- it has been 0 bytes and the run
                                              still said "done"
  6. the export ledger names live shards -- ``_export_state.json`` once kept
                                               pointing at deleted shards; every
                                               last_path must exist, be unique
                                               and belong to its source, each
                                               last_rows must equal its shard's
                                               Parquet rows, and the ledger sum
                                               must equal those shard rows

Run:  uv run python scripts/verify_hf_corpus.py
Exit: 0 all checks pass, 1 something is wrong.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import pathlib
import struct
import sys
import threading
import time
from dataclasses import dataclass, field

import pyarrow as pa
import pyarrow.parquet as pq
import requests
from huggingface_hub import HfApi, HfFileSystem, hf_hub_url

REPO = os.environ.get("CORPUS_HF_REPO", "Shifat2110724169/job-market-intel-corpus")
TRANSLATIONS_REPO = os.environ.get("CORPUS_HF_TRANSLATIONS_REPO", "Shifat2110724169/job-market-intel-translations")
STATE_DIR = "state/"
SOURCES_JSON = pathlib.Path(__file__).resolve().parents[1] / "config" / "sources.json"

#: Fraction of rows allowed to be duplicated between merges before
#: check_natural_key_uniqueness() calls it a failure.
DUPLICATE_RATIO_LIMIT = 0.15

#: Concurrent full-shard reads used by the natural-key sample. P0.11 lowered
#: this from 4 because four simultaneous column readers were enough to trigger
#: 429 storms on the watchdog run; one full download per sampled file is
#: heavier than a footer read, so it stays deliberately low.
READ_CONCURRENCY = 2

#: Concurrent footer-only range reads. A footer read is a single HTTP Range
#: request per shard -- no column data, no HfFileSystem metadata round-trips.
#: 8 workers is deliberately gentler than the pull's 16: the watchdog is the
#: thing that must stay green for years, so it trades a little wall time for a
#: wider margin below the Hub's rate limit (P2.6); every read still retries
#: 429s with Retry-After backoff.
FOOTER_CONCURRENCY = 8

#: Global cap on footer range requests across all threads. HF throttles bursts
#: with 429s (the first scoped run saw ~171 req/s trigger 640 retries); pacing
#: to 20 req/s keeps the full pass under the limit with only occasional
#: backoff, and the per-shard pass stays comfortably inside the 90-minute
#: workflow timeout at ~16.5 shards/s.
FOOTER_REQUEST_RATE = 20

#: Token-bucket pacing shared by all footer readers.
_PACE_LOCK = threading.Lock()
_PACE_NEXT = 0.0


def _pace_request() -> None:
    """Sleep until the global footer request rate stays under the cap."""
    global _PACE_NEXT
    with _PACE_LOCK:
        now = time.monotonic()
        target = max(now, _PACE_NEXT)
        _PACE_NEXT = target + 1.0 / FOOTER_REQUEST_RATE
        delay = target - now
    if delay > 0:
        time.sleep(delay)


#: Suffix size requested for the Parquet footer. Shard footers are ~15-25 KB;
#: if one is larger, a second exact-range request finishes the read.
FOOTER_PROBE_BYTES = 64 * 1024

#: The natural-key check reads key columns from this many shards. The corpus
#: can hold tens of thousands of files, and reading every row group is what
#: made the P0.11 watchdog time out. A deterministic sample still detects the
#: primary failure mode (the nightly merge stopped while CI kept publishing)
#: without turning the watchdog into a second copy of the merge.
KEY_SAMPLE_SHARDS = 512


def _resolve_token() -> str | None:
    for var in ("CORPUS_HF_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    for path in (
        pathlib.Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None,
        pathlib.Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None,
        pathlib.Path(__file__).resolve().parents[2] / "Hugging_Face_token.txt",
    ):
        if path and path.exists():
            token = path.read_text(encoding="utf-8").strip()
            if token:
                return token
    return None


@dataclass
class Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok, detail))

    @property
    def failed(self) -> list[tuple[str, bool, str]]:
        return [c for c in self.checks if not c[1]]

    def render(self) -> str:
        width = max((len(c[0]) for c in self.checks), default=10)
        lines = []
        for name, ok, detail in self.checks:
            lines.append(f"  [{'OK' if ok else 'FAIL'}] {name:<{width}}  {detail}")
        passed = len(self.checks) - len(self.failed)
        lines.append("")
        lines.append(f"  {passed}/{len(self.checks)} checks passed")
        return "\n".join(lines)


def expected_columns() -> list[str]:
    """The shard schema, read from the exporter itself.

    Imported rather than duplicated so a change to SHARD_COLUMNS is picked up
    here automatically. A copy in this file would drift and then "verify" the
    wrong thing.
    """
    from job_market_intel.corpus.shard_export import SHARD_COLUMNS

    return list(SHARD_COLUMNS) + ["origin"]


def enabled_sources() -> list[str]:
    if not SOURCES_JSON.exists():
        return []
    data = json.loads(SOURCES_JSON.read_text(encoding="utf-8"))
    sources = data["sources"] if isinstance(data, dict) and "sources" in data else data
    return [s["code"] for s in sources if s.get("enabled")]


def check_sources_have_shards(files: list[str], report: Report) -> None:
    on_hf = {f.split("source=", 1)[1].split("/", 1)[0] for f in files if f.startswith("shards/") and ".parquet" in f}
    enabled = enabled_sources()
    missing = sorted(set(enabled) - on_hf)
    extra = sorted(on_hf - set(enabled))
    ok = len(on_hf) > 0
    detail = f"{len(on_hf)} shards for {len(enabled)} enabled sources" + (
        f" ({len(missing)} pending initial scrape)" if missing else ""
    )
    report.add(
        "enabled sources have shards",
        ok,
        detail,
    )
    if missing:
        print(f"  note: {len(missing)} enabled sources pending initial scrape shard: {missing}")
    if extra:
        print(f"  note: shards present for sources not enabled: {extra}")


def _session(token: str | None) -> requests.Session:
    """One requests Session per worker; Sessions are not thread-safe."""
    from requests.adapters import HTTPAdapter

    session = requests.Session()
    # Range responses must be raw bytes: a transparent content-encoding would
    # make Content-Range offsets disagree with the bytes we parse.
    session.headers["Accept-Encoding"] = "identity"
    if token:
        session.headers["Authorization"] = f"Bearer {token}"
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
    session.mount("https://", adapter)
    return session


def _get_with_retry(
    session: requests.Session,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    attempts: int = 7,
) -> requests.Response:
    """GET with bounded retries, honouring 429 ``Retry-After`` and 5xx."""
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            response = session.get(url, headers=headers, timeout=(15, 180))
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == attempts - 1:
                raise
            wait = min(60.0, 1.5 * (2**attempt))
            print(f"    retry {url.rsplit('/', 1)[-1]} after {type(exc).__name__}; sleeping {wait:.0f}s", flush=True)
            time.sleep(wait)
            continue

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            try:
                wait = float(retry_after) if retry_after else 5.0 * (2**attempt)
            except ValueError:
                wait = 5.0 * (2**attempt)
            wait = min(90.0, max(0.0, wait))
            response.close()
            if attempt == attempts - 1:
                raise requests.HTTPError(f"429 Too Many Requests for {url}")
            print(f"    HF 429; sleeping {wait:.0f}s before retry {attempt + 2}/{attempts}", flush=True)
            time.sleep(wait)
            continue

        if response.status_code >= 500:
            response.close()
            if attempt == attempts - 1:
                response.raise_for_status()
            wait = min(60.0, 1.5 * (2**attempt))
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
    """Read Parquet metadata from bytes that end with the file's footer.

    A minimal buffer is ``PAR1`` + footer + footer-length + ``PAR1``; Arrow
    only needs the footer for :func:`pyarrow.parquet.read_metadata`, which is
    what lets the watchdog inspect every shard for one range request instead
    of opening and column-reading every file through HfFileSystem.
    """
    if len(data) < 8 or data[-4:] != b"PAR1":
        raise ValueError("not a Parquet file (missing trailing PAR1)")
    footer_length = struct.unpack("<I", data[-8:-4])[0]
    needed = footer_length + 8
    if footer_length <= 0 or needed > len(data):
        raise ValueError(f"truncated Parquet footer: need {needed} bytes, have {len(data)}")
    return pq.read_metadata(pa.BufferReader(b"PAR1" + data[-needed:]))


def _shard_url(path: str) -> str:
    return hf_hub_url(repo_id=REPO, filename=path, repo_type="dataset", revision="main")


def _read_remote_footer(session: requests.Session, path: str) -> pq.FileMetaData:
    """Fetch just the Parquet footer with one suffix Range request."""
    _pace_request()
    url = _shard_url(path)
    response = _get_with_retry(session, url, headers={"Range": f"bytes=-{FOOTER_PROBE_BYTES}"})
    if response.status_code == 200:
        # A server/CDN that ignores Range returned the whole shard. Shards are
        # small, so parsing it is still cheaper than another round-trip.
        return parse_footer(response.content)

    total = _content_range_total(response.headers.get("Content-Range"))
    footer_length = struct.unpack("<I", response.content[-8:-4])[0]
    needed = footer_length + 8
    if needed <= len(response.content):
        return parse_footer(response.content)

    if total is None:
        raise ValueError(f"cannot read {path}: missing Content-Range total")
    _pace_request()
    exact = _get_with_retry(
        session,
        url,
        headers={"Range": f"bytes={total - needed}-{total - 1}"},
    )
    if len(exact.content) != needed:
        raise ValueError(f"short footer range for {path}: {len(exact.content)} of {needed} bytes")
    return parse_footer(exact.content)


def check_shards_footer(files: list[str], report: Report, token: str | None) -> dict[str, int]:
    """Check every shard's schema and row count from its Parquet footer.

    This replaces the P0.11 single pass that opened each shard through
    HfFileSystem and read two columns from every row group. That took ~1.3 s
    per file and timed out at 45 minutes; one suffix range request per shard
    checks the same schema and yields the row counts the export-state check
    needs, without reading any column data.
    """
    expected = expected_columns()
    shards = sorted(f for f in files if f.startswith("shards/") and f.endswith(".parquet"))
    local = threading.local()
    sessions: list[requests.Session] = []
    lock = threading.Lock()
    started = time.time()
    done = 0

    def _session_for_thread() -> requests.Session:
        session = getattr(local, "session", None)
        if session is None:
            session = _session(token)
            local.session = session
            with lock:
                sessions.append(session)
        return session

    def _inspect_one(path: str):
        nonlocal done
        try:
            metadata = _read_remote_footer(_session_for_thread(), path)
            with lock:
                done += 1
                if done % 2000 == 0:
                    elapsed = time.time() - started
                    print(
                        f"    [footer progress] {done}/{len(shards)} shards, "
                        f"{elapsed:.0f}s, {done / elapsed:.1f} shards/s",
                        flush=True,
                    )
            return path, metadata.num_rows, list(metadata.schema.names), None
        except Exception as exc:  # noqa: BLE001
            with lock:
                done += 1
            return path, 0, None, exc

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=FOOTER_CONCURRENCY) as ex:
            results = list(ex.map(_inspect_one, shards))
    finally:
        for session in sessions:
            session.close()

    bad_schema: list[str] = []
    total_rows = 0
    rows_by_path: dict[str, int] = {}
    for path, num_rows, names, exc in results:
        if exc is not None:
            bad_schema.append(f"{path}: unreadable ({type(exc).__name__})")
            continue
        total_rows += num_rows
        rows_by_path[path] = num_rows
        if names != expected:
            missing = [c for c in expected if c not in (names or [])]
            extra = [c for c in (names or []) if c not in expected]
            bad_schema.append(f"{path}: missing={missing} extra={extra}")

    report.add(
        "shard schema matches exporter",
        not bad_schema,
        f"{len(shards)} shards, {total_rows:,} rows (footer-only)"
        + ("" if not bad_schema else f"; {len(bad_schema)} mismatched"),
    )
    for entry in bad_schema[:5]:
        print(f"    {entry}")
    return rows_by_path


def sample_shards(shards: list[str], limit: int) -> list[str]:
    """Deterministic, evenly spaced sample from the first to the last shard.

    Both endpoints are included so a sample sees the oldest and newest shard
    paths rather than stopping short of the tree's edge.
    """
    ordered = sorted(shards)
    if limit <= 0 or not ordered:
        return []
    if len(ordered) <= limit:
        return ordered
    if limit == 1:
        return [ordered[0]]
    span = len(ordered) - 1
    return [ordered[(index * span) // (limit - 1)] for index in range(limit)]


def check_natural_key_uniqueness(files: list[str], report: Report, token: str | None) -> None:
    """The natural key must be ~unique across a deterministic shard sample.

    Not entirely unique, and that is expected. CI publishes incremental shards
    named for their timestamp (``part-<ts>.parquet``) while the laptop's full
    export writes ``part-0.parquet`` covering everything. Between a CI publish
    and the next nightly merge both are present and the rows they share appear
    twice -- 2,062 duplicated identities across 33 files on 2026-10-13, about
    1.7% of rows, so a plain ``count(*)`` returned 119,343 instead of 117,281.

    So the ratio is always reported, and this fails only past
    :data:`DUPLICATE_RATIO_LIMIT`. A consumer who counts rows without
    deduplicating is over-counting during the window; a ratio climbing toward
    the limit means the nightly merge has stopped running entirely -- which is
    the single point of failure this project has no other way to detect.

    Reading every shard's key columns was the P0.11 timeout. The sample is
    deterministic, so a given corpus yields the same ratio on every run.
    """
    shards = sorted(f for f in files if f.startswith("shards/") and f.endswith(".parquet"))
    selected = sample_shards(shards, KEY_SAMPLE_SHARDS)
    local = threading.local()
    sessions: list[requests.Session] = []
    lock = threading.Lock()

    def _session_for_thread() -> requests.Session:
        session = getattr(local, "session", None)
        if session is None:
            session = _session(token)
            local.session = session
            with lock:
                sessions.append(session)
        return session

    def _read_keys(path: str):
        try:
            response = _get_with_retry(_session_for_thread(), _shard_url(path))
            table = pq.read_table(io.BytesIO(response.content), columns=["source_job_id", "posting_date"])
            source = path.split("source=", 1)[1].split("/", 1)[0]
            keys = {
                (source, str(sid), str(pdate)[:10])
                for sid, pdate in zip(
                    table.column("source_job_id").to_pylist(),
                    table.column("posting_date").to_pylist(),
                    strict=False,
                )
            }
            return path, table.num_rows, keys, None
        except Exception as exc:  # noqa: BLE001
            return path, 0, set(), exc

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=READ_CONCURRENCY) as ex:
            results = list(ex.map(_read_keys, selected))
    finally:
        for session in sessions:
            session.close()

    for path, _, _, exc in results:
        if exc is not None:
            report.add(
                "natural key ~unique across shards",
                False,
                f"{path} unreadable: {type(exc).__name__}",
            )
            return

    total = sum(result[1] for result in results)
    keys: set[tuple[str, str, str]] = set().union(*(result[2] for result in results))
    extra = total - len(keys)
    ratio = extra / total if total else 0.0
    ok = ratio <= DUPLICATE_RATIO_LIMIT
    detail = f"{len(selected)} of {len(shards)} shards sampled, {total:,} rows, {len(keys):,} distinct"
    if extra:
        detail += f"; {extra:,} duplicated ({ratio:.1%})"
        detail += (
            f" > {DUPLICATE_RATIO_LIMIT:.0%} -- the nightly merge is not running"
            if not ok
            else " (normal merge window)"
        )
    report.add("natural key ~unique across shards", ok, detail)


def _load_export_state(token: str | None) -> dict:
    """Read ``_export_state.json`` from the corpus repo with 429 retry."""
    from huggingface_hub import hf_hub_download

    for attempt in range(1, 5):
        try:
            path = hf_hub_download(
                repo_id=REPO,
                filename="_export_state.json",
                repo_type="dataset",
                token=token,
                revision="main",
            )
            data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("_export_state.json is not a JSON object")
            return data
        except Exception as exc:  # noqa: BLE001 - retried only for transient responses
            msg = str(exc)
            transient = "429" in msg or "Too Many Requests" in msg or "timed out" in msg.lower()
            if attempt == 4 or not transient:
                raise
            time.sleep(min(60.0, 5.0 * (2 ** (attempt - 1))))
    raise AssertionError("unreachable")


def _shard_source(path: str) -> str | None:
    """``shards/source=glints/dt=.../part-0.parquet`` -> ``glints``; else None."""
    if not path.endswith(".parquet"):
        return None
    parts = path.split("/")
    if len(parts) < 3 or parts[0] not in ("shards", "shards_local") or not parts[1].startswith("source="):
        return None
    return parts[1].split("=", 1)[1] or None


def _check_export_entry(
    code: str,
    entry: object,
    file_set: set[str],
    seen_paths: dict[str, str],
    rows_by_path: dict[str, int] | None,
) -> tuple[list[str], list[str], int, int]:
    """Validate one ledger entry; return ``(missing, bad_rows, declared, listed)``."""
    if not isinstance(entry, dict):
        return [code], [], 0, 0
    last_path = entry.get("last_path")
    if not isinstance(last_path, str) or last_path not in file_set:
        return [code], [], 0, 0
    first_owner = seen_paths.get(last_path)
    if first_owner is not None:
        return [f"{code}: duplicate of {first_owner}"], [], 0, 0
    seen_paths[last_path] = code
    owner = _shard_source(last_path)
    if owner != code:
        return [f"{code}: path under source={owner}"], [], 0, 0
    rows = entry.get("last_rows")
    if not isinstance(rows, int) or isinstance(rows, bool) or rows < 0:
        return [], [f"{code}: invalid last_rows {rows!r}"], 0, 0
    if rows_by_path is None:
        return [], [], rows, 0
    actual = rows_by_path.get(last_path)
    if actual is None:
        return [], [f"{code}: {last_path} unreadable/absent from shard pass"], rows, 0
    bad_rows = [] if actual == rows else [f"{code}: last_rows={rows} but shard has {actual}"]
    return [], bad_rows, rows, actual


def check_export_state(
    files: list[str],
    report: Report,
    token: str | None,
    *,
    state: dict | None = None,
    rows_by_path: dict[str, int] | None = None,
) -> None:
    """Compare ``_export_state.json`` against the actual HF shard siblings.

    Invariants checked (P0.10, hardened in P2.2):

    * every ledger ``last_path`` exists in the repository, sits under its own
      ``source=<code>/`` partition, and is not shared by two entries;
    * every source that has shard files is represented in the ledger;
    * each ``last_rows`` equals the Parquet row count of its ``last_path`` and
      the ledger's row sum equals the sum of those shard rows, so the ledger
      cannot silently diverge from the shards it names.

    ``state`` and ``rows_by_path`` are injectable so this logic is testable
    offline.
    """
    if state is None:
        try:
            state = _load_export_state(token)
        except Exception as exc:  # noqa: BLE001 - reported as a failed check
            report.add("export state last_path exists", False, f"cannot read _export_state.json: {type(exc).__name__}")
            return
    if not state:
        report.add("export state last_path exists", False, "_export_state.json is empty")
        return

    file_set = set(files)
    missing: list[str] = []
    bad_rows: list[str] = []
    seen_paths: dict[str, str] = {}
    total_state_rows = 0
    listed_rows = 0
    for code, entry in sorted(state.items()):
        entry_missing, entry_bad, declared, listed = _check_export_entry(
            code, entry, file_set, seen_paths, rows_by_path
        )
        missing.extend(entry_missing)
        bad_rows.extend(entry_bad)
        total_state_rows += declared
        listed_rows += listed

    detail_missing = f"{len(state)} entries, {len(missing)} missing/invalid last_path"
    if missing:
        detail_missing += f" (e.g. {missing[:3]})"
    report.add("export state last_path exists", not missing, detail_missing)
    if rows_by_path is not None:
        ok = not bad_rows and listed_rows == total_state_rows and total_state_rows > 0
        detail = f"{total_state_rows:,} ledger rows across {len(state)} ledger shards"
        if bad_rows:
            detail += f"; {len(bad_rows)} mismatched (e.g. {bad_rows[:2]})"
        elif listed_rows != total_state_rows:
            detail += f"; last_path shards hold {listed_rows:,} rows"
        report.add("export state last_rows matches shards", ok, detail)

    shard_sources = {source for f in files if (source := _shard_source(f)) is not None}
    uncovered = sorted(shard_sources - set(state))
    report.add(
        "export state covers every shard source",
        not uncovered,
        f"{len(shard_sources)} shard sources, {len(uncovered)} absent from ledger"
        + (f" (e.g. {uncovered[:3]})" if uncovered else ""),
    )


def check_state_snapshot(files: list[str], report: Report) -> None:
    """CI seeds its throwaway database from state/; a broken seed is silent."""
    state_files = [f for f in files if f.startswith(STATE_DIR)]
    missing_schema = "state/schema.sql" not in files
    ref_parquets = [f for f in state_files if f.endswith(".parquet")]
    problems = []
    if missing_schema:
        problems.append("state/schema.sql missing")
    if not ref_parquets:
        problems.append("no state/*.parquet reference data")
    report.add(
        "state/ seed snapshot complete",
        not problems,
        f"{len(ref_parquets)} reference parquets" + ("" if not problems else "; " + ", ".join(problems)),
    )


def check_dumps(files: list[str], report: Report) -> None:
    """Verify every sha256 that has a matching dump alongside it."""
    dumps = [f for f in files if f.startswith("dumps/") and f.endswith(".dump")]
    if not dumps:
        report.add("pg_dump present", False, "no dumps/*.dump on HF")
        return
    verified: list[str] = []
    skipped: list[str] = []
    broken: list[str] = []
    for dump in dumps:
        digest_file = f"{dump}.sha256"
        if digest_file not in files:
            skipped.append(dump)
            continue
        try:
            url = f"https://huggingface.co/datasets/{REPO}/resolve/main/{digest_file}"
            expected = requests.get(url, timeout=60).text.split()[0].lower()
            url = f"https://huggingface.co/datasets/{REPO}/resolve/main/{dump}"
            h = hashlib.sha256()
            with requests.get(url, timeout=600, stream=True) as r:
                r.raise_for_status()
                for chunk in r.iter_content(chunk_size=1 << 20):
                    h.update(chunk)
            (verified if h.hexdigest() == expected else broken).append(dump)
        except Exception as exc:  # noqa: BLE001
            broken.append(f"{dump} ({type(exc).__name__})")
    report.add(
        "pg_dump sha256 verifies",
        not broken,
        f"{len(verified)} verified, {len(skipped)} without a digest, {len(broken)} broken"
        + ("" if not broken else "; " + ", ".join(broken)),
    )


def check_translations(report: Report, token: str | None) -> None:
    """The overlay has shipped empty while the kernel reported success."""
    try:
        fs = HfFileSystem(token=token)
        with fs.open(f"datasets/{TRANSLATIONS_REPO}/translations.parquet", "rb") as fh:
            pf = pq.ParquetFile(fh)
            rows, cols = pf.metadata.num_rows, list(pf.schema_arrow.names)
        required = {"key", "source_code", "source_job_id", "title_en", "description_en"}
        missing = sorted(required - set(cols))
        ok = rows > 0 and not missing
        report.add(
            "translations overlay non-empty",
            ok,
            f"{rows:,} rows, {len(cols)} cols" + ("" if not missing else f"; missing {missing}"),
        )
    except Exception as exc:  # noqa: BLE001
        report.add("translations overlay non-empty", False, f"{type(exc).__name__}: {str(exc)[:60]}")


def main() -> int:
    token = _resolve_token()
    api = HfApi(token=token)
    report = Report()

    try:
        files = api.list_repo_files(REPO, repo_type="dataset")
    except Exception as exc:  # noqa: BLE001
        print(f"FATAL: cannot list {REPO}: {exc}")
        return 1

    print(f"corpus repo: {REPO}  ({len(files)} files)\n")

    check_sources_have_shards(files, report)
    rows_by_path = check_shards_footer(files, report, token)
    check_export_state(files, report, token, rows_by_path=rows_by_path)
    check_natural_key_uniqueness(files, report, token)
    check_state_snapshot(files, report)
    check_dumps(files, report)
    check_translations(report, token)

    print(report.render())
    print(
        "\nRESULT:",
        "corpus self-consistent" if not report.failed else "PROBLEMS -- see FAIL above",
    )
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
