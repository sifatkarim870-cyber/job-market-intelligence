"""HTTP client for discovering and fetching Burza rada HZZ (Croatia) vacancies."""

from __future__ import annotations

import re
import time
import urllib.parse

import requests
from loguru import logger

from job_market_intel.scrapers.burzarada_hr.config import BurzaradaHrSettings
from job_market_intel.scrapers.burzarada_hr.exceptions import BurzaradaHrFetchError
from job_market_intel.scrapers.burzarada_hr.models import RawBurzaradaHrJob

_JOB_ID_RE = re.compile(r"WebSifra=(\d+)", re.I)

_SEARCH_TERMS = [
    "radnik",
    "vozač",
    "kuhar",
    "konobar",
    "prodavač",
    "sestra",
    "inženjer",
    "učitelj",
    "profesor",
    "voditelj",
    "čistač",
    "skladištar",
    "tehničar",
    "programer",
    "odgajatelj",
    "zavarivač",
    "bravar",
    "zidar",
    "električar",
    "monter",
    "dostavljač",
]


class BurzaradaHrClient:
    """Client for Burza rada HZZ (burzarada.hzz.hr) Croatian employment portal."""

    def __init__(self, settings: BurzaradaHrSettings | None = None) -> None:
        self.settings = settings or BurzaradaHrSettings()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "hr-HR,hr;q=0.9,en-US;q=0.8,en;q=0.7",
                "Referer": f"{self.settings.base_url}/",
            }
        )

    def _fetch_html(self, url: str) -> str:
        """Fetch raw HTML with session cookie support and retry handling."""
        last_exc: Exception | None = None

        for attempt in range(1, 4):
            try:
                resp = self.session.get(url, timeout=self.settings.request_timeout)
                if resp.status_code in (404, 410):
                    raise BurzaradaHrFetchError(f"HTTP {resp.status_code} fetching {url}")
                resp.raise_for_status()
                resp.encoding = resp.apparent_encoding or "utf-8"
                return resp.text
            except BurzaradaHrFetchError:
                raise
            except requests.RequestException as exc:
                last_exc = exc
                logger.warning("Request error fetching {} (attempt {}/3): {}", url, attempt, exc)
                time.sleep(1.0 * attempt)
            except Exception as exc:
                raise BurzaradaHrFetchError(f"Unexpected error fetching {url}: {exc}") from exc
        raise BurzaradaHrFetchError(f"Exhausted retries fetching {url}: {last_exc}")

    def fetch_job_urls(
        self,
        max_pages: int | None = None,
        max_jobs: int | None = None,
    ) -> list[tuple[str, str]]:
        """Query search terms and extract unique (detail_url, job_id) pairs."""
        terms_limit = max_pages or self.settings.max_pages
        target_limit = max_jobs or self.settings.max_jobs_per_run
        discovered: dict[str, str] = {}

        terms_to_query = _SEARCH_TERMS[:terms_limit]
        for idx, term in enumerate(terms_to_query):
            encoded_term = urllib.parse.quote(term)
            search_url = f"{self.settings.search_url}?trazi=1&pojam={encoded_term}&top=1"
            logger.info(
                "Fetching Burza rada HZZ listings for term '{}' ({}/{})",
                term,
                idx + 1,
                len(terms_to_query),
            )
            try:
                html = self._fetch_html(search_url)
            except BurzaradaHrFetchError as exc:
                logger.warning("Failed to fetch listings for term '{}': {}", term, exc)
                continue

            new_count = 0
            for match in _JOB_ID_RE.finditer(html):
                job_id = match.group(1)
                if job_id not in discovered:
                    discovered[job_id] = f"{self.settings.base_url}/RadnoMjesto_Ispis.aspx?WebSifra={job_id}"
                    new_count += 1

            logger.info(
                "Found {} new job IDs for term '{}' (total unique: {})",
                new_count,
                term,
                len(discovered),
            )
            if target_limit and len(discovered) >= target_limit:
                break
            if self.settings.rate_limit_delay > 0 and idx < len(terms_to_query) - 1:
                time.sleep(self.settings.rate_limit_delay)

        logger.info("Discovered {} unique job postings across Burza rada HZZ.", len(discovered))
        return [(url, jid) for jid, url in discovered.items()]

    def fetch_job_detail(self, url: str, job_id: str) -> RawBurzaradaHrJob:
        """Fetch raw HTML for a single Burza rada HZZ vacancy."""
        html = self._fetch_html(url)
        return RawBurzaradaHrJob(url=url, job_id=job_id, html_content=html)

    def fetch_all_details(self, targets: list[tuple[str, str]]) -> list[RawBurzaradaHrJob]:
        """Fetch detail pages for all discovered job targets."""
        results: list[RawBurzaradaHrJob] = []
        total = len(targets)
        for idx, (url, job_id) in enumerate(targets, start=1):
            try:
                raw_job = self.fetch_job_detail(url, job_id)
                results.append(raw_job)
                if idx % 10 == 0 or idx == total:
                    logger.info("Fetched {}/{} Burza rada HZZ job details.", idx, total)
            except BurzaradaHrFetchError as exc:
                logger.warning("Skipping Burza rada HZZ job {} due to fetch error: {}", job_id, exc)
            if self.settings.rate_limit_delay > 0 and idx < total:
                time.sleep(self.settings.rate_limit_delay)
        return results
