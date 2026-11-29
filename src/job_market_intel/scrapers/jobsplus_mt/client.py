"""HTTP client for discovering and fetching Jobsplus (Malta) vacancies."""

from __future__ import annotations

import time

from bs4 import BeautifulSoup
from curl_cffi import requests as creq
from loguru import logger

from job_market_intel.scrapers.jobsplus_mt.config import JobsplusMtSettings
from job_market_intel.scrapers.jobsplus_mt.exceptions import JobsplusMtFetchError
from job_market_intel.scrapers.jobsplus_mt.models import RawJobsplusMtJob


class JobsplusMtClient:
    """Client for Jobsplus Malta (jobsplus.gov.mt) national employment portal."""

    def __init__(self, settings: JobsplusMtSettings | None = None) -> None:
        self.settings = settings or JobsplusMtSettings()

    def _fetch_html(self, url: str) -> str:
        """Fetch raw HTML fragment with retry handling."""
        headers = {
            "User-Agent": self.settings.user_agent,
            "Accept": "text/html, */*; q=0.01",
            "Accept-Language": "en-GB,en;q=0.9",
            "Referer": f"{self.settings.base_url}/vacancy",
            "X-Requested-With": "XMLHttpRequest",
        }
        last_exc: Exception | None = None

        for attempt in range(1, 4):
            try:
                resp = creq.get(
                    url,
                    headers=headers,
                    impersonate="chrome",
                    timeout=self.settings.request_timeout,
                )
                if resp.status_code in (404, 410):
                    raise JobsplusMtFetchError(f"HTTP {resp.status_code} fetching {url}")
                resp.raise_for_status()
                return resp.text
            except JobsplusMtFetchError:
                raise
            except Exception as exc:
                last_exc = exc
                logger.warning("Error fetching {} (attempt {}/3): {}", url, attempt, exc)
                time.sleep(1.0 * attempt)
        raise JobsplusMtFetchError(f"Exhausted retries fetching {url}: {last_exc}")

    def fetch_job_targets(
        self,
        max_pages: int | None = None,
        max_jobs: int | None = None,
    ) -> list[tuple[str, str, str | None]]:
        """Paginate GetVacancyListData and return (public_url, job_id, company_hint) tuples."""
        pages_limit = max_pages or self.settings.max_pages
        target_limit = max_jobs or self.settings.max_jobs_per_run
        discovered: dict[str, tuple[str, str | None]] = {}

        for page in range(1, pages_limit + 1):
            list_url = f"{self.settings.list_endpoint}?pageNumber={page}"
            logger.info("Fetching Jobsplus Malta listings page {}/{}", page, pages_limit)
            try:
                html = self._fetch_html(list_url)
            except JobsplusMtFetchError as exc:
                logger.warning("Failed to fetch listings page {}: {}", page, exc)
                break

            soup = BeautifulSoup(html, "html.parser")
            items = soup.select("ul.list-d > li[id]")
            if not items:
                logger.info("No more vacancy items on page {}; stopping pagination.", page)
                break

            new_count = 0
            for li in items:
                job_id = (li.get("id") or "").strip()
                if not job_id or not job_id.isdigit():
                    continue
                if job_id not in discovered:
                    public_url = f"{self.settings.base_url}/vacancy/vacancy-details?id={job_id}"
                    company_hint: str | None = None
                    p_tags = li.find_all("p")
                    if p_tags:
                        cand = p_tags[0].get_text(" ", strip=True)
                        if cand and "log in to view" not in cand.lower():
                            company_hint = cand
                    discovered[job_id] = (public_url, company_hint)
                    new_count += 1

            logger.info(
                "Found {} new job IDs on page {} (total unique: {})",
                new_count,
                page,
                len(discovered),
            )
            if target_limit and len(discovered) >= target_limit:
                break
            if self.settings.rate_limit_delay > 0 and page < pages_limit:
                time.sleep(self.settings.rate_limit_delay)

        logger.info("Discovered {} unique job postings across Jobsplus Malta.", len(discovered))
        return [(url, jid, comp) for jid, (url, comp) in discovered.items()]

    def fetch_job_detail(
        self,
        public_url: str,
        job_id: str,
        company_hint: str | None = None,
    ) -> RawJobsplusMtJob:
        """Fetch detail HTML fragment for a single Jobsplus Malta vacancy."""
        detail_url = f"{self.settings.detail_endpoint}?id={job_id}"
        html = self._fetch_html(detail_url)
        return RawJobsplusMtJob(
            url=public_url,
            job_id=job_id,
            html_content=html,
            company_hint=company_hint,
        )

    def fetch_all_details(
        self, targets: list[tuple[str, str, str | None]]
    ) -> list[RawJobsplusMtJob]:
        """Fetch detail fragments for all discovered job targets."""
        results: list[RawJobsplusMtJob] = []
        total = len(targets)
        for idx, (public_url, job_id, company_hint) in enumerate(targets, start=1):
            try:
                raw_job = self.fetch_job_detail(public_url, job_id, company_hint)
                results.append(raw_job)
                if idx % 10 == 0 or idx == total:
                    logger.info("Fetched {}/{} Jobsplus Malta job details.", idx, total)
            except JobsplusMtFetchError as exc:
                logger.warning("Skipping Jobsplus Malta job {} due to fetch error: {}", job_id, exc)
            if self.settings.rate_limit_delay > 0 and idx < total:
                time.sleep(self.settings.rate_limit_delay)
        return results
