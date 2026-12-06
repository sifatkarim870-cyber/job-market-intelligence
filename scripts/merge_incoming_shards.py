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
   would duplicate most of the corpus. ``ON CONFLICT`` against
   ``uq_jobs_source_natural_key (source_id, source_job_id, posting_date)``
   makes the load idempotent, which is why the merge key is that constraint and
   not ``job_id``: ``job_id`` is a per-database sequence, so CI job 12345 and
   local job 12345 are unrelated postings.

2. **CI's new rows would otherwise never reach local.** Shards are immutable
   and HF is the only place they exist. Without a fold-back, the next
   authoritative snapshot (``export_corpus_to_hf.py``) rebuilds ``shards/`` from
   local alone and DELETES every CI row that was never merged -- silently, and
   with the ledger (``_export_state.json``) still pointing at files that no
   longer exist. That already happened: 10 of the 17 ledger paths were missing
   from the repo on 2026-10-11.

What it does
------------
For each CI shard named in ``_export_state.json`` that is not yet recorded as
merged:

  * download the shard, read it with pyarrow
  * resolve the label columns back to ids via the ``ref.*`` lookups
    (the shard stores resolved labels, the database stores ids)
  * INSERT ... ON CONFLICT DO NOTHING on the natural key
  * insert ``core.job_descriptions`` rows for the descriptions
  * insert ``salary.job_salaries`` rows where salary data is present
  * record the shard in ``public.ci_merged_shards`` so a re-run is a no-op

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
import datetime as dt
import json
import pathlib
import sys

from loguru import logger
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.corpus.shard_export import (
    CorpusSettings,  # noqa: E402
    resolve_token,  # noqa: E402
)
from job_market_intel.normalization.geographic_resolution import (  # noqa: E402
    resolve_and_cache_location,
)

REPO = "Shifat2110724169/job-market-intel-corpus"
LOCAL_DSN = "postgresql+psycopg://app_user:changeme@localhost:5432/job_market_intelligence"
STATE_PATH = "_export_state.json"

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
    default_file = pathlib.Path(
        r"D:\Research_Project\JobMarketAnalysisPlatform\DataBase\Hugging_Face_token.txt"
    )
    if default_file.exists():
        return default_file.read_text(encoding="utf-8").strip()
    raise SystemExit("no HF token: set HF_TOKEN, or CORPUS_HF_TOKEN, or CORPUS_HF_TOKEN_FILE")


def read_ledger(api, repo_id: str) -> dict:
    """The per-source watermark ledger, exactly as shard_export.py reads it."""
    from huggingface_hub import hf_hub_download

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
        logger.warning("could not read {}: {}", STATE_PATH, exc)
        return {}


