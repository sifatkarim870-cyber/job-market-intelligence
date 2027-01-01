"""Fold CI-produced corpus shards back into the local Postgres database.

The problem this solves
-----------------------
CI now runs against an EPHEMERAL Postgres service container (see scrape_api.yml
for why there is no hosted database). Each job seeds that container from the
``state/`` snapshot and throws it away at the end. ``core.jobs`` is deliberately
NOT part of that snapshot -- there is no unique constraint that makes seeding
deduplication state safe -- so every CI run starts with an EMPTY ``core.jobs``
and inserts whatever it scrapes as brand-new rows.

That has two consequences, and this script exists for both:

1. **CI's shards hold rows local already has.** Local has ~112,834 rows across
   17 sources; CI re-scrapes the same boards every night. A naive re-insert
   would duplicate most of the corpus. The canonical identity is
   ``(source_id, source_job_id)`` for every row (P1.2), matching
   ``db/job_repository.py``: a re-scrape whose ``posting_date`` moved updates
   the existing row and never inserts a second one. ``job_id`` is a
   per-database sequence, so CI job 12345 and local job 12345 are unrelated
   postings. ``ON CONFLICT (source_id, source_job_id, posting_date) DO NOTHING``
   remains as a race guard for the same partition.

2. **CI's new rows would otherwise never reach local.** Shards are immutable
   and HF is the only place they exist. Without a fold-back, the next
   authoritative snapshot (``export_corpus_to_hf.py``) rebuilds ``shards/`` from
   local alone and DELETES every CI row that was never merged -- silently, and
   with the ledger (``_export_state.json``) still pointing at files that no
   longer exist. That already happened: 10 of the 17 ledger paths were missing
   from the repo on 2026-10-11.

What it does
------------
For each CI shard on the Hub that is not yet recorded as merged:

  * download the shard concurrently (bounded prefetch), read it with pyarrow
  * resolve the label columns back to ids via the ``ref.*`` lookups
    (the shard stores resolved labels, the database stores ids)
  * INSERT ... ON CONFLICT DO NOTHING on the partition unique key after a
    canonical-identity (source_id, source_job_id) pre-check
  * copy ``benefits_normalized`` onto the new ``core.jobs`` row and write the
    P1.11 bridge rows (``bridge.job_benefits`` via the shared
    ``BENEFIT_TAG_TO_NAMES`` map and the primary
    ``bridge.job_categories_map`` row) for every newly inserted job, using
    the same ``sync_job_bridges`` helper as local ingestion
  * insert ``core.job_descriptions`` rows for the descriptions
  * insert ``salary.job_salaries`` rows where salary data is present
  * record EVERY fully processed shard in ``public.ci_merged_shards`` --
    including shards whose rows all already exist locally and zero-row shards
    -- in the same transaction as its rows, so a re-run is a no-op

``part-0.parquet`` snapshots for sources already in the ledger are NOT folded
by default: they are full exports of the local database, so they cannot add a
row local does not have, and the next full export rewrites/prunes them. The
original timestamped CI shards are always folded. Sources present on the Hub
but absent from ``_export_state.json`` have all their shards folded, snapshot
included, because the ledger cannot vouch for them. ``--include-snapshots``
folds snapshots for ledger sources too (useful for recovery).

Why every processed shard is recorded: the old code only inserted a ledger row
when a *new* job was inserted. Shards where every row already existed were
re-downloaded on every run forever (tens of thousands of files) and the
exporter's ``ci_merged_shards`` deletion gate could never prune them.

``company_id`` is NOT NULL. Shards have carried ``company_name`` since
2026-11-04; before that they did not, so rows merged from older shards keep the
UNKNOWN_COMPANY sentinel. New shards resolve the real employer from the shard
instead of assigning the sentinel to every row -- that bug put 62,059 postings
behind one fabricated company and poisoned dedup, which groups on employer.

Safety
------
* ON CONFLICT DO NOTHING everywhere: local always wins a tie, which preserves
  the derived columns (requirements, responsibilities, required_skills_text)
  that local's backfill populated.
* ``--dry-run`` reports the plan and writes nothing.
* Runs inside a transaction and rolls back on error.

Usage:
    python scripts/merge_incoming_shards.py --dry-run
    python scripts/merge_incoming_shards.py
    python scripts/merge_incoming_shards.py --remerge   # ignore the merge log
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime as dt
import io
import json
import os
import pathlib
import sys
import threading
import time
from email.utils import parsedate_to_datetime

import requests
from loguru import logger
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.cleaning.pii_redaction import scrub_pii  # noqa: E402
from job_market_intel.corpus.shard_export import (
    CorpusSettings,  # noqa: E402
    resolve_token,  # noqa: E402
)
from job_market_intel.db.job_repository import sync_job_bridges  # noqa: E402
from job_market_intel.normalization.geographic_resolution import (  # noqa: E402
    resolve_and_cache_location,
)
from job_market_intel.normalization.salary_standardization import (  # noqa: E402
    classify_salary_outlier,
)

REPO = "Shifat2110724169/job-market-intel-corpus"
LOCAL_DSN = os.environ.get(
    "LOCAL_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"),
)
STATE_PATH = "_export_state.json"
SNAPSHOT_PART = "part-0.parquet"
DEFAULT_DOWNLOAD_WORKERS = 16

#: Attempts for the Hub metadata calls (``list_repo_files``, the ledger fetch).
#: A 429 on these is retried with Retry-After/backoff instead of aborting the
#: whole merge, which would then be re-run from scratch.
HF_ATTEMPTS = 6

#: Cap on per-shard row-count-mismatch warning detail lines (P2.4). Only the
#: shard named by the ledger's ``last_path`` carries an expected row count, so
#: a healthy run logs at most one per source; the cap plus a run summary keeps
#: the log readable even if a bad ledger ever carries bogus ``last_rows`` for
#: many sources at once.
ROW_MISMATCH_WARN_CAP = 100

#: The ledger of shards already folded into local. Created by this script on
#: first run; it is the ONLY durable record that a shard has been consumed,
#: because the shard files themselves are immutable and never marked.
#:
#: It lives in ``public``, not ``ref``: ``app_user`` has full DML on the tables
#: but holds no CREATE on any non-public schema, so a CREATE TABLE in ``ref``
#: fails with "permission denied for schema ref". The table is operational
#: bookkeeping rather than reference data, so ``public`` is the honest home.
LEDGER_TABLE = "public.ci_merged_shards"
LEDGER_DDL = f"""
CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} (
    shard_path      text        PRIMARY KEY,
    source_code     text        NOT NULL,
    rows_in_shard   integer     NOT NULL DEFAULT 0,
    rows_inserted   integer     NOT NULL DEFAULT 0,
    rows_conflict   integer     NOT NULL DEFAULT 0,
    merged_at       timestamptz NOT NULL DEFAULT now()
);
"""

#: Fallback for a shard row with no usable company_name. Shards written before
#: 2026-11-04 have no company column at all; newer shards resolve the real
#: employer, so this is a last resort rather than the default.
UNKNOWN_COMPANY_NAME = "(unknown -- merged from CI shard)"

#: shard columns that are labels in the Parquet but ids in the database.
#: name -> (lookup table, id column, value column, nullable-if-unknown)
_LABEL_LOOKUPS = {
    "employment_type": ("ref.employment_types", "employment_type_id", "label", False),
    "experience_level": ("ref.experience_levels", "experience_level_id", "label", False),
    "education_level": ("ref.education_levels", "education_level_id", "label", False),
    "job_category": ("ref.job_categories", "job_category_id", "label", False),
    "country_code": ("ref.countries", "country_id", "iso_code_2", True),
}

_SALARY_COLUMNS = (
    "salary_min",
    "salary_max",
    "salary_currency",
    "pay_period",
    "salary_annual_min_usd",
    "salary_annual_max_usd",
    "salary_disclosed",
    "is_negotiable",
)

_DESCRIPTION_COLUMNS = (
    "description_clean",
    "description_en",
    "requirements",
    "responsibilities",
    "required_skills_text",
    "preferred_skills_text",
    "word_count",
)

#: Conflict targets, and why they are not what the column list suggests.
#:
#: ``core.jobs`` is the only one of the three with a composite natural key, and
#: it is the one that matters: ``uq_jobs_source_natural_key (source_id,
#: source_job_id, posting_date)``. ``job_id`` is GENERATED ALWAYS AS IDENTITY
#: and is per-database, so CI job 12345 and local job 12345 are unrelated
#: postings -- conflict on ``job_id`` would silently match the wrong row.
#:
#: ``core.job_descriptions`` is PRIMARY KEY (job_id) alone and
#: ``salary.job_salaries`` is UNIQUE (job_id), so ON CONFLICT must name just
#: ``(job_id)``. Writing ``ON CONFLICT (job_id, posting_date)`` fails outright:
#: "there is no unique or exclusion constraint matching the ON CONFLICT
#: specification".
_CONFLICT = {
    "jobs": "(source_id, source_job_id, posting_date)",
    "job_descriptions": "(job_id)",
    "job_salaries": "(job_id)",
}

#: Why the ``ON CONFLICT`` target above is not the whole answer for core.jobs.
#:
#: The unique constraint is ``(source_id, source_job_id, posting_date)``, but
#: that constraint is not how a posting is identified *within a source* --
#: ``db.job_repository.save_cleaned_job`` looks the row up by
#: ``(source_id, source_job_id)`` alone and, crucially, never rewrites
#: ``posting_date``. Local therefore holds exactly one row per source_job_id,
#: permanently.
#:
#: Relying on ON CONFLICT alone let the merge disagree with that. A shard whose
#: ``posting_date`` differed from the stored row's slipped past the constraint
#: and became a second row for the same posting. Measured on the corpus
#: 2026-10-19: **2,053 over-published rows out of 131,139**, across 15
#: sources -- jobmaster 1,126, jobinja 535, jobinrwanda 150, jobvision 128,
#: and jobsearch_az 24 of its 56 (43% of that source).
#:
#: jobsearch_az is the worst because its posting date comes from the listing
#: card, which prints a year-less, often relative label: "Bu gün" (today),
#: "Dünən" (yesterday), "16 okt". The same slug read "Bu gün" at 23:53 local
#: and "16 okt" twenty minutes later, so the derived date moved and a second
#: row appeared. A source whose date is derived rather than published will
#: keep minting these.
#:
#: So the merge now pre-checks ``(source_id, source_job_id)``, matching the
#: repository, and counts an already-known posting as a conflict instead of a
#: second insert. The constraint stays as a backstop, not as the mechanism.


def _token() -> str:
    settings = CorpusSettings()
    token = resolve_token(settings)
    if token:
        return token
    # CorpusSettings reads .env and the HF_TOKEN/CORPUS_HF_TOKEN environment,
    # which is what CI provides. On the laptop the token lives in a file that
    # nothing points at by default, so fall back to it before giving up -- the
    # same order restore_state_snapshot.py uses.
    default_file = pathlib.Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None
    if default_file is not None and default_file.exists():
        return default_file.read_text(encoding="utf-8").strip()
    raise SystemExit("no HF token: set HF_TOKEN, or CORPUS_HF_TOKEN, or CORPUS_HF_TOKEN_FILE")


def _http_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _is_transient_hf_error(exc: BaseException) -> bool:
    """True when the Hub call is worth retrying: 429, 5xx, or transport trouble."""
    status = _http_status(exc)
    if status is not None:
        return status == 429 or status >= 500
    return isinstance(exc, (requests.RequestException, TimeoutError, ConnectionError))


def _retry_after_seconds(value: str | None, attempt: int, *, base: float, cap: float) -> float:
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=dt.UTC)
                seconds = (when - dt.datetime.now(dt.UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                seconds = None
        if seconds is not None:
            return min(cap, max(0.0, seconds))
    return min(cap, base * (2**attempt))


def _exception_wait(exc: BaseException, attempt: int, *, base: float = 2.0, cap: float = 180.0) -> float:
    if _http_status(exc) == 429:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) or {}
        return _retry_after_seconds(headers.get("Retry-After"), attempt, base=base, cap=cap)
    return min(60.0, 1.5 * (2**attempt))


def _close_response(response) -> None:
    close = getattr(response, "close", None)
    if close is not None:
        close()


def list_repo_files_with_retry(api, repo_id: str, *, attempts: int = HF_ATTEMPTS) -> set[str]:
    """The Hub's authoritative shard list, retried on 429/5xx/transport errors."""
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            return set(api.list_repo_files(repo_id, repo_type="dataset"))
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _is_transient_hf_error(exc):
                raise
            if attempt == attempts - 1:
                raise
            wait = _exception_wait(exc, attempt, base=5.0, cap=180.0)
            logger.warning(
                "HF list_repo_files retry {}/{} in {:.1f}s after {}: {}",
                attempt + 2,
                attempts,
                wait,
                type(exc).__name__,
                str(exc)[:120],
            )
            time.sleep(wait)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("list_repo_files failed without an exception")  # pragma: no cover


