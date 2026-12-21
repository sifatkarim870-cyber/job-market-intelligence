"""Fetches raw postings using the generic HTML scraper framework.

Uses plain HTTP (requests) + CSS selectors configured per site. No browser needed.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urljoin
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from curl_cffi.requests import exceptions as curl_exceptions
from loguru import logger

from . import host_budget
from .config import (
    GENERIC_LINK_SELECTOR,
    HtmlScraperSettings,
    SiteConfig,
    load_site_config,
)
from .exceptions import HtmlScraperFetchError, HtmlScraperResponseError
from .html_helpers import (
    _document_charset,
    _extract_attr,
    _extract_links_from_html,
    _extract_text,
    _is_job_url,
    _is_offsite_social,
    _LinkExtractor,
    _response_text,
)
from .json_helpers import (
    _as_number,
    _discovery_key,
    _fill_json_template,
    _inflate_indexed_zlib,
    _mapped_value,
    _salary_band,
    _string_of,
    _structured_salary_html,
    _xml_element_value,
    _xml_local_name,
    _xml_to_obj,
    dotted,
    mapped_json_html,
    walk_dotted,
)
from .jsonld import json_ld_job_posting as _json_ld_job_posting

#: Both HTTP libraries raise their own transport error, and curl_cffi's
#: ``CurlError`` is not a ``RequestException``, so a fetch that may go through
#: either transport has to catch both (see jobam's client for the MRO note).
_FETCH_ERRORS = (
    requests.RequestException,
    curl_exceptions.RequestException,
    curl_exceptions.CurlError,
)

#: Errors that mean no HTTP status was ever received, so the same request can be
#: sent again.
#:
#: minajobs.net closes the TLS connection on roughly one request in five
#: (``Connection closed abruptly`` / ``Connection timed out``) while serving the
#: same URL with HTTP 200 on the next attempt. Without a retry a single dropped
#: connection becomes a detail-page failure, and a dropped listing request
#: becomes a whole empty run.
_TRANSPORT_ERRORS = (
    requests.ConnectionError,  # also covers requests.exceptions.SSLError
    requests.Timeout,
    curl_exceptions.RequestException,
    curl_exceptions.CurlError,
)

#: HTTP *statuses* worth a bounded retry because they mean "the server is having
#: a moment", not "your request is wrong". A 4xx (except 429) is definitive and
#: is returned to the caller unchanged: repeating it only triples the load.
#:
#: educarriere.ci intermittently answers the listing with 500 from a GitHub
#: runner IP while serving 200 from a residential IP and passing whole scheduled
#: runs; a single 500 used to end the run (CI 41112360639, 2026-10-30). RFC 9110
#: names 500/502/503/504 as retryable server conditions. The 520-524 codes are
#: Cloudflare's origin-error band and behave the same way.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504, 520, 521, 522, 523, 524})

#: Six attempts with exponential backoff (2s, 4s, 8s, 16s, 30s, each plus up
#: to 25% jitter). A 429 without a positive Retry-After (Workable answers with
#: ``Retry-After: 0`` once its per-IP limit trips) waits at least
#: :data:`_RATE_LIMIT_COOLDOWN_SECONDS` instead, so the shared host budget can
#: actually let the window reset. Long enough for a vendor's ~60s window,
#: short enough that a board which is really down still fails inside its job
#: timeout (P0.7b).
_TRANSPORT_ATTEMPTS = 6
_TRANSPORT_BACKOFF_BASE_SECONDS = 2.0
_TRANSPORT_BACKOFF_MAX_SECONDS = 30.0
_TRANSPORT_JITTER_FRACTION = 0.25

#: RFC 9110 Retry-After may name a number of seconds or an HTTP-date. Never
#: sleep longer than this for one retry: a board asking for an hour would hold
#: a shard worker past its budget; the shared host budget carries the wait.
_RETRY_AFTER_MAX_SECONDS = 120.0

#: Minimum wait for a 429 whose Retry-After is absent, zero or unparseable.
#: Workable returned ``Retry-After: 0`` on 1,726 requests in run 50890708004;
#: honoring 0 literally retried every 0.5s and exhausted all attempts, leaving
#: 326 boards with zero rows. The 15s floor (with exponential backoff on top)
#: covers a typical 60s rate-limit window across the 6 attempts.
_RATE_LIMIT_COOLDOWN_SECONDS = 15.0


def _parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Parse a ``Retry-After`` header into seconds, or ``None`` when absent/invalid."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = when.timestamp() - (time.time() if now is None else now)
    if seconds != seconds:  # NaN guard
        return None
    return min(max(0.0, seconds), _RETRY_AFTER_MAX_SECONDS)


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff for retry ``attempt`` (1-based), with jitter."""
    base = min(
        _TRANSPORT_BACKOFF_MAX_SECONDS,
        _TRANSPORT_BACKOFF_BASE_SECONDS * (2 ** max(0, attempt - 1)),
    )
    return base + random.uniform(0.0, base * _TRANSPORT_JITTER_FRACTION)


#: Phrases that identify an anti-bot interstitial rather than a board's own
#: listing markup. Used only to explain an empty listing page in the logs.
_CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "enable javascript",
    "captcha",
    "ddos-guard",
    "qrator",
    "access denied",
    "attention required",
)

