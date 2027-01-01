"""Automated ETL pipeline for the generic HTML scraper framework."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import text

from job_market_intel.db.session import get_session
from job_market_intel.db.transaction import transaction
from job_market_intel.scrapers.html_scraper.archive import archive_raw_payload
from job_market_intel.scrapers.html_scraper.client import HtmlScraperClient
from job_market_intel.scrapers.html_scraper.config import (
    HtmlScraperSettings,
    load_site_config,
)
from job_market_intel.scrapers.html_scraper.parser import HtmlScraperParser
from job_market_intel.validation.html_scraper_quality import filter_postings
from job_market_intel.validation.html_scraper_validator import HtmlScraperBatchValidator

_HTTP_STATUS_RE = re.compile(r"\b(4\d\d|5\d\d)\s+(?:Client|Server)\s+Error", re.IGNORECASE)


def _uses_structured_feed(site_config: Any) -> bool:
    """True when discovery reads a JSON/XML feed rather than HTML links.

    Feed items carry the site's canonical posting URL, which can live on a
    branded/tenant host different from ``base_url``; those URLs must not be
    rejected as offsite links by the quality gate.
    """
    return bool(
        site_config.listing_json_url.strip()
        or site_config.listing_sitemap_url.strip()
        or site_config.listing_json_path.strip()
        or (site_config.listing_json_selector.strip() and site_config.listing_json_attr.strip())
    )


class HtmlScraperPipelineRunResult(BaseModel):
    raw_count: int = Field(..., description="Posting pages fetched.")
    parsed_count: int = Field(..., description="Records parsed into typed models.")
    validation_passed: bool = Field(..., description="Whether batch validation passed.")
    cleaned_count: int = Field(..., description="Records cleaned and normalized.")
    inserted_count: int = Field(default=0, description="New jobs inserted.")
    updated_count: int = Field(default=0, description="Existing jobs updated.")
    unchanged_count: int = Field(default=0, description="Skipped (identical content hash).")
    failed_count: int = Field(default=0, description="Records that failed persistence.")
    fetch_failures: int = Field(default=0)
    issues: list[str] = Field(default_factory=list)


class HtmlScraperPipeline:
    def __init__(
        self,
        source_code: str,
        settings: HtmlScraperSettings | None = None,
        validation_settings: Any | None = None,
        client: Any | None = None,
        parser: HtmlScraperParser | None = None,
        validator: Any | None = None,
        cleaner: Any | None = None,
        site_config: Any | None = None,
    ) -> None:
        self._settings = settings or HtmlScraperSettings()
        self._source_code = source_code
        self._site_config = site_config or load_site_config(source_code, self._settings.sites_dir)
        self._validation_settings = validation_settings
        self._client = client or HtmlScraperClient(source_code, self._settings, self._site_config)
        self._parser = parser or HtmlScraperParser(self._site_config, source_code)
        self._validator = validator or HtmlScraperBatchValidator(validation_settings)
        if cleaner is not None:
            self._cleaner = cleaner
        else:
            from job_market_intel.cleaning.html_scraper_cleaner import (
                HtmlScraperCleaner as _Cleaner,
            )

            self._cleaner = _Cleaner(
                currency_iso_code=self._site_config.currency_iso_code,
                pay_period=self._site_config.pay_period,
                prefer_config_currency=self._site_config.prefer_config_currency,
            )

    def run(self, *, store_db: bool = True, max_jobs: int | None = None) -> HtmlScraperPipelineRunResult:
        from job_market_intel.db.job_repository import JobRepository

        logger.info(
            "Starting HTML scraper pipeline for {} (store_db={}, max_jobs={}).",
            self._source_code,
            store_db,
            max_jobs,
        )
        raw_jobs, fetch_failures = self._client.fetch_raw_jobs(max_jobs=max_jobs)
        if fetch_failures:
            logger.warning(
                "{} fetch failure(s) during the {} run: {}",
                len(fetch_failures),
                self._source_code,
                list(fetch_failures)[:5],
            )
        parsed, parse_issues = self._parser.parse_many(raw_jobs)
        parsed, rejected = filter_postings(
            parsed,
            site_host=urlparse(self._site_config.base_url).netloc,
            detail_pattern=self._site_config.detail_url_pattern,
            min_description_chars=self._site_config.min_description_chars,
            allow_offsite=_uses_structured_feed(self._site_config),
        )
        if rejected:
            logger.info(
                "html_scraper {}: dropped {} record(s) that are not postings (first: {})",
                self._source_code,
                len(rejected),
                rejected[0][1],
            )
        report = self._validator.validate(raw_jobs, parsed)
        cleaned = self._cleaner.clean_jobs(parsed)
        result = HtmlScraperPipelineRunResult(
            raw_count=len(raw_jobs),
            parsed_count=len(parsed),
            validation_passed=report.passed,
            cleaned_count=len(cleaned),
            fetch_failures=len(fetch_failures),
            issues=list(parse_issues) + list(getattr(report, "issues", []) or []),
        )
        if not store_db:
            logger.info("--no-db: skipping persistence")
            return result

        self._archive_raw_payloads(raw_jobs, cleaned)
        with get_session() as session:
            repo: Any = JobRepository()
            source_id = self._resolve_source_id(session)
            if source_id is None:
                logger.error("could not resolve or register source_id for {}", self._source_code)
                session.commit()
                return result
            session_id = self._open_scraping_session(session, repo, source_id)
            self._persist_cleaned_jobs(session, repo, cleaned, source_id, session_id, result)
            self._write_run_telemetry(session, repo, source_id, session_id, result, fetch_failures, report)
            session.commit()
        logger.info(
            "{} run complete: {} inserted, {} updated, {} unchanged, {} failed",
            self._source_code,
            result.inserted_count,
            result.updated_count,
            result.unchanged_count,
            result.failed_count,
        )
        return result

    def rate_limit_summary(self) -> dict[str, Any]:
        """Per-host 429/retry counters from the fetch client (empty for fakes)."""
        summary = getattr(self._client, "rate_limit_summary", None)
        if callable(summary):
            result = summary()
            if isinstance(result, dict):
                return result
        return {}

    def _archive_raw_payloads(self, raw_jobs: list[dict], cleaned: list[Any]) -> None:
        """Write each posting's raw payload to the content-addressed archive.

        Best-effort by design (see ``archive.py``): a failed write leaves
        ``raw_html_ref`` NULL and logs a warning, never failing the scrape.
        """
        url_to_html = {r.get("url"): r.get("html") for r in raw_jobs if r.get("url") and r.get("html")}
        for job in cleaned:
            raw = url_to_html.get(job.original_url)
            if raw:
                job.raw_html_ref = archive_raw_payload(raw, self._source_code, ext="html")

    def _resolve_source_id(self, session: Any) -> int | None:
        source_id = session.execute(
            text("SELECT source_id FROM ref.sources WHERE source_code = :code"),
            {"code": self._source_code},
        ).scalar()
        if source_id is not None:
            return int(source_id)
        logger.info(
            "ref.sources has no row for source_code={!r}; auto-registering from site_config.",
            self._source_code,
        )
        with transaction(session):
            created = session.execute(
                text(
                    """
                    INSERT INTO ref.sources
                        (source_code, source_name, source_type, base_url,
                         requires_auth, is_active)
                    VALUES (:code, :name, 'job_board', :url, false, true)
                    ON CONFLICT (source_code) DO UPDATE
                        SET is_active = true
                    RETURNING source_id
                    """
                ),
                {
                    "code": self._site_config.source_code,
                    "name": self._site_config.source_name,
                    "url": self._site_config.base_url,
                },
            ).scalar()
        return int(created) if created is not None else None

    def _open_scraping_session(self, session: Any, repo: Any, source_id: int) -> int | None:
        try:
            with transaction(session):
                return repo.create_scraping_session(
                    session,
                    source_id,
                    scraper_version="html_scraper",
                    trigger_type="manual",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not open scraping session for {}: {}", self._source_code, exc)
            return None

    def _persist_cleaned_jobs(
        self,
        session: Any,
        repo: Any,
        cleaned: list[Any],
        source_id: int,
        session_id: int | None,
        result: HtmlScraperPipelineRunResult,
    ) -> None:
        for job in cleaned:
            try:
                with transaction(session):
                    outcome = repo.save_cleaned_job(session, job, source_id=source_id, session_id=session_id)
                if outcome == "inserted":
                    result.inserted_count += 1
                elif outcome == "updated":
                    result.updated_count += 1
                else:
                    result.unchanged_count += 1
            except Exception as exc:  # noqa: BLE001
                result.failed_count += 1
                logger.warning("failed to persist {} job {}: {}", self._source_code, job.source_job_id, exc)

    def _write_run_telemetry(
        self,
        session: Any,
        repo: Any,
        source_id: int,
        session_id: int | None,
        result: HtmlScraperPipelineRunResult,
        fetch_failures: dict[str, str],
        report: Any,
    ) -> None:
        try:
            with transaction(session):
                if session_id is not None:
                    self._write_failed_scrapes(session, session_id, source_id, fetch_failures)
                self._write_source_statistics(session, source_id, result)
                self._write_scraper_log(session, session_id, source_id, result, report)
                if session_id is not None:
                    repo.finish_scraping_session(
                        session,
                        session_id,
                        status="completed" if report.passed else "partial",
                        jobs_found=result.raw_count,
                        jobs_new=result.inserted_count,
                        jobs_updated=result.updated_count,
                        jobs_failed=result.failed_count + result.fetch_failures,
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("telemetry write failed for {}: {}", self._source_code, exc)

    @staticmethod
    def _write_scraper_log(
        session: Any,
        session_id: int | None,
        source_id: int | None,
        result: HtmlScraperPipelineRunResult,
        report: Any,
    ) -> None:
        """Append one ops.scraper_logs row per run (Phase 2B.2 telemetry).

        The table exists in the base schema but had no writer. Schema
        invariants (discovered live 2027-01-01): session_id is NOT NULL (FK ->
        ops.scraping_sessions) and log_level is a lowercase enum
        (debug/info/warning/error/critical). A row is only written when a
        session is available.
        """
        if session_id is None:
            return
        passed = bool(report.passed)
        level = "info" if passed else "warning"
        issues = list(getattr(result, "issues", None) or [])
        detail = "; ".join(str(i) for i in issues[:3])
        session.execute(
            text(
                "INSERT INTO ops.scraper_logs "
                "(session_id, log_level, message, context) "
                "VALUES (:sid, :level, :msg, :ctx)"
            ),
            {
                "sid": session_id,
                "level": level,
                "msg": (
                    f"scrape validation={'passed' if passed else 'failed'} for source_id={source_id}: "
                    f"raw={result.raw_count} parsed={result.parsed_count} "
                    f"cleaned={result.cleaned_count} fetch_failures={result.fetch_failures}"
                )
                + (f"; issues: {detail}" if detail else ""),
                "ctx": json.dumps(
                    {
                        "source_id": source_id,
                        "raw": result.raw_count,
                        "parsed": result.parsed_count,
                        "cleaned": result.cleaned_count,
                        "validation_passed": passed,
                        "fetch_failures": result.fetch_failures,
                    }
                ),
            },
        )

    @staticmethod
    def _classify_failure(message: str) -> tuple[str, int | None]:
        """Map a fetch-error message to ``(error_type, http_status)``.

        ``http_status`` is the real 4xx/5xx code when the message carries one
        (e.g. requests' "403 Client Error"), and ``None`` for a timeout or a
        connection error that never reached the server.
        """
        lowered = message.lower()
        if "timeout" in lowered or "timed out" in lowered:
            return "timeout", None
        match = _HTTP_STATUS_RE.search(message)
        if match:
            return "http_error", int(match.group(1))
        return "fetch_error", None

    def _write_failed_scrapes(
        self, session: Any, session_id: int, source_id: int, fetch_failures: dict[str, str]
    ) -> None:
        for url, message in fetch_failures.items():
            error_type, http_status = self._classify_failure(str(message))
            session.execute(
                text(
                    "INSERT INTO ops.failed_scrapes "
                    "(session_id, source_id, url, error_type, error_message, http_status, retry_count) "
                    "VALUES (:session_id, :source_id, :url, :error_type, :error_message, :http_status, 0)"
                ),
                {
                    "session_id": session_id,
                    "source_id": source_id,
                    "url": url,
                    "error_type": error_type,
                    "error_message": str(message)[:2000],
                    "http_status": http_status,
                },
            )

    def _write_source_statistics(self, session: Any, source_id: int, result: HtmlScraperPipelineRunResult) -> None:
        persisted = result.inserted_count + result.updated_count + result.unchanged_count
        success_rate = (persisted / result.raw_count) if result.raw_count else 0.0
        session.execute(
            text(
                "INSERT INTO ops.source_statistics "
                "(source_id, stat_date, jobs_scraped, success_rate) "
                "VALUES (:source_id, current_date, :jobs_scraped, :success_rate) "
                "ON CONFLICT (source_id, stat_date) DO UPDATE "
                "SET jobs_scraped = EXCLUDED.jobs_scraped, "
                "success_rate = EXCLUDED.success_rate"
            ),
            {
                "source_id": source_id,
                "jobs_scraped": result.raw_count,
                "success_rate": round(success_rate, 4),
            },
        )