def read_ledger(api, repo_id: str) -> dict:
    """The per-source watermark ledger, exactly as shard_export.py reads it."""
    from huggingface_hub import hf_hub_download

    last_exc: Exception | None = None
    for attempt in range(HF_ATTEMPTS):
        try:
            path = hf_hub_download(
                repo_id=repo_id,
                filename=STATE_PATH,
                repo_type="dataset",
                token=api.token,
                revision="main",
            )
            return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _is_transient_hf_error(exc):
                logger.warning("could not read {}: {}", STATE_PATH, exc)
                return {}
            if attempt == HF_ATTEMPTS - 1:
                break
            wait = _exception_wait(exc, attempt, base=5.0, cap=180.0)
            logger.warning("retrying {} in {:.1f}s: {}", STATE_PATH, wait, str(exc)[:120])
            time.sleep(wait)
    logger.warning("could not read {} (after {} attempts): {}", STATE_PATH, HF_ATTEMPTS, last_exc)
    return {}


def merged_paths(engine) -> set[str]:
    """Shard paths already folded into local."""
    with engine.connect() as conn:
        exists = conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": LEDGER_TABLE}).scalar_one()
        if not exists:
            return set()
        rows = conn.execute(text(f"SELECT shard_path FROM {LEDGER_TABLE}")).all()
    return {r[0] for r in rows}


