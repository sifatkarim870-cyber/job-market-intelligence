"""db.job_repository
=================

Repository implementation for storing, updating, and deduplicating job records
and managing scraping sessions in PostgreSQL.

Supports Step 9 (PostgreSQL Persistence), Step 10 (Same-Source Duplicate &
Update Detection via SHA-256 content hashing), and Step 27 (Salary
Standardization).

Step 27 note: unlike company resolution (Step 25) and skill extraction
(Step 26), salary normalization runs inline here rather than as a
separate batch job in ``normalization/`` -- see
``normalization/salary_standardization.py``'s module docstring for why
(every input it needs is already available at ingestion time, and the dated
FX rate is resolved inline from ``salary.currency_exchange_rates``). This
module calls ``resolve_rate_to_usd`` and ``normalize_annual_salary`` the same
way it already calls ``get_or_create_company``.

Step 28 note: geographic resolution ALSO runs inline here, for a
stronger reason than salary's -- it's not optional convenience, it's the
only place it CAN run. ``job.location_cleaned`` is never persisted
anywhere in the schema (it feeds ``compute_job_content_hash`` below and
nothing else), so a deferred batch job would have no raw text left to
resolve once a job is already in ``core.jobs``. See
``normalization/geographic_resolution.py``'s module docstring for the
full rationale. This module calls ``resolve_and_cache_location`` the
same way it already calls ``get_or_create_company`` and
``normalize_annual_salary``.

Reed scraper note (currency/pay-period/employment-type de-hardcoding)
----------------------------------------------------------------------
Until the Reed source was added, this module hardcoded ``"USD"`` and
``"yearly"`` for every job of every source via two module constants
(``_ASSUMED_CURRENCY_ISO_CODE`` / ``_ASSUMED_PAY_PERIOD``, now removed)
and never wrote ``core.jobs.employment_type_id`` at all -- reasonable
when RemoteOK/Remotive/WWR were the only sources (all USD, all
effectively annual, none reporting an employment type), but it's exactly
the ambiguous-pay-period bug pattern documented in Step 27's history:
an assumption baked into the repository layer instead of stated on the
record. Reed's API reports real per-record currency, pay period, and
contract/hours type, so this module now reads those off ``CleanedJob``
(``job.currency_iso_code``, ``job.pay_period``, ``job.employment_type_code``
-- all added to ``CleanedJob`` at the same time, see ``cleaning/common.py``)
instead of assuming them. RemoteOK's, Remotive's, and We Work Remotely's
cleaners were each given one mechanical line setting
``currency_iso_code="USD"``, ``pay_period="yearly"`` to preserve their
exact previous behavior -- nothing about their stored data changes.

This is a general extension, not a Reed-specific one -- ``cleaning/indeed_cleaner.py``'s
own module docstring already flagged needing this same change (see its
"promoting them into the schema later is a matter of extending
CleanedJob and job_repository.py" note) for the paused Indeed effort.
Whoever resumes that work should rebase onto this rather than
reintroducing parallel, narrower fields -- ``indeed_cleaner.py`` itself
was not touched here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from loguru import logger
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from job_market_intel.cleaning.pii_redaction import scrub_pii
from job_market_intel.cleaning.qualification_mappers import benefit_names_for_tags
from job_market_intel.db.exceptions import RepositoryError
from job_market_intel.db.repository import AbstractRepository
from job_market_intel.db.transaction import transaction
from job_market_intel.normalization.geographic_resolution import resolve_and_cache_location
from job_market_intel.normalization.salary_standardization import (
    classify_salary_outlier,
    normalize_annual_salary,
    resolve_rate_to_usd,
    salary_is_valid,
)
from job_market_intel.normalization.translation import detect_language

if TYPE_CHECKING:
    from job_market_intel.cleaning.common import CleanedJob


def compute_job_content_hash(
    job_title: str,
    company_name: str,
    description_clean: str | None,
    location_cleaned: str | None,
    salary_min: int | float | None,
    salary_max: int | float | None,
) -> str:
    """Computes a deterministic SHA-256 hash of immutable/substantive job fields.

    Used for change detection on re-scrape: if content_hash is identical to an
    existing record, the job is marked UNCHANGED. If it differs, the record is
    marked UPDATED and field updates are applied.
    """
    payload = (
        f"{job_title.strip()}|"
        f"{company_name.strip().lower()}|"
        f"{(description_clean or '').strip()}|"
        f"{(location_cleaned or '').strip().lower()}|"
        f"{salary_min or ''}|"
        f"{salary_max or ''}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sync_job_bridges(
    connection: Session | Connection,
    *,
    job_id: int,
    posting_date: date,
    benefits_normalized: str | None,
    job_category_id: int | None,
) -> None:
    """Keep the P1.11 bridge rows in step with ``core.jobs`` for one job.

    P1.11: ``bridge.job_benefits`` is Derived from ``core.jobs.benefits_normalized``
    through the deterministic ``BENEFIT_TAG_TO_NAMES`` map (the Wellness Perks
    row is added by ``migrations/p1_11_bridge_tables.sql``), and
    ``bridge.job_categories_map`` is the primary-category projection of
    ``core.jobs.job_category_id`` (``is_primary = true``).

    Only a *provided* (non-None) value is synchronised: the core UPDATEs use
    ``COALESCE(:value, existing)``, so ``None`` means "keep what is stored"
    and the existing bridge rows stay valid. When a value is provided the
    job's bridge rows are reconciled in place (existing matching rows are
    left untouched, stale rows are deleted, missing rows inserted), so a
    changed category or tag set cannot leave stale links behind and a repeat
    save of an unchanged job writes nothing. ``connection`` is either the
    repository's ``Session`` or the CI fold-back path's bare ``Connection``.
    """
    key: dict[str, object] = {"job_id": job_id, "posting_date": posting_date}
    if job_category_id is not None:
        connection.execute(
            text(
                "INSERT INTO bridge.job_categories_map AS m "
                "(job_id, posting_date, job_category_id, is_primary) "
                "VALUES (:job_id, :posting_date, :job_category_id, true) "
                "ON CONFLICT (job_id, job_category_id) DO UPDATE SET is_primary = true "
                "WHERE m.is_primary IS NOT TRUE"
            ),
            {**key, "job_category_id": job_category_id},
        )
        connection.execute(
            text(
                "DELETE FROM bridge.job_categories_map WHERE job_id = :job_id AND job_category_id <> :job_category_id"
            ),
            {**key, "job_category_id": job_category_id},
        )
    if benefits_normalized is not None:
        names = list(benefit_names_for_tags(benefits_normalized))
        connection.execute(
            text(
                "DELETE FROM bridge.job_benefits "
                "WHERE job_id = :job_id AND benefit_id NOT IN ("
                "  SELECT benefit_id FROM ref.benefits WHERE benefit_name = ANY(CAST(:names AS text[]))"
                ")"
            ),
            {**key, "names": names},
        )
        if names:
            connection.execute(
                text(
                    "INSERT INTO bridge.job_benefits (job_id, posting_date, benefit_id) "
                    "SELECT :job_id, :posting_date, b.benefit_id FROM ref.benefits b "
                    "WHERE b.benefit_name = ANY(CAST(:names AS text[])) "
                    "ON CONFLICT (job_id, benefit_id) DO NOTHING"
                ),
                {**key, "names": names},
            )


class JobRepository(AbstractRepository[Any]):
    """Repository for managing core.jobs, core.companies, core.job_descriptions,
    salary.job_salaries, and ops.scraping_sessions.
    """

    # This repository issues raw SQL against several tables (core.jobs,
    # core.companies, core.job_descriptions, salary.job_salaries,
    # ops.scraping_sessions) rather than mapping to a single ORM model, so it
    # has no meaningful value for AbstractRepository's `model: type[T]`
    # contract. `__init__` below overrides the base class's `hasattr(model)`
    # check accordingly. The assignment below is a deliberate, understood
    # deviation from that contract, not an oversight.
    model = None  # type: ignore[assignment]

    def __init__(self) -> None:
        # Override parent check requiring self.model
        pass

    def get_by_id(self, session: Session, entity_id: Any) -> Any | None:
        row = session.execute(
            text(
                "SELECT job_id, source_id, source_job_id, job_title, posting_date, content_hash "
                "FROM core.jobs WHERE job_id = :job_id"
            ),
            {"job_id": entity_id},
        ).first()
        return dict(row._mapping) if row else None

    def get_all(self, session: Session, *, limit: int = 100, offset: int = 0) -> list[Any]:
        rows = session.execute(
            text(
                "SELECT job_id, source_id, source_job_id, job_title, posting_date, content_hash "
                "FROM core.jobs ORDER BY job_id DESC LIMIT :limit OFFSET :offset"
            ),
            {"limit": limit, "offset": offset},
        ).all()
        return [dict(r._mapping) for r in rows]

    def add(self, session: Session, entity: Any) -> Any:
        raise NotImplementedError("Use save_cleaned_job or save_cleaned_jobs instead.")

    def update(self, session: Session, entity: Any) -> Any:
        raise NotImplementedError("Use save_cleaned_job or save_cleaned_jobs instead.")

    def delete(self, session: Session, entity: Any) -> None:
        if isinstance(entity, (int, str)):
            session.execute(
                text("UPDATE core.jobs SET job_status = 'removed' WHERE job_id = :job_id"),
                {"job_id": entity},
            )

    def count(self, session: Session) -> int:
        return session.execute(text("SELECT count(*) FROM core.jobs")).scalar() or 0

    # --- Scraping Session Helpers ---

    def create_scraping_session(
        self,
        session: Session,
        source_id: int,
        scraper_version: str = "0.1.0",
        trigger_type: str = "manual",
    ) -> int:
        """Create a new ops.scraping_sessions entry and return its session_id."""
        result = session.execute(
            text(
                "INSERT INTO ops.scraping_sessions "
                "(source_id, started_at, status, scraper_version, trigger_type) "
                "VALUES (:source_id, now(), 'running', :scraper_version, :trigger_type) "
                "RETURNING session_id"
            ),
            {
                "source_id": source_id,
                "scraper_version": scraper_version,
                "trigger_type": trigger_type,
            },
        ).scalar()
        if result is None:
            raise RepositoryError("Failed to create ops.scraping_sessions record.")
        return int(result)

    def finish_scraping_session(
        self,
        session: Session,
        session_id: int,
        status: str = "completed",
        jobs_found: int = 0,
        jobs_new: int = 0,
        jobs_updated: int = 0,
        jobs_failed: int = 0,
        pages_scraped: int = 1,
    ) -> None:
        """Update an ops.scraping_sessions entry upon pipeline completion."""
        session.execute(
            text(
                "UPDATE ops.scraping_sessions SET "
                "finished_at = now(), "
                "status = :status, "
                "jobs_found = :jobs_found, "
                "jobs_new = :jobs_new, "
                "jobs_updated = :jobs_updated, "
                "jobs_failed = :jobs_failed, "
                "pages_scraped = :pages_scraped "
                "WHERE session_id = :session_id"
            ),
            {
                "session_id": session_id,
                "status": status,
                "jobs_found": jobs_found,
                "jobs_new": jobs_new,
                "jobs_updated": jobs_updated,
                "jobs_failed": jobs_failed,
                "pages_scraped": pages_scraped,
            },
        )

    # --- Reference Lookup Helpers ---

    def get_source_id_by_code(self, session: Session, source_code: str = "remoteok") -> int:
        """Look up source_id for a source code (e.g. 'remoteok')."""
        result = session.execute(
            text("SELECT source_id FROM ref.sources WHERE source_code = :source_code"),
            {"source_code": source_code},
        ).scalar()
        if result is None:
            raise RepositoryError(f"Source code '{source_code}' not found in ref.sources. Ensure database is seeded.")
        return int(result)

    def get_existing_source_job_ids(
        self, session: Session, source_id: int, candidate_source_job_ids: Sequence[str]
    ) -> set[str]:
        """Return the subset of ``candidate_source_job_ids`` already present for this source.

        Added for the Reed scraper (``scrapers/reed/pipeline.py``), which
        needs to know this BEFORE cleaning/storing a batch, not just at
        persist time like every other source: Reed's Details endpoint
        (the only place per-record ``salaryType``/``contractType``/
        ``currency`` are available -- see ``scrapers/reed/client.py``'s
        module docstring) costs one API call per job, against an
        undocumented daily ceiling, and one pipeline run's Search results
        can exceed ``ReedSettings.max_jobs_processed_per_run``. This is
        used to PRIORITIZE which jobs get processed within that cap --
        genuinely new jobs (not in the returned set) first, so a capped
        run still makes progress discovering new postings rather than
        only ever re-confirming jobs already captured -- not to skip
        Details for an already-known job that IS selected for processing.
        Every job Reed's pipeline actually processes still gets a real
        Details call; see that module's docstring for why a partial
        (Details-skipped) record is deliberately avoided rather than
        built.

        An empty ``candidate_source_job_ids`` returns an empty set without
        issuing a query.
        """
        if not candidate_source_job_ids:
            return set()
        result = session.execute(
            text(
                "SELECT source_job_id FROM core.jobs "
                "WHERE source_id = :source_id AND source_job_id = ANY(:candidate_ids)"
            ),
            {"source_id": source_id, "candidate_ids": list(candidate_source_job_ids)},
        )
        return {row[0] for row in result}

    def get_all_source_job_ids(self, session: Session, source_id: int) -> set[str]:
        """Every ``source_job_id`` already stored for this source.

        Added for the Glints scraper (``scrapers/glints/pipeline.py``),
        which has the same "a capped run must still make progress"
        problem Reed solves in ``get_existing_source_job_ids`` — but
        from the other side. Reed's scarcity is per-record Details API
        calls against a daily ceiling, so it must ask *after* choosing
        a window: "of these candidates, which exist?". Glints'
        discovery is a handful of cheap sitemap XML GETs
        (``scrapers/glints/client.py``), so the pipeline loads the
        whole known set up front and passes it into URL selection as an
        exclusion: the capped run then fetches only jobs the database
        has not seen — newest arrivals first, then deeper into the
        corpus — instead of re-downloading the same newest window every
        run (which content-hash dedup would then silently skip).

        Returns an empty set (never ``None``) when the source has no
        rows yet; a lookup failure is the pipeline's concern, not
        this method's.
        """
        result = session.execute(
            text("SELECT source_job_id FROM core.jobs WHERE source_id = :source_id"),
            {"source_id": source_id},
        )
        return {row[0] for row in result}

    def get_currency_id_by_code(self, session: Session, iso_code: str) -> int | None:
        """Look up currency_id for an ISO 4217 code (e.g. 'USD', 'GBP') in ref.currencies.

        Replaces the old ``get_usd_currency_id`` (USD-only) now that a
        source (Reed) reports its own currency per record instead of
        this repository assuming one -- see the module docstring's "Reed
        scraper note". Returns ``None``, rather than raising, for a code
        with no matching row: an unseeded currency is a seed-data gap to
        fix, not a reason to fail an otherwise-good job record.
        """
        result = session.execute(
            text("SELECT currency_id FROM ref.currencies WHERE iso_code = :iso_code"),
            {"iso_code": iso_code},
        ).scalar()
        if result is None:
            logger.warning("No ref.currencies row for iso_code={!r}; currency_id will be NULL.", iso_code)
            return None
        return int(result)

    def get_employment_type_id_by_code(self, session: Session, code: str | None) -> int | None:
        """Look up employment_type_id for a ref.employment_types.code value.

        ``code=None`` means the source genuinely doesn't report an
        employment type (RemoteOK, Remotive, We Work Remotely today) --
        an honest absence, not an error, so it's returned as ``None``
        without a query or a warning. A non-``None`` code that doesn't
        match any row IS a real data problem (a source-side mapping bug,
        or a code this repository doesn't know about yet) and is
        logged accordingly.
        """
        if code is None:
            return None
        result = session.execute(
            text("SELECT employment_type_id FROM ref.employment_types WHERE code = :code"),
            {"code": code},
        ).scalar()
        if result is None:
            logger.warning(
                "No ref.employment_types row for code={!r}; employment_type_id will be NULL.",
                code,
            )
            return None
        return int(result)

    def get_education_level_id_by_code(self, session: Session, code: str | None) -> int | None:
        """Look up education_level_id for a ref.education_levels.code value."""
        if code is None:
            return None
        result = session.execute(
            text("SELECT education_level_id FROM ref.education_levels WHERE code = :code"),
            {"code": code},
        ).scalar()
        if result is None:
            logger.warning(
                "No ref.education_levels row for code={!r}; education_level_id will be NULL.",
                code,
            )
            return None
        return int(result)

    def get_experience_level_id_by_code(self, session: Session, code: str | None) -> int | None:
        """Look up experience_level_id for a ref.experience_levels.code value."""
        if code is None:
            return None
        result = session.execute(
            text("SELECT experience_level_id FROM ref.experience_levels WHERE code = :code"),
            {"code": code},
        ).scalar()
        if result is None:
            logger.warning(
                "No ref.experience_levels row for code={!r}; experience_level_id will be NULL.",
                code,
            )
            return None
        return int(result)

    def get_remote_work_type_id_by_code(self, session: Session, code: str | None) -> int | None:
        """Look up remote_work_type_id for a ref.remote_work_types.code value."""
        if code is None:
            return None
        result = session.execute(
            text("SELECT remote_work_type_id FROM ref.remote_work_types WHERE code = :code"),
            {"code": code},
        ).scalar()
        if result is None:
            logger.warning(
                "No ref.remote_work_types row for code={!r}; remote_work_type_id will be NULL.",
                code,
            )
            return None
        return int(result)

    def get_job_category_id_by_code(self, session: Session, code: str | None) -> int | None:
        """Look up job_category_id for a ref.job_categories.code value."""
        if code is None:
            return None
        result = session.execute(
            text("SELECT job_category_id FROM ref.job_categories WHERE code = :code"),
            {"code": code},
        ).scalar()
        if result is None:
            logger.warning(
                "No ref.job_categories row for code={!r}; job_category_id will be NULL.",
                code,
            )
            return None
        return int(result)

    def get_or_create_company(self, session: Session, company_name: str, logo_url: str | None = None) -> int:
        """Resolve company_name to core.companies, creating a record if missing."""
        clean_name = company_name.strip()
        norm_name = clean_name.lower()

        row = session.execute(
            text("SELECT company_id FROM core.companies WHERE normalized_name = :norm_name"),
            {"norm_name": norm_name},
        ).scalar()

        if row is not None:
            return int(row)

        res = session.execute(
            text(
                "INSERT INTO core.companies (company_name, normalized_name, logo_url) "
                "VALUES (:company_name, :norm_name, :logo_url) "
                "RETURNING company_id"
            ),
            {"company_name": clean_name, "norm_name": norm_name, "logo_url": logo_url},
        ).scalar()

        if res is None:
            raise RepositoryError(f"Failed to insert company '{clean_name}'.")
        return int(res)

    # --- Job Ingestion & Upsert ---

    def save_cleaned_job(
        self,
        session: Session,
        job: CleanedJob,
        source_id: int,
        session_id: int | None = None,
    ) -> str:
        """Persist or update a single CleanedJob.

        Returns:
            'inserted' if new record added,
            'updated' if existing record modified,
            'unchanged' if content hash matched existing record.
        """
        company_id = self.get_or_create_company(session, job.company_name, job.company_logo_url)
        # P1.10: the stored description text is PII-scrubbed (email/phone/
        # mailto -> [REDACTED]) before it is hashed or persisted, so the scraped
        # analytical text never carries contact details, and the content hash
        # (computed on the scrubbed text) stays stable across re-scrapes.
        scrubbed_description = scrub_pii(job.description_clean)
        # Keep the cleaner's word_count unless redaction actually changed the
        # text (the cleaner counts the stripped body, which can differ from a
        # naive len(description.split()) by a token when the ad carries
        # trailing/leading whitespace).
        stored_word_count = (
            len(scrubbed_description.split())
            if scrubbed_description and scrubbed_description != job.description_clean
            else job.word_count
        )
        # Step 28: resolved inline, not as a deferred batch job -- see
        # this module's docstring and geographic_resolution.py's for why.
        # None if job.location_cleaned is None/blank (no signal to
        # resolve); never fabricated.
        location_id = resolve_and_cache_location(session, job.location_cleaned, source_id)
        content_hash = compute_job_content_hash(
            job_title=job.job_title,
            company_name=job.company_name,
            description_clean=scrubbed_description,
            location_cleaned=job.location_cleaned,
            salary_min=job.salary_min,
            salary_max=job.salary_max,
        )

        p_date: date = (
            job.posting_date.date() if isinstance(job.posting_date, datetime) else (job.posting_date or date.today())
        )
        # The publisher's date and the scrape-date substitute are different
        # facts. Record which one this is at insert; never rewrite it later.
        p_source = "source" if job.posting_date else "scrape_fallback"
        # closing_date is optional metadata (not every source provides an
        # expiration date -- see CleanedJob.closing_date's docstring), so
        # unlike p_date above it has no "today" fallback: None stays None.
        # It's also deliberately excluded from compute_job_content_hash --
        # a closing-date-only change (e.g. a source extending a posting's
        # expiration) isn't a substantive content change, so it's written
        # on every re-scrape unconditionally below, the same way
        # last_scraped_at always refreshes regardless of whether the hash
        # matched.
        c_date: date | None = job.closing_date.date() if isinstance(job.closing_date, datetime) else job.closing_date

        # Canonical identity (P1.2): a posting is identified by
        # (source_id, source_job_id) for every row, regardless of
        # posting_date or posting_date_source. posting_date is the partition
        # key / publisher metadata, not identity: core.jobs is range-partitioned
        # by posting_date, so a board refreshing a posting's date would miss a
        # date-filtered lookup and insert a duplicate row into another monthly
        # partition. The existing row is updated and keeps its original
        # posting_date; the same rule is enforced by merge_incoming_shards.py.
        existing = session.execute(
            text(
                "SELECT job_id, posting_date, content_hash FROM core.jobs "
                "WHERE source_id = :source_id AND source_job_id = :source_job_id "
                "ORDER BY last_scraped_at DESC NULLS LAST, posting_date DESC NULLS LAST, job_id DESC LIMIT 1"
            ),
            {"source_id": source_id, "source_job_id": job.source_job_id},
        ).first()
        if existing is not None:
            job_id, existing_posting_date, existing_hash = existing

        currency_id = self.get_currency_id_by_code(session, job.currency_iso_code)
        # None for sources that don't report an employment type (RemoteOK,
        # Remotive, WWR) -- see get_employment_type_id_by_code's docstring.
        employment_type_id = self.get_employment_type_id_by_code(session, job.employment_type_code)
        education_level_id = self.get_education_level_id_by_code(session, job.education_level_code)
        experience_level_id = self.get_experience_level_id_by_code(session, job.experience_level_code)
        remote_work_type_id = self.get_remote_work_type_id_by_code(session, job.remote_work_type_code)
        job_category_id = self.get_job_category_id_by_code(session, job.job_category_code)
        # P1.6: conversion rates are dated rows in salary.currency_exchange_rates.
        # Resolve the newest rate_date on or before the salary row's posting_date:
        # p_date for a new row, or the stored posting_date for an existing row
        # (canonical identity keeps the original date when a publisher shifts it).
        salary_posting_date = existing_posting_date if existing is not None else p_date
        rate_to_usd = resolve_rate_to_usd(session, currency_id, salary_posting_date)
        normalized_annual_min_usd, normalized_annual_max_usd = normalize_annual_salary(
            job.salary_min,
            job.salary_max,
            rate_to_usd=rate_to_usd,
            pay_period=job.pay_period,
        )
        # P1.7: every normalized bound above $1M is flagged with a documented
        # reason (see migrations/add_salary_outlier_flags.sql and
        # classify_salary_outlier). The schema's CHECK constraints enforce the
        # same rule, so the flag and reason must be written together with the
        # normalized values -- never silently capped.
        is_salary_outlier, salary_outlier_reason = classify_salary_outlier(
            normalized_annual_min_usd,
            normalized_annual_max_usd,
        )
        # P1.1 (2027-01-01): quarantine flag -- part of the "usable salary
        # kernel" only when disclosed, both normalized bounds strictly
        # positive, and not outlier-flagged. Mirrors
        # migrations/add_salary_validity_flag.sql and salary_is_valid().
        is_salary_valid = salary_is_valid(
            salary_disclosed=bool(job.salary_disclosed),
            normalized_min_usd=normalized_annual_min_usd,
            normalized_max_usd=normalized_annual_max_usd,
            is_salary_outlier=is_salary_outlier,
        )

        if existing:
            if existing_hash == content_hash:
                # Mark scraped, no content change
                session.execute(
                    text(
                        "UPDATE core.jobs SET "
                        "last_scraped_at = now(), "
                        "last_scraping_session_id = "
                        "COALESCE(:session_id, last_scraping_session_id), "
                        "closing_date = :closing_date, "
                        # Refreshed on every re-scrape for the same reason
                        # closing_date above is: an English title that first
                        # appears on a later scrape is not a substantive
                        # content change, so it must not be left stale. The
                        # COALESCE keeps a value the translation kernel wrote
                        # from being blanked by a source that has none.
                        "job_title_en = COALESCE(:job_title_en, job_title_en), "
                        "education_level_id = COALESCE(:education_level_id, education_level_id), "
                        "experience_level_id = COALESCE(:experience_level_id, experience_level_id), "
                        "remote_work_type_id = COALESCE(:remote_work_type_id, remote_work_type_id), "
                        "job_category_id = COALESCE(:job_category_id, job_category_id), "
                        "application_url = COALESCE(:application_url, application_url), "
                        "application_method = COALESCE(:application_method, application_method), "
                        "visa_sponsorship = COALESCE(:visa_sponsorship, visa_sponsorship), "
                        "relocation_support = COALESCE(:relocation_support, relocation_support), "
                        "education_field_raw = COALESCE(:education_field_raw, education_field_raw), "
                        "education_field_normalized = COALESCE(:education_field_normalized, education_field_normalized), "  # noqa: E501
                        "experience_years_min = COALESCE(:experience_years_min, experience_years_min), "
                        "experience_years_max = COALESCE(:experience_years_max, experience_years_max), "
                        "seniority_role_type = COALESCE(:seniority_role_type, seniority_role_type), "
                        "is_managerial = COALESCE(:is_managerial, is_managerial), "
                        "work_schedule = COALESCE(:work_schedule, work_schedule), "
                        "skills_normalized = COALESCE(:skills_normalized, skills_normalized), "
                        "benefits_normalized = COALESCE(:benefits_normalized, benefits_normalized), "
                        "raw_posting_date_text = COALESCE(:raw_posting_date_text, raw_posting_date_text), "
                        "raw_html_ref = COALESCE(:raw_html_ref, raw_html_ref) "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    {
                        "job_id": job_id,
                        "posting_date": existing_posting_date,
                        "session_id": session_id,
                        "closing_date": c_date,
                        "job_title_en": job.job_title_en,
                        "education_level_id": education_level_id,
                        "experience_level_id": experience_level_id,
                        "remote_work_type_id": remote_work_type_id,
                        "job_category_id": job_category_id,
                        "application_url": job.apply_url or job.original_url,
                        "application_method": (
                            "email" if str(job.apply_url or job.original_url).startswith("mailto:") else "external_url"
                        )
                        if (job.apply_url or job.original_url)
                        else None,
                        "visa_sponsorship": job.visa_sponsorship,
                        "relocation_support": job.relocation_support,
                        "education_field_raw": job.education_field_raw,
                        "education_field_normalized": job.education_field_normalized,
                        "experience_years_min": job.experience_years_min,
                        "experience_years_max": job.experience_years_max,
                        "seniority_role_type": job.seniority_role_type,
                        "is_managerial": job.is_managerial,
                        "work_schedule": job.work_schedule,
                        "skills_normalized": job.skills_normalized,
                        "benefits_normalized": job.benefits_normalized,
                        "raw_posting_date_text": job.raw_posting_date_text,
                        "raw_html_ref": job.raw_html_ref,
                    },
                )
                # The salary row is refreshed here too. The content hash
                # covers the title, company, description, location and the
                # salary BOUNDS -- but not the currency, the pay period, or
                # the normalised USD figures derived from them. So a job whose
                # currency changed, or for which salary.currency_exchange_rates
                # gained a rate (P1.6 replaced the static table with dated rows
                # synced by scripts/sync_fx_rates.py), kept a stale salary row
                # for ever: the hash matched, so the salary was never
                # rewritten. Measured 2026-10-20: adding an EGP rate left
                # every already-persisted forasna row with NULL normalised
                # columns, and a re-scrape reported "unchanged" for all 20.
                #
                # Only the derived columns are rewritten. salary_min and
                # salary_max are part of the content hash, so by definition
                # they are unchanged on this path.
                session.execute(
                    text(
                        "UPDATE salary.job_salaries SET "
                        "currency_id = :currency_id, "
                        "pay_period = :pay_period, "
                        "salary_disclosed = :salary_disclosed, "
                        "is_negotiable = :is_negotiable, "
                        "salary_raw_string = COALESCE(:salary_raw_string, salary_raw_string), "
                        "normalized_annual_min_usd = :normalized_annual_min_usd, "
                        "normalized_annual_max_usd = :normalized_annual_max_usd, "
                        "is_salary_outlier = :is_salary_outlier, "
                        "salary_outlier_reason = :salary_outlier_reason, "
                        "is_salary_valid = :is_salary_valid "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    {
                        "job_id": job_id,
                        "posting_date": existing_posting_date,
                        "currency_id": currency_id,
                        "pay_period": job.pay_period,
                        "salary_disclosed": bool(job.salary_min is not None or job.salary_max is not None),
                        "is_negotiable": None,
                        "salary_raw_string": job.salary_raw_string,
                        "normalized_annual_min_usd": normalized_annual_min_usd,
                        "normalized_annual_max_usd": normalized_annual_max_usd,
                        "is_salary_outlier": is_salary_outlier,
                        "salary_outlier_reason": salary_outlier_reason,
                        "is_salary_valid": is_salary_valid,
                    },
                )
                sync_job_bridges(
                    session,
                    job_id=job_id,
                    posting_date=existing_posting_date,
                    benefits_normalized=job.benefits_normalized,
                    job_category_id=job_category_id,
                )
                return "unchanged"
            else:
                # Content changed -> Update job, description, salary
                session.execute(
                    text(
                        "UPDATE core.jobs SET "
                        "job_title = :job_title, "
                        "company_id = :company_id, "
                        "original_url = :original_url, "
                        "content_hash = :content_hash, "
                        "data_quality_score = :data_quality_score, "
                        "closing_date = :closing_date, "
                        "location_id = :location_id, "
                        "employment_type_id = :employment_type_id, "
                        "education_level_id = COALESCE(:education_level_id, education_level_id), "
                        "experience_level_id = COALESCE(:experience_level_id, experience_level_id), "
                        "remote_work_type_id = COALESCE(:remote_work_type_id, remote_work_type_id), "
                        "job_category_id = COALESCE(:job_category_id, job_category_id), "
                        "application_url = COALESCE(:application_url, application_url), "
                        "application_method = COALESCE(:application_method, application_method), "
                        "visa_sponsorship = COALESCE(:visa_sponsorship, visa_sponsorship), "
                        "relocation_support = COALESCE(:relocation_support, relocation_support), "
                        "education_field_raw = COALESCE(:education_field_raw, education_field_raw), "
                        "education_field_normalized = COALESCE(:education_field_normalized, education_field_normalized), "  # noqa: E501
                        "experience_years_min = COALESCE(:experience_years_min, experience_years_min), "
                        "experience_years_max = COALESCE(:experience_years_max, experience_years_max), "
                        "seniority_role_type = COALESCE(:seniority_role_type, seniority_role_type), "
                        "is_managerial = COALESCE(:is_managerial, is_managerial), "
                        "work_schedule = COALESCE(:work_schedule, work_schedule), "
                        "skills_normalized = COALESCE(:skills_normalized, skills_normalized), "
                        "benefits_normalized = COALESCE(:benefits_normalized, benefits_normalized), "
                        "job_title_en = COALESCE(:job_title_en, job_title_en), "
                        "raw_posting_date_text = COALESCE(:raw_posting_date_text, raw_posting_date_text), "
                        "raw_html_ref = COALESCE(:raw_html_ref, raw_html_ref), "
                        "last_scraped_at = now(), "
                        "last_scraping_session_id = "
                        "COALESCE(:session_id, last_scraping_session_id), "
                        "updated_at = now() "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    {
                        "job_title": job.job_title,
                        "company_id": company_id,
                        "original_url": job.original_url,
                        "content_hash": content_hash,
                        "data_quality_score": job.data_quality_score,
                        "closing_date": c_date,
                        "location_id": location_id,
                        "employment_type_id": employment_type_id,
                        "education_level_id": education_level_id,
                        "experience_level_id": experience_level_id,
                        "remote_work_type_id": remote_work_type_id,
                        "job_category_id": job_category_id,
                        "application_url": job.apply_url or job.original_url,
                        "application_method": (
                            "email" if str(job.apply_url or job.original_url).startswith("mailto:") else "external_url"
                        )
                        if (job.apply_url or job.original_url)
                        else None,
                        "visa_sponsorship": job.visa_sponsorship,
                        "relocation_support": job.relocation_support,
                        "education_field_raw": job.education_field_raw,
                        "education_field_normalized": job.education_field_normalized,
                        "experience_years_min": job.experience_years_min,
                        "experience_years_max": job.experience_years_max,
                        "seniority_role_type": job.seniority_role_type,
                        "is_managerial": job.is_managerial,
                        "work_schedule": job.work_schedule,
                        "skills_normalized": job.skills_normalized,
                        "benefits_normalized": job.benefits_normalized,
                        "job_title_en": job.job_title_en,
                        "raw_posting_date_text": job.raw_posting_date_text,
                        "raw_html_ref": job.raw_html_ref,
                        "session_id": session_id,
                        "job_id": job_id,
                        "posting_date": existing_posting_date,
                    },
                )
                session.execute(
                    text(
                        "UPDATE core.job_descriptions SET "
                        "description_clean = :description_clean, "
                        "word_count = :word_count, "
                        "pii_scrubbed = true, pii_scrubbed_at = now(), "
                        "updated_at = now() "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    {
                        "description_clean": scrubbed_description,
                        "word_count": stored_word_count,
                        "job_id": job_id,
                        "posting_date": existing_posting_date,
                    },
                )
                # Fetch the current salary snapshot BEFORE overwriting it,
                # so we know whether this change is worth an append to
                # salary.salary_history (see the append condition below).
                existing_salary = session.execute(
                    text(
                        "SELECT salary_min, salary_max FROM salary.job_salaries "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    {"job_id": job_id, "posting_date": existing_posting_date},
                ).first()
                existing_salary_min = existing_salary[0] if existing_salary else None
                existing_salary_max = existing_salary[1] if existing_salary else None

                # Append a salary_history row only for a *substantive*
                # change: both the old and new values must be disclosed
                # (non-null) and actually differ. This deliberately skips
                # pure disclosure toggles (e.g. a re-scrape where the
                # salary field simply appeared or disappeared, with no
                # prior/new figure to compare) -- confirmed design
                # decision, not an oversight: a toggle isn't a "the salary
                # changed" event in the sense this table exists to
                # capture, and logging one would clutter the history with
                # noise that doesn't answer "what did the salary trend
                # look like."
                salary_changed = (
                    existing_salary_min is not None
                    and existing_salary_max is not None
                    and job.salary_min is not None
                    and job.salary_max is not None
                    and (existing_salary_min, existing_salary_max) != (job.salary_min, job.salary_max)
                )
                if salary_changed:
                    session.execute(
                        text(
                            "INSERT INTO salary.salary_history "
                            "(job_id, posting_date, observed_at, salary_min, salary_max, "
                            "currency_id, pay_period) "
                            "VALUES (:job_id, :posting_date, now(), :salary_min, :salary_max, "
                            ":currency_id, :pay_period)"
                        ),
                        {
                            "job_id": job_id,
                            "posting_date": existing_posting_date,
                            "salary_min": job.salary_min,
                            "salary_max": job.salary_max,
                            "currency_id": currency_id,
                            "pay_period": job.pay_period,
                        },
                    )

                session.execute(
                    text(
                        "UPDATE salary.job_salaries SET "
                        "salary_min = :salary_min, "
                        "salary_max = :salary_max, "
                        "salary_disclosed = :salary_disclosed, "
                        "normalized_annual_min_usd = :normalized_annual_min_usd, "
                        "normalized_annual_max_usd = :normalized_annual_max_usd, "
                        "is_salary_outlier = :is_salary_outlier, "
                        "salary_outlier_reason = :salary_outlier_reason, "
                        "is_salary_valid = :is_salary_valid, "
                        "salary_raw_string = COALESCE(:salary_raw_string, salary_raw_string), "
                        "updated_at = now() "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    {
                        "salary_min": job.salary_min,
                        "salary_max": job.salary_max,
                        "salary_disclosed": job.salary_disclosed,
                        "normalized_annual_min_usd": normalized_annual_min_usd,
                        "normalized_annual_max_usd": normalized_annual_max_usd,
                        "is_salary_outlier": is_salary_outlier,
                        "salary_outlier_reason": salary_outlier_reason,
                        "is_salary_valid": is_salary_valid,
                        "salary_raw_string": job.salary_raw_string,
                        "job_id": job_id,
                        "posting_date": existing_posting_date,
                    },
                )
                sync_job_bridges(
                    session,
                    job_id=job_id,
                    posting_date=existing_posting_date,
                    benefits_normalized=job.benefits_normalized,
                    job_category_id=job_category_id,
                )
                return "updated"
        else:
            # Insert NEW job
            detected_lang = detect_language((scrubbed_description or "")[:1000] or job.job_title)
            job_id = session.execute(
                text(
                    "INSERT INTO core.jobs "
                    "(source_id, source_job_id, original_url, company_id, job_title, "
                    "location_id, employment_type_id, education_level_id, experience_level_id, "
                    "remote_work_type_id, job_category_id, application_url, application_method, visa_sponsorship, relocation_support, education_field_raw, education_field_normalized, experience_years_min, experience_years_max, seniority_role_type, is_managerial, work_schedule, skills_normalized, benefits_normalized, posting_date, posting_date_source, closing_date, "  # noqa: E501
                    "first_scraped_at, last_scraped_at, "
                    "last_scraping_session_id, "
                    "job_status, content_hash, data_quality_score, language_code, job_title_en, raw_posting_date_text, raw_html_ref) "  # noqa: E501
                    "VALUES "
                    "(:source_id, :source_job_id, :original_url, :company_id, :job_title, "
                    ":location_id, :employment_type_id, :education_level_id, :experience_level_id, "
                    ":remote_work_type_id, :job_category_id, :application_url, :application_method, "
                    ":visa_sponsorship, :relocation_support, :education_field_raw, :education_field_normalized, :experience_years_min, :experience_years_max, :seniority_role_type, :is_managerial, :work_schedule, :skills_normalized, :benefits_normalized, :posting_date, :posting_date_source, :closing_date, "  # noqa: E501
                    "now(), now(), :session_id, "
                    "'active', :content_hash, :data_quality_score, :language_code, :job_title_en, "
                    ":raw_posting_date_text, :raw_html_ref) "
                    "RETURNING job_id"
                ),
                {
                    "source_id": source_id,
                    "source_job_id": job.source_job_id,
                    "original_url": job.original_url,
                    "company_id": company_id,
                    "job_title": job.job_title,
                    "language_code": detected_lang,
                    # The publisher's own English title, when the source
                    # publishes one. Setting it here makes translation.py's
                    # "job_title_en IS NULL" selection skip the row, so a
                    # bilingual board's own English is never replaced by a
                    # machine translation of its original. See
                    # CleanedJob.job_title_en's docstring.
                    "job_title_en": job.job_title_en,
                    "raw_posting_date_text": job.raw_posting_date_text,
                    "raw_html_ref": job.raw_html_ref,
                    "location_id": location_id,
                    "employment_type_id": employment_type_id,
                    "education_level_id": education_level_id,
                    "experience_level_id": experience_level_id,
                    "remote_work_type_id": remote_work_type_id,
                    "job_category_id": job_category_id,
                    "application_url": job.apply_url or job.original_url,
                    "application_method": (
                        "email" if str(job.apply_url or job.original_url).startswith("mailto:") else "external_url"
                    )
                    if (job.apply_url or job.original_url)
                    else None,
                    "visa_sponsorship": job.visa_sponsorship,
                    "relocation_support": job.relocation_support,
                    "education_field_raw": job.education_field_raw,
                    "education_field_normalized": job.education_field_normalized,
                    "experience_years_min": job.experience_years_min,
                    "experience_years_max": job.experience_years_max,
                    "seniority_role_type": job.seniority_role_type,
                    "is_managerial": job.is_managerial,
                    "work_schedule": job.work_schedule,
                    "skills_normalized": job.skills_normalized,
                    "benefits_normalized": job.benefits_normalized,
                    "posting_date": p_date,
                    "posting_date_source": p_source,
                    "closing_date": c_date,
                    "session_id": session_id,
                    "content_hash": content_hash,
                    "data_quality_score": job.data_quality_score,
                },
            ).scalar()

            if job_id is None:
                raise RepositoryError(f"Failed to insert job {job.source_job_id}")

            # Insert job_description (P1.10: scrubbed + flagged)
            session.execute(
                text(
                    "INSERT INTO core.job_descriptions "
                    "(job_id, posting_date, description_clean, word_count, pii_scrubbed, pii_scrubbed_at) "
                    "VALUES (:job_id, :posting_date, :description_clean, :word_count, true, now())"
                ),
                {
                    "job_id": job_id,
                    "posting_date": p_date,
                    "description_clean": scrubbed_description,
                    "word_count": stored_word_count,
                },
            )

            # Insert job_salary
            session.execute(
                text(
                    "INSERT INTO salary.job_salaries "
                    "(job_id, posting_date, salary_min, salary_max, currency_id, "
                    "pay_period, salary_disclosed, normalized_annual_min_usd, "
                    "normalized_annual_max_usd, salary_raw_string, is_salary_outlier, salary_outlier_reason, "
                    "is_salary_valid) "
                    "VALUES (:job_id, :posting_date, :salary_min, :salary_max, "
                    ":currency_id, :pay_period, :salary_disclosed, "
                    ":normalized_annual_min_usd, :normalized_annual_max_usd, :salary_raw_string, "
                    ":is_salary_outlier, :salary_outlier_reason, :is_salary_valid)"
                ),
                {
                    "job_id": job_id,
                    "posting_date": p_date,
                    "salary_min": job.salary_min,
                    "salary_max": job.salary_max,
                    "currency_id": currency_id,
                    "pay_period": job.pay_period,
                    "salary_disclosed": job.salary_disclosed,
                    "normalized_annual_min_usd": normalized_annual_min_usd,
                    "normalized_annual_max_usd": normalized_annual_max_usd,
                    "salary_raw_string": job.salary_raw_string,
                    "is_salary_outlier": is_salary_outlier,
                    "salary_outlier_reason": salary_outlier_reason,
                    "is_salary_valid": is_salary_valid,
                },
            )

            # Insert the Day 1 salary_history row -- every job gets one on
            # insert, not just later changes, so the history table's
            # first entry always reflects what the job actually shipped
            # with (see normalization/salary_standardization.py's module
            # docstring for why this table was previously never written).
            session.execute(
                text(
                    "INSERT INTO salary.salary_history "
                    "(job_id, posting_date, observed_at, salary_min, salary_max, "
                    "currency_id, pay_period) "
                    "VALUES (:job_id, :posting_date, now(), :salary_min, :salary_max, "
                    ":currency_id, :pay_period)"
                ),
                {
                    "job_id": job_id,
                    "posting_date": p_date,
                    "salary_min": job.salary_min,
                    "salary_max": job.salary_max,
                    "currency_id": currency_id,
                    "pay_period": job.pay_period,
                },
            )

            sync_job_bridges(
                session,
                job_id=job_id,
                posting_date=p_date,
                benefits_normalized=job.benefits_normalized,
                job_category_id=job_category_id,
            )

            return "inserted"

    def save_cleaned_jobs(
        self,
        session: Session,
        jobs: list[CleanedJob],
        source_id: int,
        session_id: int | None = None,
        commit_every: int = 0,
    ) -> dict[str, int]:
        """Batch save CleanedJob records.

        Each job's persistence runs inside its own ``SAVEPOINT`` (see
        ``db.transaction.transaction``), NOT directly on the shared
        session. This matters: without it, a single constraint violation
        (e.g. a bad salary range) leaves the underlying PostgreSQL
        transaction aborted, so every subsequent statement in the same
        batch -- other jobs' inserts, and the final
        ``finish_scraping_session`` bookkeeping update -- fails with
        ``InFailedSqlTransaction``, and the whole session then rolls back
        on exit, silently discarding every job in the batch, including
        ones that individually succeeded. This was a real, confirmed
        production incident (a single reversed Remotive salary range
        caused an entire 18-job run to persist zero rows). Wrapping each
        job in its own savepoint confines a failure to that one job:
        the rest of the batch, and the session-level bookkeeping, still
        commit normally.

        ``commit_every`` commits every N jobs, which bounds what a
        mid-batch timeout costs. A savepoint is a nested unit of work,
        not a durable one, so without commit points a single transaction
        holds for the whole batch and a CI step timeout discards all of
        it. Observed on HR.ge on 2026-10-10: the detail phase had been
        trimmed to fit, then persistence ran 12.5 minutes over ~3,560
        rows against a hosted database and the kill rolled back every row. Default 0
        keeps the caller's unit-of-work in charge and changes nothing for
        the existing callers.

        Returns:
            Dictionary with keys 'inserted', 'updated', 'unchanged', 'failed'.
        """
        counts = {"inserted": 0, "updated": 0, "unchanged": 0, "failed": 0}

        for index, job in enumerate(jobs, start=1):
            try:
                with transaction(session):
                    status = self.save_cleaned_job(session=session, job=job, source_id=source_id, session_id=session_id)
                counts[status] += 1
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to persist job {} (source_id={}): {}", job.source_job_id, source_id, exc)
                counts["failed"] += 1

            if commit_every and index % commit_every == 0 and index < len(jobs):
                session.commit()
                logger.info(
                    "persisted {}/{} jobs ({} inserted so far).",
                    index,
                    len(jobs),
                    counts["inserted"],
                )

        logger.info(
            "Batch persistence complete: {} inserted, {} updated, {} unchanged, {} failed.",
            counts["inserted"],
            counts["updated"],
            counts["unchanged"],
            counts["failed"],
        )
        return counts