def merged_paths(engine) -> set[str]:
    """Shard paths already folded into local."""
    with engine.connect() as conn:
        exists = conn.execute(
            text("SELECT to_regclass(:t) IS NOT NULL"), {"t": LEDGER_TABLE}
        ).scalar_one()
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
        maps["source_code"] = dict(
            conn.execute(text("SELECT source_code, source_id FROM ref.sources")).all()
        )
        # The shard already stores normalized_title_id as the id (SHARD_SELECT
        # casts it to ::text), so it is validated against the table rather than
        # translated through it -- but only ids that actually exist are kept, so
        # a stale shard cannot write a dangling foreign key.
        known_titles = {
            r[0]
            for r in conn.execute(
                text("SELECT normalized_title_id FROM ref.normalized_job_titles")
            ).all()
            if r[0] is not None
        }
        maps["normalized_title_id"] = {str(t): t for t in known_titles}
        maps["salary_currency"] = {
            str(r[0]): r[1]
            for r in conn.execute(text("SELECT iso_code, currency_id FROM ref.currencies")).all()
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


def resolve_shard_companies(
    engine, rows: list[dict], cache: dict[str, int] | None = None
) -> dict[str, int]:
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

    with engine.begin() as conn:
        for name in names:
            normalized = name.lower()
            company_id = cache.get(normalized)
            if company_id is None:
                row = conn.execute(
                    text(
                        "SELECT company_id FROM core.companies "
                        "WHERE normalized_name = :n ORDER BY company_id LIMIT 1"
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

    A location that will not resolve is logged and stored as ``None``. Geography
    is enrichment, not identity: a row that cannot be placed is still a row, and
    dropping a whole shard over one unparsable location string would not be.
    """
    if source_id is None:
        return {}
    location_by_raw: dict[str, int | None] = {}
    with Session(engine) as geo:
        for raw in {r.get("location_raw") for r in rows if r.get("location_raw")}:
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
        geo.commit()
    return location_by_raw


def insert_shard(
    engine,
    rows: list[dict],
    source_code: str,
    maps: dict[str, dict[str, int]],
    company_by_name: dict[str, int],
    fallback_company_id: int,
    shard_path: str,
) -> tuple[int, int]:
    """Fold one shard's rows into local. Returns (inserted, conflicted)."""
    inserted = conflicted = 0

    source_id = maps["source_code"].get(source_code)
    location_by_raw = resolve_shard_locations(engine, rows, source_code, source_id)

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
            language_code, job_title_en, created_at, updated_at
        ) VALUES (
            :source_id, :source_job_id, :original_url, :company_id, :job_title,
            :location_id,
            :normalized_title_id, :job_category_id, :employment_type_id,
            :experience_level_id, :education_level_id, :num_vacancies,
            :visa_sponsorship, :relocation_support, :application_method,
            :application_url, :posting_date, :posting_date_source, :closing_date, :first_scraped_at,
            :last_scraped_at, :job_status, :content_hash, :data_quality_score,
            :language_code, :job_title_en, now(), now()
        )
        ON CONFLICT (source_id, source_job_id, posting_date) DO NOTHING
        RETURNING job_id
        """
    )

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

        raw_company = row.get("company_name")
        company_name = str(raw_company).strip() if raw_company else ""
        params = {
            "source_id": maps["source_code"].get(source_code),
            "source_job_id": _text(row.get("source_job_id")),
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

        with engine.begin() as conn:
            if p_source == "scrape_fallback":
                existing = conn.execute(
                    text(
                        "SELECT job_id, posting_date FROM core.jobs "
                        "WHERE source_id = :source_id AND source_job_id = :source_job_id "
                        "ORDER BY first_scraped_at, posting_date LIMIT 1"
                    ),
                    {"source_id": params["source_id"], "source_job_id": params["source_job_id"]},
                ).first()
            else:
                existing = conn.execute(
                    text(
                        "SELECT job_id, posting_date FROM core.jobs "
                        "WHERE source_id = :source_id AND source_job_id = :source_job_id "
                        "AND posting_date = :posting_date LIMIT 1"
                    ),
                    {
                        "source_id": params["source_id"],
                        "source_job_id": params["source_job_id"],
                        "posting_date": posting_date,
                    },
                ).first()

            if existing is not None:
                # Already have this posting, possibly under a different
                # posting_date. Refresh liveness and count it as a conflict.
                conn.execute(
                    text(
                        "UPDATE core.jobs SET last_scraped_at = GREATEST("
                        "COALESCE(:last_scraped_at, last_scraped_at), last_scraped_at) "
                        "WHERE job_id = :job_id"
                    ),
                    {"job_id": existing.job_id, "last_scraped_at": params["last_scraped_at"]},
                )
                # The salary row is still written here. It used to be skipped
                # by the `continue` below, which meant a job that already
                # existed could never gain a salary record from a shard that
                # carried one -- and, with the figure-only condition, a job
                # whose posting had been merged before it had no salary row at
                # all and no way to get one. The same is true of the job's
                # description, which this path also skipped.
                _insert_salary(conn, existing.job_id, existing.posting_date, row, maps)
                conflicted += 1
                continue

            job_id = conn.execute(job_sql, params).scalar_one_or_none()
            if job_id is None:
                conflicted += 1
                continue
            inserted += 1

            desc = {c: row.get(c) for c in _DESCRIPTION_COLUMNS}
            if any(v is not None for v in desc.values()):
                conn.execute(
                    text(
                        """
                        INSERT INTO core.job_descriptions (
                            job_id, posting_date, description_clean, description_en,
                            requirements, responsibilities, required_skills_text,
                            preferred_skills_text, word_count
                        ) VALUES (
                            :job_id, :posting_date, :description_clean, :description_en,
                            :requirements, :responsibilities, :required_skills_text,
                            :preferred_skills_text, :word_count
                        )
                        ON CONFLICT (job_id) DO NOTHING
                        """
                    ),
                    {"job_id": job_id, "posting_date": posting_date, **desc},
                )

            # A salary row is written whenever the shard says ANYTHING about
            # pay -- not only when it carries a figure.
            _insert_salary(conn, job_id, posting_date, row, maps)

            conn.execute(
                text(
                    """
                    INSERT INTO public.ci_merged_shards
                        (shard_path, source_code, rows_in_shard, rows_inserted, rows_conflict)
                    VALUES (:p, :s, 0, 0, 0)
                    ON CONFLICT (shard_path) DO NOTHING
                    """
                ),
                {"p": shard_path, "s": source_code},
            )

    return inserted, conflicted


def _insert_salary(
    conn: Connection,
    job_id: int,
    posting_date: str,
    row: dict,
    maps: dict,
) -> None:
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
    """
    if not (
        row.get("salary_disclosed") is not None
        or row.get("salary_currency")
        or row.get("pay_period")
        or row.get("salary_min") is not None
        or row.get("salary_max") is not None
    ):
        return
    conn.execute(
        text(
            """
            INSERT INTO salary.job_salaries (
                job_id, posting_date, salary_min, salary_max, currency_id,
                pay_period, salary_disclosed, is_negotiable,
                normalized_annual_min_usd, normalized_annual_max_usd
            ) VALUES (
                :job_id, :posting_date, :salary_min, :salary_max, :currency_id,
                :pay_period, :salary_disclosed, :is_negotiable,
                :normalized_annual_min_usd, :normalized_annual_max_usd
            )
            ON CONFLICT (job_id) DO NOTHING
            """
        ),
        {
            "job_id": job_id,
            "posting_date": posting_date,
            "salary_min": row.get("salary_min"),
            "salary_max": row.get("salary_max"),
            "currency_id": maps["salary_currency"].get(str(row.get("salary_currency")))
            if row.get("salary_currency")
            else None,
            "pay_period": _text(row.get("pay_period")),
            "salary_disclosed": bool(row.get("salary_disclosed")),
            "is_negotiable": row.get("is_negotiable"),
            "normalized_annual_min_usd": row.get("salary_annual_min_usd"),
            "normalized_annual_max_usd": row.get("salary_annual_max_usd"),
        },
    )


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


def plan(
    ledger: dict,
    already: set[str],
    only: str | None,
    repo_files: set[str] | None = None,
) -> list[tuple[str, str, int]]:
    """Ledger entries whose shard has not been folded into local yet."""
    repo_files = repo_files if repo_files is not None else set()
    out: list[tuple[str, str, int]] = []
    for code, entry in sorted(ledger.items()):
        if only and code != only:
            continue
        for path in resolve_shard_paths(code, entry, repo_files):
            if path in already:
                continue
            out.append((code, path, entry.get("last_rows") or 0))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--dsn", default=LOCAL_DSN)
    ap.add_argument(
        "--remerge",
        action="store_true",
        help=(
            "re-fold shards already recorded in public.ci_merged_shards (ON CONFLICT keeps it safe)"
        ),
    )
    ap.add_argument("--source", help="merge one source_code only")
    args = ap.parse_args(argv)

    import pyarrow.parquet as pq
    from huggingface_hub import HfApi, hf_hub_download

    api = HfApi(token=_token())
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

    candidates = plan(
        ledger,
        already,
        args.source,
        repo_files=set(api.list_repo_files(args.repo, repo_type="dataset")),
    )

    logger.info(
        "ledger has {} sources; {} not yet merged ({} already recorded)",
        len(ledger),
        len(candidates),
        len(already),
    )
    if not candidates:
        logger.info("nothing to merge")
        return 0

    maps = label_maps(engine)
    company_cache: dict[str, int] = {}
    fallback_company_id = unknown_company_id(engine)

    total_in = total_new = total_conflict = 0
    for code, path, expected_rows in candidates:
        try:
            local = hf_hub_download(
                repo_id=args.repo, filename=path, repo_type="dataset", token=api.token
            )
        except Exception as exc:  # noqa: BLE001
            # A ledger path that is not in the repo means a snapshot export
            # already replaced that shard. Report it; do not fail the merge.
            logger.warning("{}: shard not downloadable ({}); skipping", code, str(exc)[:100])
            continue

        table = pq.read_table(local)
        rows = table.to_pylist()
        missing = [c for c in ("source_job_id", "posting_date") if c not in table.column_names]
        if missing:
            logger.error("{}: shard lacks required column(s) {}; skipping", code, missing)
            continue

        # The ledger records how many rows the export wrote. A shard holding
        # fewer is truncated or was replaced, and merging it silently would
        # under-count. Warn rather than abort: one bad shard must not stop the
        # other sixteen sources from folding back.
        if expected_rows and len(rows) != expected_rows:
            logger.warning(
                "{:<14} shard holds {} rows but the ledger recorded {}",
                code,
                f"{len(rows):,}",
                f"{expected_rows:,}",
            )

        logger.info("{:<14} {} rows in {}", code, f"{len(rows):,}", path)
        if args.dry_run:
            total_in += len(rows)
            continue

        company_by_name = resolve_shard_companies(engine, rows, company_cache)
        inserted, conflicted = insert_shard(
            engine, rows, code, maps, company_by_name, fallback_company_id, path
        )
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE public.ci_merged_shards
                    SET rows_in_shard = :n, rows_inserted = :i, rows_conflict = :c,
                        merged_at = now()
                    WHERE shard_path = :p
                    """
                ),
                {"n": len(rows), "i": inserted, "c": conflicted, "p": path},
            )
        logger.info(
            "{:<14} {:>7,} inserted, {:>7,} already in local (conflict)",
            code,
            inserted,
            conflicted,
        )
        total_in += len(rows)
        total_new += inserted
        total_conflict += conflicted

    if args.dry_run:
        logger.info("--dry-run: would have processed {} rows; nothing written", f"{total_in:,}")
        return 0

    logger.info(
        "merge complete: {} rows read, {} new, {} already present locally",
        f"{total_in:,}",
        f"{total_new:,}",
        f"{total_conflict:,}",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