def label_maps(engine) -> dict[str, dict[str, int]]:
    """Every ref.* label -> id map the shard needs, in one pass each."""
    maps: dict[str, dict[str, int]] = {}
    with engine.connect() as conn:
        for column, (table, id_col, val_col, _) in _LABEL_LOOKUPS.items():
            rows = conn.execute(
                text(f"SELECT {val_col}::text, {id_col} FROM {table} WHERE {val_col} IS NOT NULL")
            ).all()
            maps[column] = {r[0]: r[1] for r in rows}
        maps["source_code"] = dict(conn.execute(text("SELECT source_code, source_id FROM ref.sources")).all())
        # The shard already stores normalized_title_id as the id (SHARD_SELECT
        # casts it to ::text), so it is validated against the table rather than
        # translated through it -- but only ids that actually exist are kept, so
        # a stale shard cannot write a dangling foreign key.
        known_titles = {
            r[0]
            for r in conn.execute(text("SELECT normalized_title_id FROM ref.normalized_job_titles")).all()
            if r[0] is not None
        }
        maps["normalized_title_id"] = {str(t): t for t in known_titles}
        maps["salary_currency"] = {
            str(r[0]): r[1] for r in conn.execute(text("SELECT iso_code, currency_id FROM ref.currencies")).all()
        }
    return maps


def unknown_company_id(engine) -> int:
    """Get or create the sentinel company row CI-merged jobs point at.

    ``core.companies.company_id`` is ``GENERATED ALWAYS AS IDENTITY``, so the
    column must be omitted from the INSERT entirely -- supplying it fails with
    "cannot insert a non-DEFAULT value". Omit it and take it from RETURNING.
    """
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT company_id FROM core.companies WHERE company_name = :n"),
            {"n": UNKNOWN_COMPANY_NAME},
        ).first()
        if row:
            return row[0]
        company_id = conn.execute(
            text(
                "INSERT INTO core.companies (company_name, normalized_name, is_verified) "
                "VALUES (:n, :norm, false) RETURNING company_id"
            ),
            {"n": UNKNOWN_COMPANY_NAME, "norm": UNKNOWN_COMPANY_NAME.lower()},
        ).scalar_one()
    logger.info("sentinel company created: {} (company_id={})", UNKNOWN_COMPANY_NAME, company_id)
    return company_id


def resolve_shard_companies(engine, rows: list[dict], cache: dict[str, int] | None = None) -> dict[str, int]:
    """``company_name`` -> ``company_id`` for one shard, creating missing rows.

    ``core.companies`` has no unique constraint on ``normalized_name``, so this
    is a SELECT-then-INSERT rather than ``ON CONFLICT``. The merge is a single
    process, and the cache is shared across shards, so a name is inserted at
    most once per run. Names are matched case-insensitively, matching
    ``JobRepository.get_or_create_company``.

    Old shards (before 2026-11-04) have no ``company_name`` column at all; this
    returns an empty map for them and the caller falls back to the sentinel.
    """
    cache = cache if cache is not None else {}
    by_name: dict[str, int] = {}
    names = {str(r.get("company_name")).strip() for r in rows if r.get("company_name")}
    names.discard("")
    if not names:
        return by_name

    missing: list[tuple[str, str]] = []
    for name in names:
        normalized = name.lower()
        company_id = cache.get(normalized)
        if company_id is None:
            missing.append((name, normalized))
        else:
            by_name[name] = company_id
    if not missing:
        return by_name

    with engine.begin() as conn:
        for name, normalized in missing:
            company_id = cache.get(normalized)
            if company_id is None:
                row = conn.execute(
                    text(
                        "SELECT company_id FROM core.companies WHERE normalized_name = :n ORDER BY company_id LIMIT 1"
                    ),
                    {"n": normalized},
                ).first()
                if row:
                    company_id = int(row[0])
                else:
                    company_id = int(
                        conn.execute(
                            text(
                                "INSERT INTO core.companies "
                                "(company_name, normalized_name, is_verified) "
                                "VALUES (:n, :norm, false) RETURNING company_id"
                            ),
                            {"n": name, "norm": normalized},
                        ).scalar_one()
                    )
                cache[normalized] = company_id
            by_name[name] = company_id
    return by_name


def _as_date(value) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return dt.date.fromisoformat(str(value)[:10])


def _text(value) -> str | None:
    return None if value is None else str(value)


def resolve_shard_locations(
    engine,
    rows: list[dict],
    source_code: str,
    source_id: int | None,
    cache: dict[tuple[int | None, str], int | None] | None = None,
) -> dict[str, int | None]:
    """``location_raw`` -> ``location_id`` for every distinct text in a shard.

    Why this has to happen at all: the shard carries ``location_raw`` but not
    ``location_id``. ``location_id`` is a surrogate key, per-database, exactly
    like ``job_id`` and for the same reason -- CI's 12345 is not local's 12345.
    Without this pass **every** CI-merged row in the corpus landed with
    ``location_id = NULL``. Measured on the corpus 2026-10-19: 33,388 rows with
    no country, led by glints 15,059, greenhouse 2,821, jobmaster 2,042,
    arbeitnow 1,926 and 51job 1,917 -- all of them CI-scraped sources.

    Why a separate Session rather than inside the row loop: the caller holds an
    open ``engine.begin()`` connection, and ``resolve_and_cache_location`` needs
    ``begin_nested()``/``rollback()`` to survive a concurrent-insert
    IntegrityError on ref.locations. A bare ``Connection.rollback()`` would
    abandon the whole enclosing transaction instead of rolling back to a
    savepoint, which is precisely what that function's docstring is written to
    avoid. A Session gets the savepoint semantics for free.

    ``cache`` is an optional process-wide ``(source_id, raw_location_text)``
    memo supplied by the merge loop. Without it every shard re-runs the alias
    lookup and source-country query for the same strings; across tens of
    thousands of shards the same handful of locations repeats constantly.

    A location that will not resolve is logged and stored as ``None``. Geography
    is enrichment, not identity: a row that cannot be placed is still a row, and
    dropping a whole shard over one unparsable location string would not be.
    """
    if source_id is None:
        return {}
    location_by_raw: dict[str, int | None] = {}
    with Session(engine) as geo:
        for raw in {r.get("location_raw") for r in rows if r.get("location_raw")}:
            key = (source_id, raw)
            if cache is not None and key in cache:
                location_by_raw[raw] = cache[key]
                continue
            try:
                location_by_raw[raw] = resolve_and_cache_location(geo, raw, source_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "could not resolve location {!r} for {}: {}",
                    str(raw)[:60],
                    source_code,
                    exc,
                )
                location_by_raw[raw] = None
            if cache is not None:
                cache[key] = location_by_raw[raw]
        geo.commit()
    return location_by_raw


