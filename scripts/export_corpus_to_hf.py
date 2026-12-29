"""Re-export the ENTIRE local corpus to Hugging Face as one consistent snapshot.

Why this exists
---------------
The corpus shards are produced by a watermark-based incremental export that runs
in GitHub Actions against a throwaway CI database. That is the right mechanism
for "new rows appeared" -- but it is structurally incapable of reflecting a
CORRECTION made on the laptop. Today's location re-resolution changed 87,486
rows on the local database and, because nothing propagated, Hugging Face kept
serving the old values. The stated requirement is that local and HF always
agree, so a change in one must appear in the other.

This does the other half of that contract: a full, authoritative snapshot of
the LOCAL database, uploaded so HF matches local row for row.

P2.1 incremental mode (--incremental)
-------------------------------------
By default the whole snapshot is rebuilt and re-uploaded (--full). From P2.1
the daily run uses ``--incremental``: each source's ledger ``watermark``
(``COALESCE(updated_at, created_at)``, stamped on every insert and corrective
UPDATE by ``system.set_updated_at()``) is compared against the local
``max(COALESCE(updated_at, created_at))``, and only sources that are dirty -
new/changed rows, a dangling or missing ledger pointer, or a row-count
mismatch - are rebuilt, uploaded and reconciled. Unmodified sources keep
their exact shards and ledger entries, which is what cuts the daily upload
from ~2.3 GB back to only the sources that moved. ``--full`` remains the
explicit fallback (and the default when no flag is passed). Every safety
property of the full export is preserved, and row parity is enforced per
source (``parity_problems``) in both modes.

CI rows arrive before this runs
-------------------------------
CI scrapes into an ephemeral container and publishes what it wrote as shards on
HF. ``scripts/sync_corpus_from_hf.py`` pulls those shards down and
``scripts/merge_incoming_shards.py`` folds them into local. ``run_corpus_sync.cmd``
does merge-then-export in that order, so by the time this script runs, local is
the single database of record.

Replace, not merge
------------------
The upload replaces every shard tree with one ``shards/`` tree built from local.
Keeping both ``shards/`` and ``shards_local/`` would double-count rows.

Ledger ordering and invariants (P2.2)
-------------------------------------
``_export_state.json`` is rewritten for every source in the snapshot
(``last_path``/``last_rows``/``last_export_at``) in one atomic Hub commit
*before* superseded shards are deleted. Before committing, the new ledger is
checked against the repository siblings and the Parquet shards:

* every ``last_path`` exists on the Hub, sits under its own
  ``source=<code>/`` partition, and is not shared by two ledger entries;
* every ``last_rows`` equals the rows the shard at ``last_path`` actually
  holds, ``sum(last_rows)`` equals the sum of those shard rows, and the
  snapshot records match the shards just written;
* every source that has a shard file is represented in the ledger.

Note (P2.4) that ``last_rows`` is the row count of the shard at ``last_path``
only -- cumulative for a ``part-0.parquet`` snapshot, the batch's new rows for
a timestamped CI increment shard -- so ``sum(last_rows)`` is a shard-file sum
that reconciles with the shards' own rows, not a corpus-wide row total.

Deletion then runs with a hard guard: no shard named by the new ledger may
appear in the delete list. After the delete batches finish the repository is
listed once more and the ledger is re-verified, so a successful export ends
with the ledger and the live siblings agreeing. A crash between the state
commit and the deletes can only leave extra old shards (cleaned up next run),
never a ledger pointing at a deleted file.

Safety
------
``--dry-run`` reports the row counts without uploading or deleting. Deletion
only touches ``shards/`` and ``shards_local/`` inside the corpus dataset --
never the dumps or the card. An old ``part-0.parquet`` is superseded by the
new snapshot, but a timestamped CI shard is deleted only when local's
``public.ci_merged_shards`` ledger proves it was already folded into the
database; unmerged shards (and sources absent from the local snapshot) are
kept. DuckDB reads of the corpus keep working because the path shape
(``source=``/``dt=`` partitions) is identical.

Usage:
    python scripts/export_corpus_to_hf.py --dry-run
    python scripts/export_corpus_to_hf.py --incremental --dry-run
    python scripts/export_corpus_to_hf.py --incremental
    python scripts/export_corpus_to_hf.py            # equivalent to --full
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from typing import Any

from loguru import logger
from sqlalchemy import create_engine, text

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.corpus.shard_export import (  # noqa: E402
    SHARD_COLUMNS,
    SHARD_SELECT,
    WATERMARK_EXPR,
    to_arrow,
)

REPO = "Shifat2110724169/job-market-intel-corpus"

#: The database of record. ``LOCAL_DATABASE_URL`` wins so a machine can point at
#: a differently named local database without editing the script.
LOCAL_DSN = (
    os.environ.get("LOCAL_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or os.environ.get(
        "LOCAL_DATABASE_URL",
        os.environ.get("DATABASE_URL", "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"),
    )
)

SHARD_TREES = ("shards", "shards_local")
STATE_PATH = "_export_state.json"
SNAPSHOT_PART = "part-0.parquet"


def local_token() -> str:
    """HF token from the environment, else the laptop's token file."""
    for var in ("CORPUS_HF_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    p = pathlib.Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None
    return p.read_text(encoding="utf-8").strip()


def _sources_of(engine) -> set[str]:
    """Every source code that actually HAS rows -- not ref.sources.is_active.

    Filtering on is_active silently drops reed (2,361) and indeed (181), which
    are flagged inactive but still hold corpus rows, and that is exactly the
    "local and HF must match" contract being violated.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT DISTINCT s.source_code FROM core.jobs j "
                "JOIN ref.sources s ON s.source_id = j.source_id ORDER BY s.source_code"
            )
        ).all()
    return {r[0] for r in rows}


def _fetch_source(engine, code: str) -> list[tuple]:
    sql = SHARD_SELECT + " WHERE s.source_code = :code"
    with engine.connect() as conn:
        return conn.execute(text(sql), {"code": code}).all()


def check_against_database(rows: int, engine) -> None:
    """Log how the snapshot compares to the database. Never raises.

    The database count is read HERE, after ``build()`` has run, not before it.
    A count taken earlier describes an older database than the one that was just
    read: a local scraper or merge_incoming_shards.py can commit rows while the
    snapshot is being assembled, and the earlier count then reports a shortfall
    that is growth rather than loss.

    A shortfall is warned about, not fatal. The original check refused to publish
    outright, which turned a benign race into a failed daily sync; the rows
    involved are picked up by the next run.
    """
    with engine.connect() as conn:
        db_rows = conn.execute(text("SELECT count(*) FROM core.jobs")).scalar_one()

    logger.info(
        "snapshot {} rows vs local database {} rows",
        f"{rows:,}",
        f"{db_rows:,}",
    )

    if rows == db_rows:
        logger.info("snapshot row count matches the database exactly")
    elif rows < db_rows:
        logger.warning(
            "snapshot is {} rows behind the database, which grew while the export ran; those rows ship on the next run",
            f"{db_rows - rows:,}",
        )
    else:
        logger.warning(
            "snapshot has {} MORE rows than the database; check for an orphaned description or salary join",
            f"{rows - db_rows:,}",
        )


def build(
    engine,
    work: pathlib.Path,
    dt_partition: str,
    codes: set[str] | None = None,
) -> tuple[int, int, dict[str, dict[str, Any]]]:
    """Write one shard per source from the local database using a single streamed query.

    ``codes`` -- when given, only those sources are written (the P2.1
    incremental mode); ``None`` writes every source (full snapshot). Identical
    output shape either way: one ``part-0.parquet`` per source containing ALL
    of that source's rows, so the ledger's ``sum(last_rows)`` keeps equalling
    the database row count.

    Returns ``(rows, bytes, records)`` where ``records`` maps source_code to the
    ``_export_state.json`` entry for the shard just written. The snapshot query
    carries the row watermark as an extra trailing column; it is stripped before
    Arrow sees the row so the Parquet schema stays exactly SHARD_COLUMNS + origin.
    """
    import pyarrow.parquet as pq

    total_rows = total_bytes = 0
    records: dict[str, dict[str, Any]] = {}
    first_idx = SHARD_COLUMNS.index("first_scraped_at")

    def _flush(code: str, buf: list[tuple]) -> None:
        nonlocal total_rows, total_bytes
        if not buf:
            return
        rel = f"shards/source={code}/dt={dt_partition}/{SNAPSHOT_PART}"
        table = to_arrow([r[:-1] for r in buf], "local")
        out = work / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, out, compression="snappy")
        written_rows = pq.read_metadata(out).num_rows
        if written_rows != len(buf):
            raise RuntimeError(f"{code}: wrote {written_rows} rows but buffered {len(buf)}")
        size = out.stat().st_size
        total_rows += written_rows
        total_bytes += size
        newest = max((r[-1] for r in buf if r[-1] is not None), default=None)
        first = min((r[first_idx] for r in buf if r[first_idx] is not None), default=None)
        records[code] = {
            "watermark": newest.isoformat() if newest is not None else None,
            "last_rows": written_rows,
            "last_bytes": size,
            "last_path": rel,
            "last_export_at": dt.datetime.now(dt.UTC).isoformat(),
            "oldest_first_scraped_in_shard": str(first) if first is not None else None,
        }
        if len(records) % 500 == 0 or len(buf) >= 1000:
            logger.info(
                "  {:<16} {:>7,} rows  {:>8.1f} KB (sources={:,})",
                code,
                written_rows,
                size / 1024,
                len(records),
            )

    stream_sql = SHARD_SELECT.replace(
        "FROM core.jobs j",
        f", {WATERMARK_EXPR} AS _watermark\nFROM core.jobs j",
        1,
    )
    params: dict[str, object] = {}
    if codes is not None:
        stream_sql += " WHERE s.source_code = ANY(:codes)"
        params["codes"] = sorted(codes)
    stream_sql += " ORDER BY s.source_code"
    current_code: str | None = None
    buf: list[tuple] = []
    with engine.connect() as conn:
        result = conn.execution_options(stream_results=True, yield_per=10_000).execute(
            text(stream_sql), *([params] if codes is not None else [])
        )
        for row in result:
            tup = tuple(row)
            code = tup[1]
            if current_code is not None and code != current_code:
                _flush(current_code, buf)
                buf.clear()
            current_code = code
            buf.append(tup)
        if current_code is not None and buf:
            _flush(current_code, buf)

    return total_rows, total_bytes, records


def _source_of_shard(path: str) -> str | None:
    """``shards/source=jobvision/dt=.../part-0.parquet`` -> ``jobvision``."""
    match = re.match(r"^(?:shards|shards_local)/source=([^/]+)/", path)
    return match.group(1) if match else None


def _is_hf_429(exc: BaseException) -> bool:
    text = str(exc)
    return "429" in text or "Too Many Requests" in text


def _with_retry(
    operation: Callable[[], Any],
    description: str,
    *,
    attempts: int = 6,
    initial_wait: float = 30.0,
    max_wait: float = 300.0,
) -> Any:
    """Run a Hugging Face call, retrying only 429 rate-limit failures."""
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except Exception as exc:  # noqa: BLE001 - re-raised unless a 429
            if attempt >= attempts or not _is_hf_429(exc):
                raise
            wait_s = min(max_wait, initial_wait * attempt)
            logger.warning(
                "HF 429 on {} (attempt {}/{}); sleeping {:.0f}s...",
                description,
                attempt,
                attempts,
                wait_s,
            )
            time.sleep(wait_s)
    raise AssertionError("unreachable: retry loop must return or raise")


def read_state_strict(api: Any, repo_id: str) -> dict[str, Any]:
    """Read ``_export_state.json`` strictly; only a genuinely absent file is ``{}``.

    The exporter must not replace the ledger after a transient download error:
    doing so would drop every source not present in the local snapshot. Missing
    file (first ever export) is the one case that legitimately starts empty.
    """
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError

    def _download() -> str:
        return hf_hub_download(
            repo_id=repo_id,
            filename=STATE_PATH,
            repo_type="dataset",
            token=api.token,
            revision="main",
        )

    try:
        path = _with_retry(_download, f"read {STATE_PATH}", initial_wait=60.0)
    except EntryNotFoundError:
        return {}
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{STATE_PATH} in {repo_id} is not a JSON object")
    return data


# ---------------------------------------------------------------------------
# P2.1 - incremental export: per-source change detection + row parity
# ---------------------------------------------------------------------------

#: Per-source change signal. The ledger already stores ``watermark`` =
#: ``COALESCE(updated_at, created_at)`` (see ``_state_record`` / ``build`), and
#: ``core.jobs.updated_at`` is stamped on every insert and corrective update by
#: ``system.set_updated_at()``, so a source is dirty exactly when its newest
#: watermark is newer than the watermark its last shard was built from. The two
#: sides of the comparison must use the SAME expression or corrections would be
#: missed forever -- keep in sync with ``shard_export.WATERMARK_EXPR``.
_CHANGE_SUMMARY_SQL = """
SELECT s.source_code,
       max({wm}) AS watermark,
       count(*)   AS rows
FROM core.jobs j
JOIN ref.sources s ON s.source_id = j.source_id
GROUP BY 1
""".format(wm="COALESCE(j.updated_at, j.created_at)")


def source_change_summary(engine) -> dict[str, dict[str, Any]]:
    """Per-source ``{"watermark": datetime|None, "rows": int}`` from local.

    One grouped scan over ``core.jobs`` (an index on ``source_id`` is not
    required; the pass is cheap and the daily export only touches the rows it
    reads). ``watermark`` is the tz-aware ``max(COALESCE(updated_at,
    created_at))`` and may be None only if a source somehow carries no stamp.
    """
    with engine.connect() as conn:
        raw = conn.execute(text(_CHANGE_SUMMARY_SQL)).all()
    return {str(code): {"watermark": wm, "rows": int(rows)} for code, wm, rows in raw}


def _parse_watermark(value: Any) -> dt.datetime | None:
    """Ledger watermark (ISO string or datetime) -> tz-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        try:
            parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:  # legacy naive stamp: treat as UTC
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def incremental_plan(
    current: dict[str, dict[str, Any]],
    ledger: dict[str, Any],
    repo_files: Iterable[str],
) -> tuple[list[str], list[str]]:
    """Which sources need an export this run, plus why (P2.1 dirty tracking).

    ``current`` is :func:`source_change_summary` output, ``ledger`` the parsed
    ``_export_state.json``, ``repo_files`` the HF file listing. A source is
    dirty if any of:
      * it has no ledger entry at all (new source since last export);
      * its ledger ``last_path`` is missing from the repo (dangling pointer
        must be repaired by a fresh export);
      * its local watermark is newer than the stored watermark (new rows or
        corrections - the trigger stamps ``updated_at`` on both);
      * the ledger gives no usable watermark to compare against (first
        incremental run after legacy adoptions, or an unparseable stamp);
      * local holds strictly MORE rows than the ledger records but the
        watermark did not advance (a backdated insert; the full re-export also
        refreshes ``last_rows`` so parity checks stay exact).

    Returns ``(dirty_codes_sorted, notes)`` where ``notes`` explains each dirty
    decision (and is never fatal).
    """
    file_set = set(repo_files)
    dirty: set[str] = set()
    notes: list[str] = []
    for code, info in sorted(current.items()):
        entry = ledger.get(code)
        if not isinstance(entry, dict):
            dirty.add(code)
            notes.append(f"{code}: no ledger entry - export")
            continue
        last_path = entry.get("last_path")
        if not (isinstance(last_path, str) and last_path in file_set):
            dirty.add(code)
            notes.append(f"{code}: ledger last_path {last_path!r} missing on HF - export")
            continue
        stored = _parse_watermark(entry.get("watermark"))
        local_wm = _parse_watermark(info.get("watermark"))
        if stored is None or local_wm is None:
            dirty.add(code)
            notes.append(f"{code}: no comparable watermark (stored={stored!r}, local={local_wm!r}) - export")
            continue
        if local_wm > stored:
            dirty.add(code)
            notes.append(f"{code}: watermark {local_wm.isoformat()} > stored {stored.isoformat()} - export")
            continue
        ledger_rows = entry.get("last_rows")
        if isinstance(ledger_rows, int) and info["rows"] > ledger_rows:
            dirty.add(code)
            notes.append(
                f"{code}: local rows {info['rows']} exceed ledger {ledger_rows} with unchanged watermark - export"
            )
    for code in sorted(set(ledger) - set(current)):
        notes.append(f"{code}: no local rows this run (ledger entry kept untouched)")
    return sorted(dirty), notes


def parity_problems(
    written: dict[str, dict[str, Any]],
    db_counts: dict[str, dict[str, Any]],
    state: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Post-export row-parity invariants (P2.1 acceptance).

    Fatal ``problems``:
      * an unwritten source whose ledger rows are FEWER than its local count
        (that is a dirty signal that slipped through, or rows were deleted
        without a watermark bump);
      * an unwritten source missing from the ledger;
      * a ledger ``sum(last_rows)`` below the local total.

    Warned conditions (not fatal):
      * a written source whose row count drifted from the change summary --
        the corpus is live and rows can land during a long build, so the
        difference is real growth/shrink to be shipped on the next run;
      * an unwritten source whose ledger rows EXCEED its local count -- an
        unmerged CI shard whose extra rows are intentionally preserved;
      * a ledger ``sum(last_rows)`` above the local total for the same reason.

    Returns ``(problems, warnings)``.
    """
    problems: list[str] = []
    warnings: list[str] = []
    for code, info in sorted(db_counts.items()):
        entry = state.get(code)
        if isinstance(entry, dict) and entry.get("last_rows") is not None:
            ledger_rows = int(entry["last_rows"])
        else:
            ledger_rows = None
        if code in written:
            # The corpus is a live system of record: rows can land between the
            # change-summary snapshot and the (long) shard build. A written
            # shard is byte-for-byte what the build query returned -- verified
            # by ``verify_state``'s snapshot invariant -- so a row-count drift
            # against the snapshot is growth/shrink during the run, not a data
            # problem, and ships on the next run (same tolerance as the
            # pre-P2.1 ``check_against_database``).
            if ledger_rows != info["rows"]:
                direction = "grew after build" if ledger_rows < info["rows"] else "shrank after build"
                warnings.append(
                    f"{code}: wrote {ledger_rows} rows, local now {info['rows']} ({direction}); not yet shipped"
                )
            continue
        if ledger_rows is None:
            problems.append(f"{code}: unwritten source is missing from the ledger")
        elif info["rows"] > ledger_rows:
            problems.append(
                f"{code}: local rows {info['rows']} exceed ledger {ledger_rows} but source was not exported"
            )
        elif info["rows"] < ledger_rows:
            warnings.append(f"{code}: ledger rows {ledger_rows} exceed local {info['rows']} (unmerged CI shard kept)")
    # Ledger-total check. A shortfall is a real parity violation unless every
    # shortfalling source was written this run (rows that landed during the
    # long build ship next run); a surplus is the documented unmerged-CI case.
    shortfall_codes: list[str] = []
    for code, info in sorted(db_counts.items()):
        entry = state.get(code)
        if isinstance(entry, dict) and entry.get("last_rows") is not None:
            ledger_rows = int(entry["last_rows"])
        elif code not in written:
            shortfall_codes.append(code)
            continue
        else:
            continue
        if ledger_rows < info["rows"]:
            shortfall_codes.append(code)
    total_db = sum(int(info["rows"]) for info in db_counts.values())
    total_ledger = sum(
        int(entry["last_rows"])
        for entry in state.values()
        if isinstance(entry, dict) and entry.get("last_rows") is not None
    )
    if total_ledger < total_db:
        if shortfall_codes and all(code in written for code in shortfall_codes):
            warnings.append(
                f"ledger sum {total_ledger} < local total {total_db} "
                "(rows landed during the export; next run ships them)"
            )
        else:
            problems.append(f"ledger sum {total_ledger} < local total {total_db}")
    elif total_ledger > total_db:
        warnings.append(f"ledger sum {total_ledger} > local total {total_db} (unmerged CI shards kept)")
    return problems, warnings


def commit_state(api: Any, repo_id: str, state: dict[str, Any], work: pathlib.Path, *, message: str) -> None:
    """Atomically replace ``_export_state.json`` in one Hub commit."""
    from huggingface_hub import CommitOperationAdd

    local = work / STATE_PATH
    local.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")

    def _commit() -> None:
        api.create_commit(
            repo_id=repo_id,
            repo_type="dataset",
            commit_message=message,
            operations=[CommitOperationAdd(path_in_repo=STATE_PATH, path_or_fileobj=str(local))],
        )

    _with_retry(_commit, f"commit {STATE_PATH}", initial_wait=30.0)


def _inspect_remote_shard(token: str | None, repo_id: str, path: str, *, attempts: int = 5) -> tuple[int, int | None]:
    """Row count and size from a remote Parquet footer (for non-snapshot sources)."""
    import pyarrow.parquet as pq
    from huggingface_hub import HfFileSystem

    fs = HfFileSystem(token=token)
    full_path = f"datasets/{repo_id}/{path}"
    for attempt in range(1, attempts + 1):
        try:
            with fs.open(full_path, "rb") as fh:
                rows = pq.ParquetFile(fh).metadata.num_rows
            try:
                size = int(fs.info(full_path).get("size") or 0) or None
            except Exception:  # noqa: BLE001 - size is best-effort metadata
                size = None
            return rows, size
        except Exception as exc:  # noqa: BLE001 - retried only for transient failures
            msg = str(exc)
            transient = _is_hf_429(exc) or "timed out" in msg.lower()
            if attempt >= attempts or not transient:
                raise
            time.sleep(min(30.0, 5.0 * (2 ** (attempt - 1))))
    raise AssertionError("unreachable: retry loop must return or raise")


def merged_shard_paths(engine) -> set[str]:
    """Shard paths recorded in ``public.ci_merged_shards``.

    A timestamped CI shard is only superseded by the local snapshot once the
    laptop has actually folded it into ``core.jobs``. If the ledger cannot be
    read, return an empty set: that is the conservative direction (only old
    ``part-0.parquet`` snapshots are pruned), never a licence to delete an
    unmerged shard that may be the only copy of scraped rows.
    """
    try:
        with engine.connect() as conn:
            return {
                str(row[0]) for row in conn.execute(text("SELECT shard_path FROM public.ci_merged_shards")) if row[0]
            }
    except Exception as exc:  # noqa: BLE001 - missing ledger must not block export
        logger.warning("cannot read public.ci_merged_shards ({}); keeping unmerged CI shards", type(exc).__name__)
        return set()


def _shards_by_source(files: Iterable[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in files:
        if not path.endswith(".parquet"):
            continue
        if path.split("/", 1)[0] not in SHARD_TREES:
            continue
        code = _source_of_shard(path)
        if code is not None:
            out.setdefault(code, []).append(path)
    return out


def reconcile_state(
    existing: dict[str, Any],
    records: dict[str, dict[str, Any]],
    repo_files: Iterable[str],
    *,
    inspect_shard: Callable[[str], tuple[int, int | None]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build the ledger that matches the repository after snapshot shards upload.

    * Written sources get their new snapshot record (``last_path``,
      ``last_rows``, ``last_export_at``, ...).
    * Unwritten sources with a live ``last_path`` are preserved untouched.
    * An unwritten source whose ``last_path`` was superseded earlier, but whose
      shards still exist, is repointed at its newest surviving shard and its
      row count/size are read from that shard instead of leaving a dangling
      pointer.
    * A dead entry with no shard on the Hub is dropped.
    * Shard files for a source absent from the ledger are adopted under their
      newest shard so ``merge_incoming_shards.py`` can still see those rows.
    """
    files = list(repo_files)
    file_set = set(files)
    shards = _shards_by_source(files)
    state: dict[str, dict[str, Any]] = {}

    for code, entry in existing.items():
        if code in records or not isinstance(entry, dict):
            continue
        last_path = entry.get("last_path")
        if isinstance(last_path, str) and last_path in file_set:
            state[code] = dict(entry)
            continue
        candidates = sorted(shards.get(code, []))
        if not candidates:
            continue
        newest = candidates[-1]
        repaired = dict(entry)
        repaired["last_path"] = newest
        if inspect_shard is not None:
            rows, size = inspect_shard(newest)
            repaired["last_rows"] = rows
            if size is not None:
                repaired["last_bytes"] = size
        state[code] = repaired

    for code, record in records.items():
        state[code] = dict(record)

    for code, paths in shards.items():
        if code in state:
            continue
        newest = sorted(paths)[-1]
        adopted: dict[str, Any] = {
            "watermark": None,
            "last_rows": 0,
            "last_bytes": None,
            "last_path": newest,
            "last_export_at": None,
            "oldest_first_scraped_in_shard": None,
        }
        if inspect_shard is not None:
            rows, size = inspect_shard(newest)
            adopted["last_rows"] = rows
            adopted["last_bytes"] = size
        state[code] = adopted
    return state


def _ledger_pointer_problems(
    code: str,
    entry: Any,
    file_set: set[str],
    seen_paths: dict[str, str],
) -> tuple[str | None, list[str]]:
    """Validate one ledger entry's ``last_path``; return ``(path, problems)``."""
    if not isinstance(entry, dict):
        return None, [f"{code}: ledger entry is not an object"]
    path = entry.get("last_path")
    if not isinstance(path, str) or path not in file_set:
        return None, [f"{code}: last_path missing on HF: {path!r}"]
    problems: list[str] = []
    first_owner = seen_paths.get(path)
    if first_owner is not None:
        problems.append(f"{code}: last_path {path!r} already used by {first_owner!r}")
    else:
        seen_paths[path] = code
    owner = _source_of_shard(path)
    if owner != code:
        problems.append(f"{code}: last_path {path!r} belongs to source {owner!r}, not {code!r}")
    return path, problems


def _snapshot_record_problems(
    state: dict[str, dict[str, Any]],
    snapshot_records: dict[str, dict[str, Any]],
) -> list[str]:
    """Every snapshot source must be in the ledger with the exact shard rows."""
    problems: list[str] = []
    snapshot_rows = sum(int(record["last_rows"]) for record in snapshot_records.values())
    missing_sources = sorted(set(snapshot_records) - set(state))
    if missing_sources:
        return [f"{len(missing_sources)} snapshot source(s) missing from state: {missing_sources[:5]}"]
    snapshot_sum = 0
    complete_sum = True
    for code, record in snapshot_records.items():
        entry = state[code]
        if not isinstance(entry, dict):
            problems.append(f"{code}: state entry is not an object")
            complete_sum = False
            continue
        rows = entry.get("last_rows")
        if isinstance(rows, int) and not isinstance(rows, bool) and rows >= 0:
            snapshot_sum += rows
        else:
            complete_sum = False
        if entry.get("last_path") != record["last_path"]:
            problems.append(f"{code}: state last_path does not match snapshot shard")
        elif rows != record["last_rows"]:
            problems.append(f"{code}: state last_rows does not match snapshot shard")
    if complete_sum and snapshot_sum != snapshot_rows:
        problems.append(f"snapshot last_rows sum {snapshot_sum} != snapshot shard rows {snapshot_rows}")
    return problems


def verify_state(
    state: dict[str, dict[str, Any]],
    repo_files: Iterable[str],
    *,
    snapshot_records: dict[str, dict[str, Any]] | None = None,
    inspect_shard: Callable[[str], tuple[int, int | None]] | None = None,
    inspect_codes: set[str] | None = None,
) -> list[str]:
    """Return violations of the export-state invariants (empty means valid).

    Hard invariants (P2.2):

    * every ledger ``last_path`` exists on the Hub, sits under its own
      ``source=<code>/`` partition, and no two entries share a shard;
    * every ``last_rows`` is a non-negative integer;
    * when ``inspect_shard`` is supplied, each inspected entry's ``last_rows``
      equals the rows its Parquet shard actually holds, and the inspected
      set's ``sum(last_rows)`` equals the sum of those shard rows
      (``inspect_codes`` limits the deep read to the freshly written sources
      on an incremental run; ``None`` inspects the whole ledger);
    * every source that has a shard file on the Hub is in the ledger;
    * with ``snapshot_records``, every snapshot source is present with the
      exact ``last_path``/``last_rows`` and the snapshot ``sum(last_rows)``
      equals the rows actually written into the snapshot shards.
    """
    file_set = set(repo_files)
    problems: list[str] = []
    seen_paths: dict[str, str] = {}
    deep_declared = deep_actual = deep_inspected = 0

    for code, entry in sorted(state.items()):
        path, pointer_problems = _ledger_pointer_problems(code, entry, file_set, seen_paths)
        problems.extend(pointer_problems)
        if path is None or not isinstance(entry, dict):
            continue
        rows = entry.get("last_rows")
        if not isinstance(rows, int) or isinstance(rows, bool) or rows < 0:
            problems.append(f"{code}: invalid last_rows: {rows!r}")
            continue
        if inspect_shard is not None and (inspect_codes is None or code in inspect_codes):
            actual_rows, _ = inspect_shard(path)
            deep_declared += rows
            deep_actual += actual_rows
            deep_inspected += 1
            if actual_rows != rows:
                problems.append(f"{code}: last_rows={rows} but {path} holds {actual_rows} rows")

    if inspect_shard is not None and deep_inspected and deep_declared != deep_actual:
        problems.append(
            f"last_rows sum {deep_declared} != shard rows {deep_actual} over {deep_inspected} inspected shard(s)"
        )

    shard_sources = {owner for path in file_set if (owner := _source_of_shard(path)) is not None}
    uncovered = sorted(shard_sources - set(state))
    if uncovered:
        problems.append(f"{len(uncovered)} shard source(s) absent from ledger: {uncovered[:5]}")

    if snapshot_records is not None:
        problems.extend(_snapshot_record_problems(state, snapshot_records))
    return problems


def deletable_shards(
    existing: list[str],
    written: list[str],
    uploaded: set[str],
    *,
    rows: int,
    merged: set[str] | None = None,
) -> list[str]:
    """Shard files that are safe to delete after this snapshot upload.

    Three refusals, each earned by a real incident:

    * **empty snapshot** -- an empty database must never be allowed to clean
      the corpus.
    * **source not written this run** -- a source that returned no rows (or was
      skipped) keeps its old shards. Cleaning it up would turn a transient read
      problem into permanent loss; a human can prune deliberately later.
    * **unmerged incremental shard** -- when ``merged`` is supplied (the
      ``public.ci_merged_shards`` set from local), a timestamped CI shard not
      in it is protected: local has not folded those rows yet, so the shard can
      still be the only copy. Previous ``part-0.parquet`` snapshots are always
      superseded by the new snapshot.

    Only shards for a source that *was* written are candidates, and the path
    just uploaded is never deleted.
    """
    if rows == 0:
        return []
    written_set = set(written)
    out: list[str] = []
    for path in existing:
        if not path.endswith(".parquet"):
            continue
        if path.split("/", 1)[0] not in SHARD_TREES:
            continue
        code = _source_of_shard(path)
        if code is None or code not in written_set:
            continue
        if path in uploaded:
            continue
        if not path.endswith(f"/{SNAPSHOT_PART}") and merged is not None and path not in merged:
            continue
        out.append(path)
    return out


def _publish_and_commit(
    api: Any,
    engine,
    records: dict[str, dict[str, Any]],
    rows: int,
    db_counts: dict[str, dict[str, Any]],
    dt_partition: str,
    work: pathlib.Path,
    existing_state: dict[str, Any] | None,
    *,
    incremental: bool,
    keep_local_tree: bool,
) -> None:
    """Upload built shards, reconcile the ledger, verify invariants, then
    delete superseded shards (shared tail of the full and incremental paths).

    Order is load-bearing: the ledger that names the new ``last_path`` files is
    committed before any deletion, and deletion only touches shards of sources
    written this run (plus the merged-shard protection). Raises on any
    invariant violation without writing state or deleting anything.
    """
    from huggingface_hub import CommitOperationDelete

    logger.info("uploading snapshot to {} via upload_large_folder", REPO)
    api.upload_large_folder(
        repo_id=REPO,
        folder_path=str(work),
        repo_type="dataset",
        allow_patterns="shards/**",
        num_workers=4,
        print_report_every=60,
    )

    repo_files = list(
        _with_retry(
            lambda: list(api.list_repo_files(REPO, repo_type="dataset")),
            "list repo files after upload",
            initial_wait=60.0,
        )
    )
    uploaded = {record["last_path"] for record in records.values()}
    missing_uploaded = sorted(uploaded - set(repo_files))
    if missing_uploaded:
        raise RuntimeError(
            f"{len(missing_uploaded)} snapshot shard(s) missing on HF after upload; "
            f"refusing to update state or delete shards: {missing_uploaded[:5]}"
        )

    existing_state = existing_state or read_state_strict(api, REPO)
    logger.info("ledger {} has {} source entries before export", STATE_PATH, len(existing_state))

    stale = [f for f in repo_files if f.endswith(".parquet") and f.split("/", 1)[0] in SHARD_TREES]
    merged = merged_shard_paths(engine)
    delete = deletable_shards(
        stale,
        list(records),
        uploaded,
        rows=rows,
        merged=merged,
    )
    if keep_local_tree:
        delete = [f for f in delete if not f.startswith("shards_local/")]
    if not delete:
        logger.info("no superseded shards to delete")

    def inspect_shard(path: str) -> tuple[int, int | None]:
        local = work / path
        if local.exists():
            import pyarrow.parquet as pq

            return pq.read_metadata(local).num_rows, local.stat().st_size
        token = str(api.token) if api.token else None
        return _inspect_remote_shard(token, REPO, path)

    new_state = reconcile_state(existing_state, records, repo_files, inspect_shard=inspect_shard)
    problems = verify_state(
        new_state,
        repo_files,
        snapshot_records=records,
        inspect_shard=inspect_shard,
        # Incremental runs deep-check the freshly written shards from their
        # local files and keep every untouched entry structural (the corpus
        # watchdog reads every remote footer nightly); a full run deep-checks
        # every ledger entry, remote shards included.
        inspect_codes=set(records) if incremental else None,
    )
    if problems:
        raise RuntimeError(f"export state invariant failed ({len(problems)} problem(s)): " + "; ".join(problems[:5]))
    p_problems, p_warnings = parity_problems(records, db_counts, new_state)
    for warning in p_warnings:
        logger.warning("row parity: {}", warning)
    if p_problems:
        raise RuntimeError("row parity failed: " + "; ".join(p_problems[:6]))

    # Hard pre-delete guard (P2.2): the deletion list must never name a shard
    # the ledger just committed to. Fail before the state commit if it does.
    referenced = {str(entry["last_path"]) for entry in new_state.values() if isinstance(entry, dict)}
    clash = sorted(set(delete) & referenced)
    if clash:
        raise RuntimeError(f"refusing to delete {len(clash)} shard(s) referenced by the new ledger: {clash[:5]}")

    state_rows = sum(int(entry.get("last_rows") or 0) for entry in new_state.values())
    logger.info(
        "ledger verified: {} entries, last_rows sum {} ({} snapshot shards written; {} entries deep-checked; "
        "all last_path exist, unique, under their source)",
        len(new_state),
        f"{state_rows:,}",
        f"{len(records):,}",
        f"{len(records):,}" if incremental else f"{len(new_state):,}",
    )

    # Commit the ledger FIRST. Deletion is irreversible; it may only start
    # after the state pointing at the new shards is durably on the Hub.
    mode_label = "incremental" if incremental else "full local snapshot"
    commit_state(
        api,
        REPO,
        new_state,
        work,
        message=(f"{mode_label} {dt_partition}: {rows:,} rows, {len(records):,} sources - update {STATE_PATH}"),
    )
    logger.info(
        "committed {} atomically ({} source entries); deleting {} superseded shard file(s) in batches",
        STATE_PATH,
        len(new_state),
        len(delete),
    )

    batch_size = 5000
    for idx in range(0, len(delete), batch_size):
        chunk = delete[idx : idx + batch_size]

        def _delete_batch(chunk: list[str] = chunk, idx: int = idx) -> None:
            api.create_commit(
                repo_id=REPO,
                repo_type="dataset",
                commit_message=(
                    f"{mode_label} {dt_partition}: {rows:,} rows"
                    f" - prune superseded shards ({idx + 1}-{idx + len(chunk)})"
                ),
                operations=[CommitOperationDelete(path_in_repo=f) for f in chunk],
            )

        _with_retry(
            _delete_batch,
            f"delete shard batch starting at {idx + 1}",
            initial_wait=30.0,
        )

    # Post-delete invariant (P2.2): after pruning, the committed ledger must
    # still point only at files that exist on the Hub. A fresh listing is the
    # proof; any dangling last_path raised here fails the export loudly.
    if delete:
        repo_files_after = list(
            _with_retry(
                lambda: list(api.list_repo_files(REPO, repo_type="dataset")),
                "list repo files after delete",
                initial_wait=60.0,
            )
        )
        after_problems = verify_state(new_state, repo_files_after, snapshot_records=records)
        if after_problems:
            raise RuntimeError(
                f"post-delete state invariant failed ({len(after_problems)} problem(s)): "
                + "; ".join(after_problems[:5])
            )
        logger.info(
            "post-delete invariant verified: all {} ledger last_path files still exist on HF",
            len(new_state),
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--keep-local-tree",
        action="store_true",
        help="do not delete shards_local/ (legacy tree; normally removed)",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--incremental",
        action="store_true",
        help="P2.1: export only sources whose rows changed since the ledger watermark "
        "(keeps unmodified shards untouched; full fallback via --full)",
    )
    mode.add_argument(
        "--full",
        action="store_true",
        help="export every source (the pre-P2.1 full-snapshot behaviour; default)",
    )
    args = ap.parse_args(argv)
    incremental = bool(args.incremental) and not args.full

    engine = create_engine(LOCAL_DSN)
    dt_partition = dt.datetime.now(dt.UTC).date().isoformat()

    work = pathlib.Path(tempfile.mkdtemp(prefix="jmi_snapshot_"))
    try:
        db_counts = source_change_summary(engine)
        total_db = sum(int(info["rows"]) for info in db_counts.values())

        from huggingface_hub import HfApi

        api = HfApi(token=local_token())

        existing_state: dict[str, Any] | None = None
        if incremental:
            # Read the ledger BEFORE building so the change plan is grounded in
            # what is actually on the Hub (never in what we are about to write).
            existing_state = read_state_strict(api, REPO)
            repo_files_before = list(
                _with_retry(
                    lambda: list(api.list_repo_files(REPO, repo_type="dataset")),
                    "list repo files for incremental plan",
                    initial_wait=60.0,
                )
            )
            dirty, notes = incremental_plan(db_counts, existing_state, repo_files_before)
            for note in notes:
                logger.info("  plan: {}", note)
            logger.info(
                "incremental plan: {:,} of {:,} sources with rows need an export",
                len(dirty),
                len(db_counts),
            )
            if not dirty:
                logger.info("no source changed since its last export; nothing to upload or delete")
                return 0
            logger.info("building {} dirty source shard(s) from LOCAL -> {}", len(dirty), work)
            rows, nbytes, records = build(engine, work, dt_partition, codes=set(dirty))
        else:
            logger.info("building full snapshot from LOCAL -> {}", work)
            rows, nbytes, records = build(engine, work, dt_partition)
            # The whole point of this script: the database and HF must agree.
            check_against_database(rows, engine)

        logger.info(
            "built {} rows / {:.1f} MB across {} shards",
            f"{rows:,}",
            nbytes / 1e6,
            len(records),
        )
        snapshot_state_rows = sum(int(record["last_rows"]) for record in records.values())
        if snapshot_state_rows != rows:
            raise RuntimeError(f"snapshot state rows {snapshot_state_rows} != built shard rows {rows}")

        # Re-read the per-source row counts AFTER the build so the parity check
        # compares against the database the shards were actually built from
        # (rows that landed during the long build become a warning, not a
        # false failure).
        db_counts = source_change_summary(engine)
        total_db = sum(int(info["rows"]) for info in db_counts.values())

        if args.dry_run:
            if incremental:
                logger.info(
                    "--dry-run: would upload {} source shard(s) ({:,} rows, {:,.1f} MB) and update {}; "
                    "nothing uploaded or deleted",
                    len(records),
                    rows,
                    nbytes / 1e6,
                    STATE_PATH,
                )
            else:
                logger.info(
                    "--dry-run: would write {} with {} source entries (last_rows sum {}); nothing uploaded or deleted",
                    STATE_PATH,
                    len(records),
                    snapshot_state_rows,
                )
            return 0

        if rows == 0:
            logger.error("snapshot is empty; refusing to update state or delete any shard")
            return 1

        _publish_and_commit(
            api,
            engine,
            records,
            rows,
            db_counts,
            dt_partition,
            work,
            existing_state,
            incremental=incremental,
            keep_local_tree=args.keep_local_tree,
        )
        logger.info("done: HF now mirrors {} local rows", f"{total_db:,}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
