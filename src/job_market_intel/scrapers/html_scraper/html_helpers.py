"""HTML, encoding, and link-extraction helpers for the generic HTML scraper."""

from __future__ import annotations

import codecs
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

_META_CHARSET = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?([-\w.:]+)""",
    re.IGNORECASE,
)


def _extract_attr(element, attr: str) -> str | None:
    """Extract an attribute value from a BeautifulSoup element."""
    if element is None:
        return None
    val = element.get(attr)
    return val.strip() if val else None


def _extract_text(element) -> str | None:
    """Extract cleaned text from a BeautifulSoup element."""
    if element is None:
        return None
    text = element.get_text(" ", strip=True)
    return text.strip() if text else None


def _is_offsite_social(url: str) -> bool:
    """Social/profile links are never a posting on the board being scraped."""
    from job_market_intel.validation.html_scraper_quality import OFFSITE_HOSTS

    host = urlparse(url).netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    return any(host == h or host.endswith("." + h) for h in OFFSITE_HOSTS)


def _is_job_url(url: str) -> bool:
    """Heuristic: does this URL look like a job detail page?

    Section URLs are rejected explicitly. Without that, the auto-detect pass
    happily returns ``/job-search/operations-jobs`` and ``/jobs/today/`` --
    category pages that mention "job" and were stored as postings.
    """
    from job_market_intel.validation.html_scraper_quality import (
        SECTION_FRAGMENTS,
        SECTION_SEGMENTS,
        has_job_keyword,
    )

    path = urlparse(url).path.lower()
    if len(path) <= 1:  # just "/"
        return False
    if not has_job_keyword(path):
        return False
    for fragment in SECTION_FRAGMENTS:
        if fragment in path:
            return False
    segments = [s for s in path.split("/") if s]
    last = segments[-1]
    if last in SECTION_SEGMENTS:
        return False
    return not (last.endswith(("-jobs", "-job")) or "-jobs-in-" in last)


class _LinkExtractor(HTMLParser):
    """Collect every anchor whose URL looks like a job detail page."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[tuple[str, str]] = []  # (url, text)
        self._current_href: str | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        self._current_href = dict(attrs).get("href")
        self._text_parts = []

    def handle_data(self, data):
        if self._current_href:
            self._text_parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag != "a" or not self._current_href:
            return
        full_url = urljoin(self.base_url, self._current_href)
        text = " ".join(self._text_parts).strip()
        if _is_job_url(full_url):
            self.links.append((full_url, text))
        self._current_href = None
        self._text_parts = []


def _extract_links_from_html(html: str, base_url: str) -> list[tuple[str, str]]:
    """Extract all job-looking links from HTML."""
    parser = _LinkExtractor(base_url)
    parser.feed(html)
    return parser.links


def _document_charset(content: bytes) -> str | None:
    """The charset a page declares about itself in its ``<meta>`` tags."""
    match = _META_CHARSET.search(content[:4096])
    if not match:
        return None
    name = match.group(1).decode("ascii", "ignore").strip().lower()
    try:
        codecs.lookup(name)
    except LookupError:
        return None
    return name


def _response_text(resp: requests.Response) -> str:
    """Decode a response, honouring the page's own charset declaration."""
    ctype = resp.headers.get("content-type", "").lower()
    declared = ""
    if "charset=" in ctype:
        declared = ctype.split("charset=", 1)[1].split(";")[0].strip(" '\"")
    encoding = (resp.encoding or "").strip()
    if not declared or not encoding:
        document = _document_charset(resp.content)
        if document:
            resp.encoding = document
        elif not encoding or encoding.lower() == "iso-8859-1":
            try:
                resp.content.decode("utf-8")
            except UnicodeDecodeError:
                if not encoding:
                    resp.encoding = resp.apparent_encoding
            else:
                resp.encoding = "utf-8"
    return resp.text