def _coerce_ts(value) -> dt.datetime | None:
    """Normalise a shard/DB timestamp to UTC for comparisons."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.UTC)
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _is_newer(candidate, current) -> bool:
    """Whether ``last_scraped_at`` should actually advance.

    Every UPDATE on ``core.jobs`` fires audit/AFTER triggers and touches every
    index on the partition, so the old unconditional refresh rewrote hundreds
    of thousands of rows with an identical timestamp on every merge. A missing
    or unparsable candidate is never treated as newer; an unparsable stored
    value falls back to the old behaviour of applying the UPDATE.
    """
    if candidate is None:
        return False
    cand = _coerce_ts(candidate)
    if cand is None:
        return True
    cur = _coerce_ts(current)
    if cur is None:
        return True
    return cand > cur


def _prepare_rows(rows: list[dict]) -> list[tuple[dict, dt.date, str]]:
    """Rows with a usable posting_date plus their resolved date provenance."""
    prepared: list[tuple[dict, dt.date, str]] = []
    for row in rows:
        posting_date = _as_date(row.get("posting_date"))
        if posting_date is None:
            # uq_jobs_source_natural_key includes posting_date, so a row without
            # one cannot be merged at all. Never fabricate the date.
            logger.warning("skipping {}: no posting_date", row.get("source_job_id"))
            continue
        raw_source = row.get("posting_date_source")
        if raw_source in ("source", "scrape_fallback"):
            p_source = raw_source
        else:
            # Shards written before 2026-11-08 have no provenance column.
            # Infer conservatively: a date equal to the first scrape date is
            # treated as the fallback, never as a publisher date.
            first = row.get("first_scraped_at")
            first_date = first.date() if isinstance(first, dt.datetime) else _as_date(first)
            p_source = "scrape_fallback" if first_date and posting_date == first_date else "source"
        prepared.append((row, posting_date, p_source))
    return prepared


def _existing_jobs(
    conn: Connection, source_id: int | None, prepared: list[tuple[dict, dt.date, str]]
) -> dict[str, tuple]:
    """Load local rows matching a whole shard by canonical identity.

    P1.2: identity is ``(source_id, source_job_id)`` for every row, regardless
    of ``posting_date`` or ``posting_date_source``. ``posting_date`` is the
    partition key / publisher metadata, not part of identity: a re-scrape whose
    date moved must update the existing row instead of inserting a second one.
    When historical duplicates already exist, pick the same winner as
    ``dedup_source_natural_keys.py`` (latest ``last_scraped_at``, latest
    ``posting_date``, highest ``job_id``).
    """
    sids = sorted({sid for row, _, _ in prepared for sid in [_text(row.get("source_job_id"))] if sid is not None})
    if not sids:
        return {}
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT ON (source_job_id)
                   source_job_id, posting_date, job_id, last_scraped_at
            FROM core.jobs
            WHERE source_id = :source_id
              AND source_job_id = ANY(CAST(:sids AS text[]))
            ORDER BY source_job_id,
                     last_scraped_at DESC NULLS LAST,
                     posting_date DESC NULLS LAST,
                     job_id DESC
            """
        ),
        {"source_id": source_id, "sids": sids},
    ).all()
    return {str(r.source_job_id): (r.job_id, r.posting_date, r.last_scraped_at) for r in rows}