__all__ = [
    "HtmlScraperClient",
    "mapped_json_html",
    "_LinkExtractor",
    "_as_number",
    "_discovery_key",
    "_document_charset",
    "_extract_attr",
    "_extract_links_from_html",
    "_extract_text",
    "_fill_json_template",
    "_inflate_indexed_zlib",
    "_is_job_url",
    "_is_offsite_social",
    "_mapped_value",
    "_response_text",
    "_salary_band",
    "_string_of",
    "_structured_salary_html",
    "_xml_element_value",
    "_xml_local_name",
    "_xml_to_obj",
]


class HtmlScraperClient:
    """Fetches postings using plain HTTP and CSS selectors."""

    def __init__(
        self,
        source_code: str,
        settings: HtmlScraperSettings | None = None,
        site_config: SiteConfig | None = None,
    ) -> None:
        self._settings = settings or HtmlScraperSettings()
        self._site_config = site_config or load_site_config(source_code, self._settings.sites_dir)
        self._listing_cursor = ""
        self._listing_form_state: tuple[str, dict[str, str]] | None = None
        self._host_budget_dir = os.environ.get(host_budget.BUDGET_DIR_ENV, "").strip()
        self._rate_limit_429_by_host: dict[str, int] = {}
        self._retry_after_honored = 0
        self._retry_count = 0
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": self._site_config.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                **self._site_config.extra_headers,
            }
        )

    def listing_url(self, page: int = 1, listing_path: str | None = None) -> str:
        path = self._site_config.listing_path if listing_path is None else listing_path
        base = f"{self._site_config.base_url}{path}"
        if page <= 1:
            return base
        pagination = self._site_config.listing_pagination
        if "{cursor}" in pagination:
            # A cursor board has no page numbers: the next page is whatever the
            # previous response's cursor names, and there is none until then.
            if not self._listing_cursor:
                return base
            return base + pagination.replace("{cursor}", quote(self._listing_cursor, safe=""))
        # Boards that page by item offset (HelloWorld's ``/stranica/<n>``)
        # rather than page number; ``listing_page_size`` supplies the stride.
        if "{offset}" in pagination:
            offset = (page - 1) * self._site_config.listing_page_size
            return base + pagination.format(offset=offset)
        page_str = pagination.format(page=page)
        return base + page_str

    def detail_url(self, path_or_id: str) -> str:
        if self._site_config.detail_url_pattern:
            pattern = self._site_config.detail_url_pattern.format(id=path_or_id)
            return f"{self._site_config.base_url}{pattern}"
        return f"{self._site_config.base_url}{path_or_id}"

    def _job_id_from_url(self, url: str) -> str:
        """Stable job ID for a detail URL.

        Trailing-slash URLs would otherwise yield an empty ID, and slug-only
        IDs repeat across categories on boards such as zaplata.bg, so a
        configured ``id_url_regex`` wins when it matches.
        """
        pattern = self._site_config.id_url_regex.strip()
        if pattern:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        return url.rstrip("/").rsplit("/", 1)[-1]

    def _transport(self, method: str, url: str, headers: dict[str, str] | None = None, data=None):
        """Send one request through the board's transport.

        Every source gets plain ``requests`` unless the site config names a
        ``curl_cffi`` impersonation profile (see :attr:`SiteConfig.impersonate`),
        in which case the request is re-sent with a real browser's TLS/HTTP2
        fingerprint.
        """
        impersonate = self._site_config.impersonate.strip()
        timeout = self._site_config.request_timeout_seconds
        request_headers = dict(self._session.headers)
        if headers:
            request_headers.update(headers)
        if impersonate:
            return curl_requests.request(
                method,  # type: ignore[arg-type]
                url,
                impersonate=impersonate,
                headers=request_headers,
                data=data,
                timeout=timeout,
            )
        if method == "POST":
            return self._session.post(url, headers=request_headers, data=data, timeout=timeout)
        return self._session.get(url, headers=request_headers, timeout=timeout)

    def _transport_with_retry(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        data=None,
    ):
        """Send a request, retrying transient failures a bounded number of times.

        Two things are retried: a failure that never reached the server (a
        dropped connection or a timeout, see :data:`_TRANSPORT_ERRORS`), and a
        response whose status is in :data:`_RETRYABLE_STATUS_CODES` (429 and the
        5xx band). Any other response -- notably a 4xx -- is returned to the
        caller unchanged, because ``raise_for_status`` is what decides a status
        is fatal.

        Retryable statuses use exponential backoff with jitter; a positive
        ``Retry-After`` header (seconds or HTTP-date, capped) is honored for
        429/503 instead. A 429 with a zero/missing Retry-After waits at least
        :data:`_RATE_LIMIT_COOLDOWN_SECONDS` plus backoff. When a shard shared
        budget directory is configured, every attempt first reserves its host's
        next request slot and a 429 pushes that shared slot forward so sibling
        processes back off too.
        """
        last_error: Exception | None = None
        for attempt in range(1, _TRANSPORT_ATTEMPTS + 1):
            wait = host_budget.reserve_slot(self._host_budget_dir, url)
            if wait > 0:
                time.sleep(wait)
            try:
                resp = self._transport(method, url, headers=headers, data=data)
            except _TRANSPORT_ERRORS as exc:
                last_error = exc
                if attempt >= _TRANSPORT_ATTEMPTS:
                    break
                self._retry_count += 1
                self._log_retry(url, attempt, str(exc), _backoff_delay(attempt))
                continue
            if resp.status_code == 429:
                host = host_budget.host_of(url) or url
                self._rate_limit_429_by_host[host] = self._rate_limit_429_by_host.get(host, 0) + 1
            if resp.status_code in _RETRYABLE_STATUS_CODES:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                positive_retry_after = retry_after if retry_after is not None and retry_after > 0 else None
                if positive_retry_after is not None:
                    delay = positive_retry_after
                    reason = f"HTTP {resp.status_code} (Retry-After {positive_retry_after:.0f}s)"
                elif resp.status_code == 429:
                    delay = max(_backoff_delay(attempt), _RATE_LIMIT_COOLDOWN_SECONDS)
                    suffix = " (Retry-After 0s)" if retry_after is not None else ""
                    reason = f"HTTP 429{suffix}"
                else:
                    delay = _backoff_delay(attempt)
                    reason = f"HTTP {resp.status_code}"
                if resp.status_code == 429:
                    host_budget.penalize_host(self._host_budget_dir, url, delay)
                elif positive_retry_after is not None:
                    host_budget.penalize_host(self._host_budget_dir, url, positive_retry_after)
                if attempt < _TRANSPORT_ATTEMPTS:
                    if positive_retry_after is not None:
                        self._retry_after_honored += 1
                    self._retry_count += 1
                    self._log_retry(url, attempt, reason, delay)
                    continue
            return resp
        assert last_error is not None  # _TRANSPORT_ATTEMPTS >= 1
        raise last_error

    def rate_limit_summary(self) -> dict[str, Any]:
        """Counters reported by the runner (429s per host, Retry-After honored)."""
        return {
            "429_by_host": dict(sorted(self._rate_limit_429_by_host.items())),
            "retry_after_honored": self._retry_after_honored,
            "retries": self._retry_count,
        }

    def _log_retry(self, url: str, attempt: int, reason: str, delay: float) -> None:
        """Warn about a retry and sleep before the next attempt."""
        logger.warning(
            "html_scraper transient failure for {} (attempt {}/{}): {}; retrying in {:.1f}s",
            url,
            attempt,
            _TRANSPORT_ATTEMPTS,
            reason,
            delay,
        )
        time.sleep(delay)

    def _get(self, url: str) -> str:
        try:
            resp = self._transport_with_retry("GET", url)
            resp.raise_for_status()
            return _response_text(resp)
        except _FETCH_ERRORS as exc:
            raise HtmlScraperFetchError(f"HTTP request failed for {url}: {exc}") from exc

    def _get_bytes(self, url: str) -> bytes:
        """GET a URL and return the raw body (XML sitemaps may arrive gzipped)."""
        try:
            resp = self._transport_with_retry("GET", url)
            resp.raise_for_status()
            return resp.content
        except _FETCH_ERRORS as exc:
            raise HtmlScraperFetchError(f"HTTP request failed for {url}: {exc}") from exc

    def _sitemap_locs(self, url: str) -> list[str]:
        """Every ``<loc>`` in a sitemap, inflating gzip and following an index."""
        import gzip as _gzip

        raw = self._get_bytes(url)
        if raw[:2] == b"\x1f\x8b":
            raw = _gzip.decompress(raw)
        xml = raw.decode("utf-8", "ignore")
        locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", xml, re.S)
        if "<sitemapindex" in xml:
            out: list[str] = []
            for child in locs[: self._site_config.listing_sitemap_children]:
                out.extend(self._sitemap_locs(child.strip()))
            return out
        return locs

    def _sitemap_jobs(self, page: int) -> list[dict]:
        """Enumerate postings from a server-rendered XML sitemap.

        Boards that render their listing client-side often still publish a
        sitemap of every posting, which is far cheaper than driving a browser.
        """
        locs = self._sitemap_locs(self._site_config.listing_sitemap_url.strip())
        pattern = self._site_config.listing_sitemap_pattern.strip()
        if pattern:
            locs = [u for u in locs if re.search(pattern, u)]
        limit = self._site_config.listing_sitemap_limit
        start = (page - 1) * limit
        return [{"url": u, "title": ""} for u in locs[start : start + limit]]

    def _post_json(self, url: str, body: str) -> str:
        """POST a JSON body and return the response text.

        Search gateways that answer 405 to every GET (Karir's
        ``/v2/search/opportunities``) still return the listing to a POST, so
        the fetch has to carry a body rather than query parameters.
        """
        try:
            resp = self._transport_with_retry(
                "POST",
                url,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                data=body.encode("utf-8"),
            )
            resp.raise_for_status()
            return _response_text(resp)
        except _FETCH_ERRORS as exc:
            raise HtmlScraperFetchError(f"HTTP POST failed for {url}: {exc}") from exc

    def _post_form(self, url: str, fields: dict[str, str]) -> str:
        """POST an HTML form and return the response text.

        Boards that page a search through the form's own submit button (IEFP's
        ``Próximos``) carry ``currentPage``/``pos`` as hidden inputs, so the
        next page is a form submission rather than a ``?page=N`` URL.
        """
        try:
            resp = self._transport_with_retry("POST", url, data=fields)
            resp.raise_for_status()
            return _response_text(resp)
        except _FETCH_ERRORS as exc:
            raise HtmlScraperFetchError(f"HTTP form POST failed for {url}: {exc}") from exc

    def _select(self, soup: BeautifulSoup, selector: str) -> list:
        """Run a CSS selector, returning elements."""
        if not selector:
            return []
        try:
            return soup.select(selector)
        except Exception:
            return []

    def _select_one(self, soup: BeautifulSoup, selector: str):
        """Run a CSS selector, returning the first element."""
        if not selector:
            return None
        try:
            return soup.select_one(selector)
        except Exception:
            return None

    @staticmethod
    def _dotted(value: Any, path: str) -> Any:
        """Walk a dotted ``a.b.c`` path through nested dicts."""
        return dotted(value, path)

    @staticmethod
    def _walk_dotted(node: Any, keys: list[str]) -> Any:
        return walk_dotted(node, keys)

    def _jobs_from_payload(self, payload: Any) -> list[dict]:
        """Turn the JSON job list into discovery records with detail URLs."""
        path = self._site_config.listing_json_path.strip()
        template = self._site_config.listing_json_url_template.strip()
        url_field = self._site_config.listing_json_url_field.strip()
        if not template and not url_field:
            return []

        # Some public APIs (Jobbnorge) return a bare array instead of wrapping
        # it in an object, which leaves no path to point at.
        items = payload if path in ("", "$") else self._dotted(payload, path)
        if not isinstance(items, list):
            logger.warning("html_scraper listing JSON path {} is not a list", path)
            return []

        field = self._site_config.listing_json_id_field.strip() or "id"
        jobs = []
        for item in items:
            if not isinstance(item, dict):
                continue
            job_id = self._dotted(item, field)
            if job_id in (None, ""):
                continue
            url = self._detail_url_from_item(item, job_id, template, url_field)
            if url is None or _is_offsite_social(url):
                continue
            job = {"url": url, "title": "", "id": job_id, "listing": item}
            # The URL was built from the feed's own id, so that id — not a
            # regex over the URL — names the posting. It is also the only
            # identity a board with no per-posting page can offer.
            job["url_from_id"] = not url_field
            # Some feeds (the Danish Jobnet BFF among them) return the whole
            # posting, description included, so the detail page is redundant.
            if self._site_config.detail_json_from_listing:
                job["payload"] = item
            jobs.append(job)
        return jobs

    def _detail_url_from_item(self, item: dict, job_id: Any, template: str, url_field: str) -> str | None:
        """Build one posting's detail URL from its listing record."""
        if url_field:
            detail = self._dotted(item, url_field)
            if detail in (None, ""):
                return None
            return urljoin(self._site_config.base_url, str(detail))
        # ``{id}`` is the feed's configured id field; other placeholders name
        # nested item fields (Kalibrr's detail path needs the company code and
        # slug, not just the numeric id).
        rendered = template.replace("{id}", str(job_id))
        if "{" in rendered:
            rendered = _fill_json_template(item, rendered, None)
        if not rendered:
            return None
        return urljoin(self._site_config.base_url, rendered)

    def _json_listing_jobs(self, html: str) -> list[dict]:
        """Read a job list out of the listing page's embedded Next.js JSON.

        Next.js boards such as Jobzella render the list client-side but ship
        the same records inside ``<script id="__NEXT_DATA__">``. The CSS link
        selector sees no anchors there, so this opt-in path is the only way to
        discover postings without a browser.
        """
        if not self._site_config.listing_json_path.strip():
            return []

        soup = BeautifulSoup(html, "html.parser")
        script = soup.find("script", id="__NEXT_DATA__")
        if script is None or not script.string:
            logger.warning("html_scraper listing JSON missing (__NEXT_DATA__)")
            return []
        try:
            payload = json.loads(script.string)
        except json.JSONDecodeError as exc:
            logger.warning("html_scraper listing JSON is not valid JSON: {}", exc)
            return []

        self._remember_listing_cursor(payload)
        return self._jobs_from_payload(payload)

    def _remember_listing_cursor(self, payload: Any) -> None:
        """Keep the payload's next-page cursor for the following request.

        Cursor boards (BestJobs) answer page 2 to the same URL plus the cursor
        the previous response carried; ``listing_json_cursor_path`` names it.
        """
        path = self._site_config.listing_json_cursor_path.strip()
        if not path:
            return
        found = self._dotted(payload, path)
        self._listing_cursor = "" if found in (None, "") else str(found)

    def _embedded_json_payload(self, html: str, selector: str, attr: str, label: str) -> Any:
        """Parse the JSON an element carries in one of its attributes."""
        soup = BeautifulSoup(html, "html.parser")
        element = self._select_one(soup, selector)
        if element is None:
            raise HtmlScraperResponseError(f"embedded {label} element {selector} is missing from the page")
        raw = element.get(attr)
        if isinstance(raw, list):
            raw = next((value for value in raw if value), None)
        # Next.js ships the payload as the *text* of
        # ``<script id="__NEXT_DATA__">`` rather than as an attribute.
        if not raw and attr.strip().lower() in {"text", "string"}:
            raw = element.string or element.get_text()
        if not raw:
            raise HtmlScraperResponseError(f"embedded {label} attribute {attr} is empty on {selector}")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            try:
                return json.loads(raw, strict=False)
            except json.JSONDecodeError as exc:
                raise HtmlScraperResponseError(f"embedded {label} JSON on {selector} is invalid: {exc}") from exc

    def _embedded_json_jobs(self, html: str) -> list[dict]:
        """Read listing records from a JSON attribute on a custom element.

        Sapo Emprego renders the list client-side but ships the same 11 records
        in ``<search-results-component :offers='[...]'>``. Missing or malformed
        JSON is an error here, not an empty page, so a layout change is visible
        instead of silently producing zero postings.
        """
        payload = self._embedded_json_payload(
            html,
            self._site_config.listing_json_selector.strip(),
            self._site_config.listing_json_attr.strip(),
            "listing",
        )
        return self._jobs_from_payload(payload)

    def _embedded_detail_json(self, html: str) -> Any:
        """Read a posting object from JSON carried by the detail page itself.

        Laravel/Inertia boards such as agenceemploijeunes.ci render the page
        only in the browser but ship the whole payload in
        ``<div id="app" data-page='{"props": {...}}'>``. Missing or malformed
        JSON is an error so a layout change is visible rather than silent.
        """
        payload = self._embedded_json_payload(
            html,
            self._site_config.detail_json_selector.strip(),
            self._site_config.detail_json_attr.strip(),
            "detail",
        )
        path = self._site_config.detail_json_path.strip()
        if not path:
            return payload
        found = self._dotted(payload, path)
        if found in (None, ""):
            raise HtmlScraperResponseError(f"embedded detail JSON path {path} is missing from the page")
        return found

    def _next_data_detail_json(self, html: str) -> Any:
        """Read a posting object from the page's Next.js ``__NEXT_DATA__``.

        The mirror of :meth:`_json_listing_jobs` for a detail page: boards such
        as BestJobs render the ad in the browser but ship the whole record in
        ``<script id="__NEXT_DATA__">``, addressed by :attr:`detail_json_path`.
        Missing or malformed JSON is an error so a layout change is visible.
        """
        soup = BeautifulSoup(html or "", "html.parser")
        script = soup.find("script", id="__NEXT_DATA__")
        if script is None or not script.string:
            raise HtmlScraperResponseError(f"{self._site_config.source_code} detail page has no __NEXT_DATA__")
        try:
            payload = json.loads(script.string)
        except json.JSONDecodeError as exc:
            raise HtmlScraperResponseError(
                f"{self._site_config.source_code} __NEXT_DATA__ is not valid JSON: {exc}"
            ) from exc
        path = self._site_config.detail_json_path.strip()
        if not path:
            return payload
        found = self._dotted(payload, path)
        if found in (None, ""):
            raise HtmlScraperResponseError(f"__NEXT_DATA__ path {path} is missing from the detail page")
        return found

    def listing_data_url(self, page: int = 1) -> str:
        """The JSON listing endpoint for a 1-based page number."""
        base = self._site_config.listing_json_url.strip()
        # A few APIs number their first page zero (Jobbnorge's Jobs endpoint).
        if "{zero_page}" in base:
            return base.format(zero_page=page - 1)
        # Some APIs page from zero; ``{offset}`` keeps the framework's 1-based
        # page numbers and lets the site describe its own numbering.
        if "{offset}" in base:
            offset = (page - 1) * self._site_config.listing_page_size
            return base.format(offset=offset)
        if "{page}" in base:
            return base.format(page=page)
        if page <= 1:
            return base
        pagination = self._site_config.listing_pagination
        if "{cursor}" in pagination:
            # A JSON feed can page by an opaque token the previous response
            # carried (Workable's ``nextPageToken``) instead of a number.
            if not self._listing_cursor:
                return base
            return base + pagination.replace("{cursor}", quote(self._listing_cursor, safe=""))
        if "{offset}" in pagination:
            offset = (page - 1) * self._site_config.listing_page_size
            return base + pagination.format(offset=offset)
        return base + pagination.format(page=page)

    def _listing_body(self, page: int) -> str:
        """Render the JSON body for a POST listing endpoint.

        Substituted textually rather than with ``str.format`` because the body
        is itself JSON: ``{"limit":{limit},...}`` has to keep every brace that
        is not a placeholder.
        """
        template = self._site_config.listing_json_body
        if not template:
            return ""
        offset = (page - 1) * self._site_config.listing_page_size
        #: APIs that page by an inclusive item range (France Travail's
        #: ``"range": "0-149"``) need the last index as well as the first.
        offset_end = offset + self._site_config.listing_page_size - 1
        return (
            template.replace("{limit}", str(self._site_config.listing_page_size))
            .replace("{offset_end}", str(offset_end))
            .replace("{offset}", str(offset))
            .replace("{zero_page}", str(page - 1))
            .replace("{page}", str(page))
        )

    def _mapped_value(self, payload: Any, path: str, listing: dict | None) -> Any:
        """Resolve a ``detail_json_map`` path, allowing ``listing.`` fields."""
        return _mapped_value(payload, path, listing)

    def _json_detail_as_html(self, payload: Any, url: str, listing: dict | None = None) -> str:
        """Render mapped JSON fields into the minimal HTML the parser expects."""
        return mapped_json_html(self._site_config, payload, url, listing)

    def _html_listing_jobs(self, html: str, soup: BeautifulSoup) -> list[dict]:
        """Discover links on a server-rendered listing page."""
        jobs: list[dict] = []

        if self._site_config.listing_json_path.strip():
            jobs = self._json_listing_jobs(html)

        # Try configured CSS selector first
        link_els = [] if jobs else self._select(soup, self._site_config.selectors.job_link)
        generic_selector = self._site_config.selectors.job_link.strip() == GENERIC_LINK_SELECTOR
        link_attr = self._site_config.listing_link_attr.strip()
        link_pattern = self._site_config.listing_link_regex.strip()
        for el in link_els:
            link = _extract_attr(el, "href")
            if not link and link_attr:
                # A card that navigates with JavaScript carries its detail URL
                # in an attribute instead of an anchor (see listing_link_attr).
                link = self._link_from_attribute(el, link_attr, link_pattern)
            title = _extract_text(el)
            if link:
                link = urljoin(self._site_config.base_url, link)
                if _is_offsite_social(link):
                    continue
                # Every auto-generated config carries the same guess
                # ("a[href*='/job/']..."), and on most sites it matches the
                # navigation (/careers, /vacancy-list). A guess does not get to
                # skip the URL test that auto-detection must pass.
                if generic_selector and not _is_job_url(link):
                    continue
                jobs.append({"url": link, "title": title or ""})

        # If selector found nothing, auto-extract all job-looking links
        if not jobs:
            raw_links = _extract_links_from_html(html, self._site_config.base_url)
            jobs = [{"url": u, "title": t} for u, t in raw_links if not _is_offsite_social(u)]
        return jobs

    @staticmethod
    def _link_from_attribute(element, attr: str, pattern: str) -> str | None:
        """The detail URL a clickable card carries in a JS attribute.

        See ``SiteConfig.listing_link_attr``: the card navigates with
        ``onclick="document.location.href='...'"`` rather than an anchor, so
        the URL is read from the attribute and, when a pattern is configured,
        cut out of it.
        """
        raw = _extract_attr(element, attr)
        if not raw:
            return None
        if not pattern:
            return raw
        match = re.search(pattern, raw)
        return match.group(1) if match else None

    def _form_paged_listing(self, page: int) -> tuple[str, list[dict]]:
        """Fetch a listing page through the search form's own POST.

        The form is read once (its action and every hidden field), because the
        counters it carries -- session id, result count, current page -- are
        rewritten by the server on every response. Later pages resend that
        snapshot with :attr:`SiteConfig.listing_form_pagination` applied.
        """
        first_html: str | None = None
        if self._listing_form_state is None:
            first_html = self._get(self.listing_url(1))
            soup = BeautifulSoup(first_html, "html.parser")
            selector = self._site_config.listing_form_selector.strip() or "form"
            form = self._select_one(soup, selector)
            if form is None:
                logger.warning(
                    "html_scraper listing form {} not found; falling back to GET pagination",
                    selector,
                )
                return first_html, self._html_listing_jobs(first_html, soup)
            action = urljoin(self.listing_url(1), form.get("action") or self.listing_url(1))
            fields: dict[str, str] = {}
            for element in form.find_all(["input", "textarea"]):
                name = element.get("name")
                if not name:
                    continue
                if (element.get("type") or "").lower() in ("submit", "button", "file", "image"):
                    continue
                fields[name] = element.get("value") or ""
            self._listing_form_state = (action, fields)

        action, base_fields = self._listing_form_state
        if page <= 1:
            html = first_html if first_html is not None else self._get(self.listing_url(1))
        else:
            size = self._site_config.listing_page_size
            fields = dict(base_fields)
            for name, template in self._site_config.listing_form_pagination.items():
                fields[name] = template.format(
                    page=page,
                    offset=(page - 1) * size,
                    page_size=size,
                )
            html = self._post_form(action, fields)
        soup = BeautifulSoup(html, "html.parser")
        return html, self._html_listing_jobs(html, soup)

    def fetch_listing_page(self, page: int = 1, listing_path: str | None = None) -> tuple[str, list[dict]]:
        """Fetch one listing page. Returns (html, [job_links_with_titles]).

        ``listing_path`` selects which front to read when a site walks several
        (:attr:`SiteConfig.listing_paths`); ``None`` means the primary one.
        """
        if self._site_config.listing_json_url.strip():
            url = self.listing_data_url(page)
            if self._site_config.listing_json_method.strip().upper() == "POST":
                html = self._post_json(url, self._listing_body(page))
            else:
                html = self._get(url)
            if self._site_config.listing_json_xml:
                try:
                    payload = self._maybe_inflate(_xml_to_obj(html))
                except ElementTree.ParseError as exc:
                    raise HtmlScraperResponseError(
                        f"listing XML endpoint returned invalid XML for page {page}: {exc}"
                    ) from exc
            else:
                try:
                    payload = self._maybe_inflate(json.loads(html))
                except json.JSONDecodeError as exc:
                    raise HtmlScraperResponseError(
                        f"listing JSON endpoint returned non-JSON for page {page}: {exc}"
                    ) from exc
            self._remember_listing_cursor(payload)
            jobs = self._jobs_from_payload(payload)
        elif self._site_config.listing_sitemap_url.strip():
            jobs = self._sitemap_jobs(page)
            html = ""
        elif self._site_config.listing_json_selector.strip() and self._site_config.listing_json_attr.strip():
            html = self._get(self.listing_url(page, listing_path))
            jobs = self._embedded_json_jobs(html)
        elif self._site_config.listing_form_pagination:
            html, jobs = self._form_paged_listing(page)
        else:
            html = self._get(self.listing_url(page, listing_path))
            soup = BeautifulSoup(html, "html.parser")
            jobs = self._html_listing_jobs(html, soup)

        # Deduplicate by posting identity: the URL where the board has one
        # per posting, the feed's id where it does not.
        seen = set()
        unique_jobs = []
        for j in jobs:
            key = _discovery_key(j)
            if key not in seen:
                seen.add(key)
                unique_jobs.append(j)

        logger.info("html_scraper listing page {}: {} job link(s)", page, len(unique_jobs))
        if not unique_jobs and page == 1:
            self._warn_empty_listing(html)
        return html, unique_jobs

    def _warn_empty_listing(self, html: str) -> None:
        """Say *what* the runner actually received when page 1 has no links.

        A 200 response with none of the expected anchors is ambiguous: the
        board may have changed its markup, or it may be serving an anti-bot
        interstitial. ``listing page 1: 0 job link(s)`` alone cannot tell them
        apart, which is what made lucru_md's CI-only failure undiagnosable on
        2026-10-30. Log the title, size, a text sample and any known challenge
        marker, so the next run explains itself.
        """
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else "<no title>"
        sample = " ".join(soup.get_text(" ", strip=True).split())[:240]
        lowered = html.lower()
        marker = next((m for m in _CHALLENGE_MARKERS if m in lowered), "")
        logger.warning(
            "html_scraper listing page 1 yielded no links: title={!r} bytes={} sample={!r}"
            + (" challenge_marker={!r}" if marker else ""),
            title,
            len(html),
            sample,
            *([marker] if marker else []),
        )

    def _listing_seeds(self) -> list[str]:
        """``listing_path`` first, then each extra front, de-duplicated."""
        seeds = [self._site_config.listing_path]
        for extra in self._site_config.listing_paths:
            extra = (extra or "").strip()
            if extra and extra not in seeds:
                seeds.append(extra)
        return seeds

    def discover_detail_paths(self, max_jobs: int | None = None) -> tuple[list[dict], dict[str, str]]:
        """Walk listing pages, collecting detail URLs.

        Every front in :meth:`_listing_seeds` is walked in turn, so a board
        whose pager is disallowed can still be covered through its category
        fronts. Each front is paged 1..``max_pages``; the first page that adds
        nothing new (an exhausted pager, or a pagination string with no
        ``{page}``) ends that front and the next one begins.
        """
        found: list[dict] = []
        failures: dict[str, str] = {}
        seen_keys: set[str] = set()
        budget = max_jobs or self._site_config.max_jobs_per_run

        seeds = self._listing_seeds()
        multi = len(seeds) > 1
        for seed in seeds:
            self._discover_from_seed(seed, multi, seen_keys, found, failures, budget)
            if len(found) >= budget:
                break

        if not found and not failures:
            raise HtmlScraperResponseError("no postings found. The listing markup may have changed.")
        return found, failures

    def _discover_from_seed(
        self,
        seed: str,
        multi: bool,
        seen_keys: set[str],
        found: list[dict],
        failures: dict[str, str],
        budget: int,
    ) -> None:
        """Walk one front's pages, appending its new jobs to ``found``."""
        for page in range(1, self._site_config.max_pages + 1):
            try:
                _, jobs = self.fetch_listing_page(page, seed)
            except HtmlScraperFetchError as exc:
                failures[f"{seed} page={page}" if multi else f"page={page}"] = str(exc)
                logger.warning("html_scraper listing {} page {} failed: {}", seed, page, exc)
                break
            if not jobs:
                break
            new = 0
            for job in jobs:
                key = _discovery_key(job)
                if key not in seen_keys:
                    seen_keys.add(key)
                    found.append(job)
                    new += 1
            logger.info("html_scraper {} page {}: {} new ({} total)", seed, page, new, len(found))
            if len(found) >= budget:
                break
            if new == 0:
                # A page that adds nothing means the listing is repeating
                # itself -- an exhausted cursor, or a pager that ignores its
                # own parameter -- so this front is done.
                break
            time.sleep(self._site_config.inter_request_delay_seconds)

    def fetch_detail(self, url: str) -> str:
        """Fetch one detail page HTML."""
        return self._get(url)

    def _mapped_json_html(self, payload: Any, url: str, listing: dict | None = None) -> str:
        """Render a mapped JSON payload, refusing an empty field map."""
        html = self._json_detail_as_html(payload, url, listing)
        if not html:
            raise HtmlScraperFetchError(f"detail_json_map is empty for {self._site_config.source_code}")
        return html

    def _maybe_inflate(self, payload: Any) -> Any:
        """Inflate a board's ``_data_`` envelope, leaving other payloads alone."""
        if not self._site_config.json_inflate:
            return payload
        return _inflate_indexed_zlib(payload)

    def _load_json(self, url: str) -> Any:
        """Fetch one JSON document, keeping the error message specific."""
        try:
            return self._maybe_inflate(json.loads(self._get(url)))
        except json.JSONDecodeError as exc:
            raise HtmlScraperFetchError(f"detail JSON endpoint returned non-JSON for {url}: {exc}") from exc

    def _detail_json_payload(self, job_id: Any) -> Any:
        """Fetch a posting's JSON, trying each configured language."""
        template = self._site_config.detail_json_url.strip()
        languages = self._site_config.detail_json_languages
        if "{language}" not in template or not languages:
            return self._load_json(template.format(id=job_id))

        failure: HtmlScraperFetchError | None = None
        for language in languages:
            try:
                return self._load_json(template.format(id=job_id, language=language))
            except HtmlScraperFetchError as exc:
                failure = exc
        if failure is not None:
            raise failure
        raise HtmlScraperFetchError(f"no language configured for {template}")

    def _detail_page(self, job: dict) -> tuple[str, str | None]:
        """The HTML the parser reads for one discovered posting, plus its URL.

        The URL is normally the discovered one. A listing API that knows only
        numeric ids (Navent) leaves the canonical ``/<section>/<slug>-<id>.html``
        to the detail payload, and :attr:`detail_json_url_path` names it.
        """

        def finish(html: str, payload: Any) -> tuple[str, str | None]:
            path = self._site_config.detail_json_url_path.strip()
            canonical = self._dotted(payload, path) if path else None
            if canonical in (None, ""):
                return html, None
            return html, urljoin(self._site_config.base_url, str(canonical))

        if self._site_config.detail_json_from_listing and job.get("payload"):
            payload = job["payload"]
            return finish(self._mapped_json_html(payload, job["url"], job.get("listing")), payload)
        if self._site_config.detail_json_url.strip():
            job_id = job.get("id") or self._job_id_from_url(job["url"])
            payload = self._detail_json_payload(job_id)
            return finish(self._mapped_json_html(payload, job["url"], job.get("listing")), payload)
        if self._site_config.detail_json_selector.strip() and self._site_config.detail_json_attr.strip():
            page = self.fetch_detail(job["url"])
            payload = self._embedded_detail_json(page)
            return finish(self._mapped_json_html(payload, job["url"], job.get("listing")), payload)
        if self._site_config.detail_json_next_data:
            page = self.fetch_detail(job["url"])
            payload = self._next_data_detail_json(page)
            return finish(self._mapped_json_html(payload, job["url"], job.get("listing")), payload)
        if self._site_config.detail_json_ld:
            page = self.fetch_detail(job["url"])
            payload = _json_ld_job_posting(page)
            if payload is None:
                raise HtmlScraperFetchError(f"no JobPosting JSON-LD on {job['url']}")
            return finish(self._mapped_json_html(payload, job["url"], job.get("listing")), payload)
        return self.fetch_detail(job["url"]), None

    def fetch_raw_jobs(self, max_jobs: int | None = None) -> tuple[list[dict], dict[str, str]]:
        """Discover and fetch postings."""
        budget = self._site_config.max_jobs_per_run if max_jobs is None else max_jobs
        discovered, failures = self.discover_detail_paths(budget)

        selected = discovered[:budget]
        records = []
        for job in selected:
            inline = bool(self._site_config.detail_json_from_listing and job.get("payload"))
            try:
                html, canonical = self._detail_page(job)
                url = canonical or job["url"]
                if job.get("url_from_id"):
                    job_id = str(job["id"])
                elif self._site_config.id_from_url:
                    job_id = self._job_id_from_url(url)
                else:
                    job_id = url
                records.append(
                    {
                        "job_id": job_id,
                        "html": html,
                        "url": url,
                        "title_hint": job.get("title", ""),
                        "listing_page": None,
                    }
                )
            except HtmlScraperFetchError as exc:
                failures[job["url"]] = str(exc)
                logger.warning("html_scraper detail fetch failed for {}: {}", job["url"], exc)
            if not inline:
                time.sleep(self._site_config.inter_request_delay_seconds)

        if not records and not failures:
            raise HtmlScraperResponseError("discovery succeeded but every posting was dropped before fetching.")
        logger.info("html_scraper: {} record(s), {} failure(s)", len(records), len(failures))
        return records, failures