def insert_shard(
    engine,
    rows: list[dict],
    source_code: str,
    maps: dict[str, dict[str, int]],
    company_by_name: dict[str, int],
    fallback_company_id: int,
    shard_path: str,
    location_cache: dict[tuple[int | None, str], int | None] | None = None,
) -> tuple[int, int]:
    """Fold one shard's rows into local. Returns (inserted, conflicted).

    All rows and the ``public.ci_merged_shards`` upsert commit together in one
    transaction. The ledger row is written for EVERY processed shard, including
    all-conflict and zero-row shards; previously it was inserted only when a new
    job was written, so already-folded shards were re-downloaded forever and
    the exporter could never prune them.
    """
    inserted = conflicted = 0

    source_id = maps["source_code"].get(source_code)
    prepared = _prepare_rows(rows)
    location_by_raw = resolve_shard_locations(
        engine,
        [row for row, _, _ in prepared],
        source_code,
        source_id,
        location_cache,
    )

    job_sql = text(
        """
        INSERT INTO core.jobs (
            source_id, source_job_id, original_url, company_id, job_title,
            location_id,
            normalized_title_id, job_category_id, employment_type_id,
            experience_level_id, education_level_id, num_vacancies,
            visa_sponsorship, relocation_support, application_method,
            application_url, posting_date, posting_date_source, closing_date, first_scraped_at,
            last_scraped_at, job_status, content_hash, data_quality_score,
            language_code, job_title_en, benefits_normalized, created_at, updated_at
        ) VALUES (
            :source_id, :source_job_id, :original_url, :company_id, :job_title,
            :location_id,
            :normalized_title_id, :job_category_id, :employment_type_id,
            :experience_level_id, :education_level_id, :num_vacancies,
            :visa_sponsorship, :relocation_support, :application_method,
            :application_url, :posting_date, :posting_date_source, :closing_date, :first_scraped_at,
            :last_scraped_at, :job_status, :content_hash, :data_quality_score,
            :language_code, :job_title_en, :benefits_normalized, now(), now()
        )
        ON CONFLICT (source_id, source_job_id, posting_date) DO NOTHING
        RETURNING job_id
        """
    )
    update_last_sql = text(
        """
        UPDATE core.jobs
        SET last_scraped_at = GREATEST(
            COALESCE(:last_scraped_at, last_scraped_at), last_scraped_at
        )
        WHERE job_id = :job_id
        """
    )
    ledger_sql = text(
        """
        INSERT INTO public.ci_merged_shards
            (shard_path, source_code, rows_in_shard, rows_inserted, rows_conflict, merged_at)
        VALUES (:p, :s, :n, :i, :c, now())
        ON CONFLICT (shard_path) DO UPDATE SET
            source_code = EXCLUDED.source_code,
            rows_in_shard = EXCLUDED.rows_in_shard,
            rows_inserted = EXCLUDED.rows_inserted,
            rows_conflict = EXCLUDED.rows_conflict,
            merged_at = now()
        """
    )

    with engine.begin() as conn:
        existing_jobs = _existing_jobs(conn, source_id, prepared)
        salary_present: set[int] = set()
        existing_ids = {entry[0] for entry in existing_jobs.values()}
        if existing_ids:
            salary_present = {
                r[0]
                for r in conn.execute(
                    text("SELECT job_id FROM salary.job_salaries WHERE job_id = ANY(CAST(:ids AS bigint[]))"),
                    {"ids": sorted(existing_ids)},
                ).all()
            }

        for row, posting_date, p_source in prepared:
            raw_company = row.get("company_name")
            company_name = str(raw_company).strip() if raw_company else ""
            source_job_id = _text(row.get("source_job_id"))
            params = {
                "source_id": source_id,
                "source_job_id": source_job_id,
                "original_url": _text(row.get("job_url")) or "",
                "company_id": company_by_name.get(company_name, fallback_company_id),
                "job_title": _text(row.get("title_original")) or "",
                "location_id": location_by_raw.get(row.get("location_raw")),
                "posting_date": posting_date,
                "posting_date_source": p_source,
                "closing_date": _as_date(row.get("closing_date")),
                "first_scraped_at": row.get("first_scraped_at") or dt.datetime.now(dt.UTC),
                "last_scraped_at": row.get("last_scraped_at") or row.get("first_scraped_at"),
                "job_status": _text(row.get("job_status")) or "active",
                "content_hash": _text(row.get("content_hash")) or "",
                "data_quality_score": row.get("data_quality_score"),
                "language_code": _text(row.get("language_code")),
                "job_title_en": _text(row.get("title_en")),
                "benefits_normalized": _text(row.get("benefits_normalized")),
                "num_vacancies": row.get("num_vacancies"),
                "visa_sponsorship": row.get("visa_sponsorship"),
                "relocation_support": row.get("relocation_support"),
                "application_method": _text(row.get("application_method")),
                "application_url": _text(row.get("application_url")),
                "normalized_title_id": None,
                "job_category_id": None,
                "employment_type_id": None,
                "experience_level_id": None,
                "education_level_id": None,
            }
            for column in ("job_category", "employment_type", "experience_level", "education_level"):
                label = row.get(column)
                params[f"{column}_id"] = maps.get(column, {}).get(label) if label else None
            nti = row.get("normalized_title_id")
            params["normalized_title_id"] = maps["normalized_title_id"].get(str(nti)) if nti else None

            existing = existing_jobs.get(source_job_id)
            if existing is not None:
                existing_job_id, existing_posting_date, old_last = existing
                # Canonical identity (source_id, source_job_id): a shifted
                # posting_date is the same posting, not a new row. Refresh
                # liveness only when it advances, and count it as a conflict.
                if _is_newer(params["last_scraped_at"], old_last):
                    conn.execute(
                        update_last_sql,
                        {"job_id": existing_job_id, "last_scraped_at": params["last_scraped_at"]},
                    )
                    existing_jobs[source_job_id] = (
                        existing_job_id,
                        existing_posting_date,
                        params["last_scraped_at"],
                    )
                if existing_job_id not in salary_present:
                    if _insert_salary(conn, existing_job_id, existing_posting_date, row, maps):
                        salary_present.add(existing_job_id)
                conflicted += 1
                continue

            job_id = conn.execute(job_sql, params).scalar_one_or_none()
            if job_id is None:
                conflicted += 1
                continue
            inserted += 1
            existing_jobs[source_job_id] = (job_id, posting_date, params["last_scraped_at"])
            # P1.11: keep the job-derived bridge tables in step with the new
            # core.jobs row (category primary projection + benefit tags).
            sync_job_bridges(
                conn,
                job_id=job_id,
                posting_date=posting_date,
                benefits_normalized=params["benefits_normalized"],
                job_category_id=params["job_category_id"],
            )

            desc = {c: row.get(c) for c in _DESCRIPTION_COLUMNS}
            if any(v is not None for v in desc.values()):
                # P1.10: CI shards carry unscrubbed description text -- apply
                # the same PII policy the live ingestion path uses and flag the
                # row, so a fold-back never reintroduces contact details.
                desc = {
                    **desc,
                    "description_clean": scrub_pii(desc.get("description_clean")),
                    "description_en": scrub_pii(desc.get("description_en")),
                }
                conn.execute(
                    text(
                        """
                        INSERT INTO core.job_descriptions (
                            job_id, posting_date, description_clean, description_en,
                            requirements, responsibilities, required_skills_text,
                            preferred_skills_text, word_count,
                            pii_scrubbed, pii_scrubbed_at
                        ) VALUES (
                            :job_id, :posting_date, :description_clean, :description_en,
                            :requirements, :responsibilities, :required_skills_text,
                            :preferred_skills_text, :word_count,
                            true, now()
                        )
                        ON CONFLICT (job_id) DO NOTHING
                        """
                    ),
                    {"job_id": job_id, "posting_date": posting_date, **desc},
                )

            # A salary row is written whenever the shard says ANYTHING about
            # pay -- not only when it carries a figure.
            if _insert_salary(conn, job_id, posting_date, row, maps):
                salary_present.add(job_id)

        conn.execute(
            ledger_sql,
            {
                "p": shard_path,
                "s": source_code,
                "n": len(rows),
                "i": inserted,
                "c": conflicted,
            },
        )

    return inserted, conflicted


def _insert_salary(
    conn: Connection,
    job_id: int,
    posting_date: str,
    row: dict,
    maps: dict,
) -> bool:
    """Write the job's ``salary.job_salaries`` row, if the shard says anything.

    A salary row is written whenever the shard says ANYTHING about pay -- not
    only when it carries a figure.

    The bug this fixes
    -----------------
    The condition used to be "salary_min is not None or salary_max is not
    None", so a shard row with no amount contributed NO salary row at all --
    and with it went the currency and the pay period the shard had carried.
    Measured on the corpus 2026-10-19: for **every** source, the number of
    jobs holding a salary.job_salaries row equalled the number of shard rows
    carrying a pay_period, exactly -- because the merge only kept a salary
    row when a figure came with it. 27,679 of 132,808 jobs (20.8%) ended up
    with no salary row, while the locally-created rows for the same source
    (which ``job_repository`` always gives one) had one. So the same source's
    rows were stored differently depending on whether CI or the local run
    created them.

    The exporter LEFT JOINs ``salary.job_salaries``, so the shard tells the
    two cases apart cleanly: ``salary_disclosed`` is NULL for a job with no
    salary record and False for one with a placeholder row. "Anything at all"
    therefore means: a disclosed flag present (True or False), a currency, or
    a pay period.

    A source that reports no currency, no pay period and no disclosed flag
    still gets no row -- the behaviour is unchanged for a shard that genuinely
    has nothing to say.

    P1.7 (P2.7 fix): the shard carries the normalized USD bounds but not the
    outlier flag, and ``salary.job_salaries`` enforces (schema CHECK) that any
    row whose normalized annual bound exceeds $1M must be flagged with a
    closed-set reason. The merge therefore recomputes the flag with the same
    ``classify_salary_outlier`` rule ingestion uses; without it, a shard with
    an over-$1M bound failed the CHECK, rolled back the whole shard, and
    blocked the nightly merge (observed 2026-12-28: 58 shards failed with
    ``ck_job_salaries_outlier_flagged_above_1m``).

    Returns True when this row carried a salary signal (whether or not the
    INSERT was a conflict), so the caller can skip repeat checks for the same
    job within the shard.
    """
    if not (
        row.get("salary_disclosed") is not None
        or row.get("salary_currency")
        or row.get("pay_period")
        or row.get("salary_min") is not None
        or row.get("salary_max") is not None
    ):
        return False
    is_outlier, outlier_reason = classify_salary_outlier(
        row.get("salary_annual_min_usd"),
        row.get("salary_annual_max_usd"),
    )
    conn.execute(
        text(
            """
            INSERT INTO salary.job_salaries (
                job_id, posting_date, salary_min, salary_max, currency_id,
                pay_period, salary_disclosed, is_negotiable,
                normalized_annual_min_usd, normalized_annual_max_usd,
                is_salary_outlier, salary_outlier_reason, is_salary_valid
            ) VALUES (
                :job_id, :posting_date, :salary_min, :salary_max, :currency_id,
                :pay_period, :salary_disclosed, :is_negotiable,
                :normalized_annual_min_usd, :normalized_annual_max_usd,
                :is_salary_outlier, :salary_outlier_reason, :is_salary_valid
            )
            ON CONFLICT (job_id) DO NOTHING
            """
        ),
        {
            "job_id": job_id,
            "posting_date": posting_date,
            "salary_min": row.get("salary_min"),
            "salary_max": row.get("salary_max"),
            "currency_id": maps.get("salary_currency", {}).get(str(row.get("salary_currency")))
            if row.get("salary_currency")
            else None,
            "pay_period": _text(row.get("pay_period")),
            "salary_disclosed": bool(row.get("salary_disclosed")),
            "is_negotiable": row.get("is_negotiable"),
            "normalized_annual_min_usd": row.get("salary_annual_min_usd"),
            "normalized_annual_max_usd": row.get("salary_annual_max_usd"),
            "is_salary_outlier": bool(is_outlier),
            "salary_outlier_reason": outlier_reason,
            # P1.1 quarantine flag, mirroring salary_is_valid() / the schema.
            "is_salary_valid": bool(
                row.get("salary_disclosed")
                and (row.get("salary_annual_min_usd") or 0) > 0
                and (row.get("salary_annual_max_usd") or 0) > 0
                and not bool(is_outlier)
            ),
        },
    )
    return True


def resolve_shard_paths(code: str, entry: dict, repo_files: set[str]) -> list[str]:
    """The shard files to fold for one source, newest first.

    The ledger's ``last_path`` is a hint, and it goes stale: a snapshot export
    rewrites a source's shard under a new name and leaves the ledger pointing
    at the old one. Measured 2026-10-19: **32 of 44** sources had a
    ``last_path`` that was no longer in the repository -- every one of them
    re-exported as ``part-0.parquet`` -- so the merge skipped them with a 404
    and a warning, and a ``--remerge`` repaired a quarter of the corpus while
    appearing to succeed.

    So the repository is the authority on which file exists, and the ledger is
    only used for the row count.

    **Every** shard for the source is returned, not just the newest, and this
    is not tidiness. A source that CI scraped keeps its original
    timestamped shard alongside the consolidated ``part-0.parquet``, and the
    two do not carry the same data: ``part-0.parquet`` is an export of the
    already-merged local database, so it has lost the pay information the
    merge discarded, while the original CI shard still has it. Measured
    2026-10-19: ``arbeitnow``'s original shard carries a pay_period on
    300/300 rows and its consolidated one on 353/2,285.

    Folding the original alongside the consolidated is therefore the only way
    to recover what was lost -- and it is safe, because every insert is
    ``ON CONFLICT ... DO NOTHING``.

    The order of the returned paths does not affect the result: the
    consolidated export has ``salary_disclosed`` NULL for the rows that lost
    their salary record, so it triggers no insert at all, and the original CI
    shard -- which has the flag -- is what fills the gap. The ledger's path
    is listed first because it is the authoritative one.
    """
    prefix = f"shards/source={code}/"
    current = sorted(f for f in repo_files if f.startswith(prefix) and f.endswith(".parquet"))
    if not current:
        return []
    # The ledger's path first when it exists -- it is the authoritative
    # "newest" shard -- then the rest, newest first.
    last = entry.get("last_path")
    ordered: list[str] = []
    if last and last in current:
        ordered.append(last)
    ordered.extend(sorted((f for f in current if f not in ordered), reverse=True))
    return ordered


def _shards_by_source(repo_files: set[str]) -> dict[str, set[str]]:
    """Group repo parquet paths by their ``source=<code>`` directory in one pass."""
    grouped: dict[str, set[str]] = {}
    prefix = "shards/source="
    for path in repo_files:
        if not (path.startswith(prefix) and path.endswith(".parquet")):
            continue
        rest = path[len(prefix) :]
        code, sep, _ = rest.partition("/")
        if sep and code:
            grouped.setdefault(code, set()).add(path)
    return grouped


def _shard_sources(repo_files: set[str]) -> set[str]:
    """Every source_code that has at least one parquet shard in the repo."""
    return set(_shards_by_source(repo_files))


def plan(
    ledger: dict,
    already: set[str],
    only: str | None,
    repo_files: set[str] | None = None,
    *,
    include_snapshots: bool = False,
) -> list[tuple[str, str, int]]:
    """Shards not yet folded into local, including orphan shard sources.

    Ledger sources contribute their timestamped CI shards. Their
    ``part-0.parquet`` snapshots are full exports of local and are skipped
    unless ``include_snapshots`` is set. Sources that have shards on the Hub
    but no ledger entry are folded unconditionally (snapshot included): the
    ledger cannot vouch for them, and the previous code never saw them at all.

    ``expected_rows`` is only meaningful for the ledger's ``last_path``; older
    CI shards are compared against their own actual row count.
    """
    repo_files = repo_files if repo_files is not None else set()
    by_source = _shards_by_source(repo_files)
    out: list[tuple[str, str, int]] = []
    for code, entry in sorted(ledger.items()):
        if only and code != only:
            continue
        if not isinstance(entry, dict):
            entry = {}
        last_path = entry.get("last_path")
        last_rows = entry.get("last_rows")
        if not isinstance(last_rows, int) or isinstance(last_rows, bool) or last_rows < 0:
            last_rows = 0
        for path in resolve_shard_paths(code, entry, by_source.get(code, set())):
            if path in already:
                continue
            if not include_snapshots and path.endswith(f"/{SNAPSHOT_PART}"):
                continue
            out.append((code, path, last_rows if path == last_path else 0))

    for code in sorted(set(by_source) - set(ledger)):
        if only and code != only:
            continue
        for path in resolve_shard_paths(code, {}, by_source[code]):
            if path in already:
                continue
            out.append((code, path, 0))
    return out


def _download_shard(
    session: requests.Session,
    repo_id: str,
    path: str,
    *,
    attempts: int = 6,
) -> bytes:
    """Fetch one shard's Parquet bytes with bounded retries on 429/5xx/timeouts."""
    from huggingface_hub import hf_hub_url

    url = hf_hub_url(repo_id=repo_id, filename=path, repo_type="dataset", revision="main")
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            response = session.get(url, timeout=(15, 180))
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == attempts - 1 or not _is_transient_hf_error(exc):
                raise
            wait = min(30.0, 1.5 * (2**attempt))
            logger.warning(
                "download retry {} (attempt {}/{}): {}",
                path,
                attempt + 1,
                attempts,
                str(exc)[:120],
            )
            time.sleep(wait)
            continue
        if response.status_code == 429:
            wait = _retry_after_seconds(response.headers.get("Retry-After"), attempt, base=2.0, cap=180.0)
            if attempt == attempts - 1:
                _close_response(response)
                raise requests.HTTPError(f"429 Too Many Requests for {path}", response=response)
            _close_response(response)
            logger.warning(
                "HF 429 downloading {} (attempt {}/{}); sleeping {:.1f}s",
                path,
                attempt + 1,
                attempts,
                wait,
            )
            time.sleep(wait)
            continue
        if response.status_code >= 500:
            if attempt == attempts - 1:
                response.raise_for_status()
            wait = min(30.0, 1.5 * (2**attempt))
            _close_response(response)
            logger.warning(
                "HF {} downloading {} (attempt {}/{}); sleeping {:.1f}s",
                response.status_code,
                path,
                attempt + 1,
                attempts,
                wait,
            )
            time.sleep(wait)
            continue
        try:
            response.raise_for_status()
        except requests.RequestException:
            _close_response(response)
            raise
        return response.content
    if last_exc is not None:
        raise last_exc
    raise requests.HTTPError(f"download failed without an exception: {path}")


def _download_session(token: str, workers: int, *, pool_size: int | None = None) -> requests.Session:
    from requests.adapters import HTTPAdapter

    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {token}"
    size = pool_size if pool_size is not None else workers + 4
    adapter = HTTPAdapter(pool_connections=size, pool_maxsize=size, max_retries=0)
    session.mount("https://", adapter)
    return session


def _iter_downloads(
    candidates: list[tuple[str, str, int]],
    fetch,
    *,
    workers: int,
    max_prefetch: int | None = None,
):
    """Yield ``(item, future)`` in plan order with a bounded download window.

    The window (``max(2, workers * 4)`` by default) bounds how many shard
    downloads sit in flight or queued at once. If the consumer breaks early --
    a ``KeyboardInterrupt`` on ``future.result()``, say -- queued downloads are
    cancelled instead of making the process wait for every prefetched shard:
    an interrupted merge resumes from ``public.ci_merged_shards``, which is
    written atomically with each shard's rows, so the already-downloaded-but-
    unmerged shards are simply fetched again.
    """
    window = max_prefetch if max_prefetch is not None else max(2, workers * 4)
    iterator = iter(candidates)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers))
    pending: collections.deque = collections.deque()

    def _submit_one() -> bool:
        try:
            item = next(iterator)
        except StopIteration:
            return False
        pending.append((item, pool.submit(fetch, item[1])))
        return True

    try:
        for _ in range(window):
            if not _submit_one():
                break
        while pending:
            item, future = pending.popleft()
            _submit_one()
            yield item, future
    finally:
        if pending:
            for _, future in pending:
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)


def process_candidates(
    candidates: list[tuple[str, str, int]],
    fetch,
    store,
    *,
    workers: int,
    max_prefetch: int | None = None,
    dry_run: bool = False,
    mismatch_warn_cap: int = ROW_MISMATCH_WARN_CAP,
) -> dict[str, int]:
    """Fold candidates with bounded downloads and per-shard error isolation.

    ``fetch(path) -> bytes`` downloads a shard; ``store(code, path, rows)``
    folds one shard and returns ``(inserted, conflicted)`` -- the real
    implementation is ``insert_shard`` with its per-shard transaction that
    records ``public.ci_merged_shards`` atomically with the rows. A shard that
    fails to download, parse, or persist is counted as failed and left
    unrecorded, so the next run (whose ``plan()`` excludes every recorded shard)
    retries exactly the failures: that is the resumability contract.

    Row-count mismatches are counted in ``row_mismatches``. Only the ledger's
    exact ``last_path`` carries an expected count, so a correct run logs at
    most one detail line per source; detail lines are capped at
    ``mismatch_warn_cap`` and followed by one run summary (P2.4).
    """
    import pyarrow.parquet as pq

    total_in = total_new = total_conflict = 0
    processed = failed = row_mismatches = 0
    for (code, path, expected_rows), future in _iter_downloads(
        candidates,
        fetch,
        workers=workers,
        max_prefetch=max_prefetch,
    ):
        try:
            content = future.result()
        except Exception as exc:  # noqa: BLE001
            logger.error("{}: shard not downloadable ({}); NOT recorded: {}", code, str(exc)[:120], path)
            failed += 1
            continue

        try:
            table = pq.read_table(io.BytesIO(content))
            rows = table.to_pylist()
        except Exception as exc:  # noqa: BLE001
            logger.error("{}: unreadable shard ({}) {}; NOT recorded", code, str(exc)[:120], path)
            failed += 1
            continue

        missing = [c for c in ("source_job_id", "posting_date") if c not in table.column_names]
        if missing:
            logger.error("{}: shard lacks required column(s) {} {}; NOT recorded", code, missing, path)
            failed += 1
            continue

        # The ledger's last_rows is the row count of the Parquet file at
        # last_path (cumulative for a part-0 snapshot, the batch's rows for a
        # timestamped CI shard). A shard holding fewer is truncated or was
        # replaced, and merging it silently would under-count; a shard holding
        # more suggests the ledger or the file is stale. Warn rather than
        # abort: one bad shard must not stop the other sources from folding
        # back, and a stale expected count is not a reason to skip rows.
        if expected_rows and len(rows) != expected_rows:
            row_mismatches += 1
            if row_mismatches <= mismatch_warn_cap:
                logger.warning(
                    "{:<14} shard holds {} rows but the ledger recorded {} for its last_path: {}",
                    code,
                    f"{len(rows):,}",
                    f"{expected_rows:,}",
                    path,
                )

        logger.info("{:<14} {} rows in {}", code, f"{len(rows):,}", path)
        if dry_run:
            total_in += len(rows)
            processed += 1
            continue

        try:
            inserted, conflicted = store(code, path, rows)
        except Exception as exc:  # noqa: BLE001
            logger.error("{}: merge failed ({}); shard NOT recorded: {}", code, str(exc)[:160], path)
            failed += 1
            continue

        logger.info(
            "{:<14} {:>7,} inserted, {:>7,} already in local (conflict)",
            code,
            inserted,
            conflicted,
        )
        total_in += len(rows)
        total_new += inserted
        total_conflict += conflicted
        processed += 1
        if processed % 500 == 0:
            logger.info(
                "progress: {} shards processed, {} rows read, {} inserted, {} conflicts, {} failed",
                processed,
                f"{total_in:,}",
                f"{total_new:,}",
                f"{total_conflict:,}",
                failed,
            )
    if row_mismatches:
        logger.warning(
            "{} shard(s) held a different row count than their ledger last_rows "
            "(last_rows always names the Parquet rows of the shard at last_path: "
            "cumulative for part-0 snapshots, batch rows for timestamped CI shards)",
            row_mismatches,
        )
    return {
        "rows": total_in,
        "inserted": total_new,
        "conflicts": total_conflict,
        "processed": processed,
        "failed": failed,
        "row_mismatches": row_mismatches,
    }


def main(argv: list[str] | None = None) -> int:  # noqa: C901 - one linear CLI flow
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--dsn", default=LOCAL_DSN)
    ap.add_argument(
        "--remerge",
        action="store_true",
        help=("re-fold shards already recorded in public.ci_merged_shards (ON CONFLICT keeps it safe)"),
    )
    ap.add_argument("--source", help="merge one source_code only")
    ap.add_argument(
        "--download-workers",
        type=int,
        default=DEFAULT_DOWNLOAD_WORKERS,
        help="concurrent parquet downloads (bounded prefetch; default %(default)s)",
    )
    ap.add_argument(
        "--include-snapshots",
        action="store_true",
        help="also fold part-0.parquet snapshots for ledger sources (default: skip; orphan sources always included)",
    )
    args = ap.parse_args(argv)
    if args.download_workers < 1:
        ap.error("--download-workers must be >= 1")

    from huggingface_hub import HfApi

    token = _token()
    api = HfApi(token=token)
    ledger = read_ledger(api, args.repo)
    if not ledger:
        logger.error("{} is empty or unreadable; nothing to merge", STATE_PATH)
        return 1

    engine = create_engine(args.dsn)
    already = set() if args.remerge else merged_paths(engine)
    if not already and not args.remerge:
        with engine.begin() as conn:
            conn.execute(text(LEDGER_DDL))
        already = merged_paths(engine)

    repo_files = list_repo_files_with_retry(api, args.repo)
    candidates = plan(
        ledger,
        already,
        args.source,
        repo_files=repo_files,
        include_snapshots=args.include_snapshots,
    )

    logger.info(
        "ledger has {} sources; {} not yet merged ({} already recorded); {} shard files in repo",
        len(ledger),
        len(candidates),
        len(already),
        len(repo_files),
    )
    if not candidates:
        logger.info("nothing to merge")
        return 0

    maps = label_maps(engine)
    known_sources = set(maps["source_code"])
    unknown = sorted({code for code, _, _ in candidates if code not in known_sources})
    if unknown:
        logger.error(
            "{} shard source(s) absent from ref.sources; NOT merging them: {}",
            len(unknown),
            unknown[:10],
        )
        candidates = [item for item in candidates if item[0] in known_sources]
        if not candidates:
            return 1

    company_cache: dict[str, int] = {}
    location_cache: dict[tuple[int | None, str], int | None] = {}
    fallback_company_id = 0 if args.dry_run else unknown_company_id(engine)

    local_session = threading.local()
    sessions: list[requests.Session] = []
    sessions_lock = threading.Lock()

    def _fetch(path: str) -> bytes:
        session = getattr(local_session, "session", None)
        if session is None:
            # One Session per worker: requests.Session mutates cookie state and
            # is not documented as safe to share across threads.
            session = _download_session(token, args.download_workers, pool_size=4)
            local_session.session = session
            with sessions_lock:
                sessions.append(session)
        return _download_shard(session, args.repo, path)

    def _store(code: str, path: str, rows: list[dict]) -> tuple[int, int]:
        company_by_name = resolve_shard_companies(engine, rows, company_cache)
        return insert_shard(
            engine,
            rows,
            code,
            maps,
            company_by_name,
            fallback_company_id,
            path,
            location_cache,
        )

    try:
        outcome = process_candidates(
            candidates,
            _fetch,
            _store,
            workers=args.download_workers,
            max_prefetch=max(8, args.download_workers * 4),
            dry_run=args.dry_run,
        )
    except KeyboardInterrupt:
        logger.warning(
            "merge interrupted; shards committed so far are recorded in {} and will be skipped on the next run",
            LEDGER_TABLE,
        )
        return 130
    finally:
        for session in sessions:
            session.close()

    total_in = outcome["rows"]
    total_new = outcome["inserted"]
    total_conflict = outcome["conflicts"]
    failed = outcome["failed"]

    if args.dry_run:
        logger.info("--dry-run: would have processed {} rows; nothing written", f"{total_in:,}")
        return 1 if failed or unknown else 0

    logger.info(
        "merge complete: {} rows read, {} new, {} already present locally",
        f"{total_in:,}",
        f"{total_new:,}",
        f"{total_conflict:,}",
    )
    if failed or unknown:
        logger.error(
            "merge finished with {} failed shard(s) and {} unknown source(s); unrecorded shards will be retried",
            failed,
            len(unknown),
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
