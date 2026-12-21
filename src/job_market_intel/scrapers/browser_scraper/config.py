"""Configuration for the generic browser (Selenium) scraper framework.

Same idea as the HTML framework -- one JSON file per site -- but the pages are
rendered by a real Chrome before they are parsed. Sites that ship their job
listings as client-side JavaScript return an empty document to ``requests`` and
a full one to a browser.

The site config is a superset of the HTML framework's ``SiteConfig`` so the
parser, the quality gate, the validator, the cleaner and the persistence path
are the *same code*, not a copy that drifts.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from job_market_intel.scrapers.html_scraper.config import (
    HtmlScraperSettings,
    SiteConfig,
)


class BrowserSiteConfig(SiteConfig):
    """One browser-scraped site.

    Inherits every HTML-framework field (base_url, listing_path, selectors,
    detail_url_pattern, ...) and adds the knobs a real browser needs.
    """

    #: Wait for this selector to appear on a rendered listing page before
    #: reading it. Empty means "wait for document ready and take what is there".
    listing_ready_selector: str = Field(default="")
    #: Seconds to wait for the listing's own content. A JS board that has not
    #: finished rendering its cards yet yields an empty listing, not an error.
    listing_wait_seconds: int = Field(default=15, ge=1, le=180)
    #: Extra listing paths to walk after :attr:`listing_path`, in order. A board
    #: whose robots.txt forbids every paginated and query-string URL but allows
    #: its section fronts (Snagajob: ``/find-jobs/<filter>`` pages) exposes only
    #: the first page of each front, so a fixed set of fronts is the discovery
    #: surface. Links are de-duplicated across every seed, and ``max_pages`` is
    #: applied to each seed. Empty keeps the single-listing behaviour.
    listing_paths: list[str] = Field(default_factory=list)
    #: Selector that marks a rendered detail page's body. Used to wait before
    #: reading a detail page.
    detail_ready_selector: str = Field(default="")
    detail_wait_seconds: int = Field(default=10, ge=1, le=180)
    #: Extra seconds to wait after the detail selector appears but before the
    #: page is read. A selector is only the *first* fragment to arrive on an
    #: Angular/React page: measured on Töötukassa (2026-10-28), the title was
    #: present while the employer block and the requirements section were still
    #: rendering, so half an ad was captured. Zero keeps the old behaviour.
    detail_settle_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    #: Strip the query string (and fragment) from a discovered detail URL
    #: before it is fetched. A board can publish its ad links with tracking
    #: parameters that its own robots.txt forbids for a generic crawler while
    #: the clean path is allowed: jobstreet.com.ph/.sg disallow ``*/job/*?*type=``
    #: and ``*?`` but allow ``/job/<id>``, so their ad hrefs must be trimmed to
    #: the bare path to stay compliant. Off by default, so every existing source
    #: fetches the exact href the page linked.
    detail_url_strip_query: bool = Field(default=False)
    #: Scroll the listing to the bottom this many times before reading it.
    #: Many boards render the first screenful and load the rest on scroll.
    scroll_count: int = Field(default=0, ge=0, le=20)
    scroll_pause_seconds: float = Field(default=1.5, ge=0.0, le=30.0)
    #: Boards with a "load more" button render 20 ads and then wait for a click
    #: (Töötukassa's "Laadi veel"). When set, this selector is clicked
    #: :attr:`listing_more_clicks` times, waiting :attr:`listing_more_pause_seconds`
    #: after each click, before the page source is read.
    listing_more_selector: str = Field(default="", description="CSS selector for a 'load more' control on the listing")
    listing_more_clicks: int = Field(default=0, ge=0, le=20)
    listing_more_pause_seconds: float = Field(default=3.0, ge=0.0, le=30.0)
    #: Undetected-Chrome mode (seleniumbase). On by default: a plainly
    #: fingerprinted WebDriver is refused by most of the boards this framework
    #: exists for.
    uc_mode: bool = Field(default=True)
    headless: bool = Field(default=True)
    #: SeleniumBase's ``uc_open_with_reconnect`` wait, in seconds. Zero (the
    #: default) keeps the plain ``driver.get`` navigation every existing source
    #: relies on. A site whose Cloudflare managed challenge is not cleared by an
    #: ordinary undetected-Chrome load -- the live CDP session during page load
    #: is itself a detection signal -- can be given a small reconnect window
    #: here: the driver detaches from the tab, waits, and reattaches once the
    #: challenge has had time to solve. Measured on Jobat.be/JobbSafari, whose
    #: challenge the plain load did not clear from a CI runner's IP.
    uc_reconnect_seconds: float = Field(default=0.0, ge=0.0, le=30.0)
    #: Extra Chrome flags, space separated.
    chrome_args: str = Field(default="")
    #: Page text that means "we were served a challenge, not the site".
    challenge_markers: str = Field(default="")
    #: Built-in challenge markers to ignore for this site, comma separated.
    #: A board can legitimately embed a passive CAPTCHA widget and still serve
    #: ordinary content -- MojeDelo renders the reCAPTCHA badge on every ad --
    #: and the built-in marker list would reject those pages. Naming the marker
    #: here suppresses only that marker; every other built-in and every
    #: :attr:`challenge_markers` entry still fires, so a real challenge on the
    #: same board is still caught.
    ignore_challenge_markers: str = Field(default="")
    #: Treat a bot challenge on this site as a known, expected outcome instead
    #: of a failed run. Off by default: a challenge normally means the board
    #: refused this client, and the run must say so. Some boards answer a
    #: datacenter IP (a GitHub Actions runner) with a managed challenge while
    #: serving ordinary pages to a residential IP, so their CI run can never
    #: succeed. Naming such a site here keeps it enabled for local runs and
    #: future proxies while its runner reports the challenge as BLOCKED and
    #: exits 0 (zero rows persisted, no export) so one known-blocked board
    #: cannot fail the whole browser matrix. Every other board still fails
    #: loudly. Measured on 104_tw (2026-12-21).
    challenge_non_fatal: bool = Field(default=False)
    #: Page text that means "the origin returned an error page, not the ad"
    #: (a Cloudflare 502/503/504, an upstream proxy error). This is deliberately
    #: separate from :attr:`challenge_markers`: a hit here is a per-ad fetch
    #: failure and the run continues, so one bad minute at the origin does not
    #: throw away the rest of the batch, while a real bot challenge still stops
    #: the run. Measured on emploi.ma 2026-11-20, where origin 504s were stored
    #: as 60-word "Gateway time-out" job descriptions before this existed.
    error_markers: str = Field(default="")
    #: Cap on detail pages per run, independent of max_jobs.
    max_detail_pages: int = Field(default=40, ge=1, le=500)


class BrowserScraperSettings(HtmlScraperSettings):
    """Settings for the browser framework."""

    model_config = SettingsConfigDict(env_prefix="BROWSER_SCRAPER_", extra="ignore")

    @property
    def sites_dir(self) -> str:
        """Absolute path to the browser site config directory."""
        project_root = Path(__file__).resolve().parents[4]
        return str(project_root / "src" / "job_market_intel" / "scrapers" / "browser_scraper" / "sites")


def load_browser_site_config(source_code: str, sites_dir: str | None = None) -> BrowserSiteConfig:
    """Load a browser site config from JSON."""
    config_path = Path(sites_dir or BrowserScraperSettings().sites_dir) / f"{source_code}.json"
    if not config_path.exists():
        raise FileNotFoundError(f"Browser site config not found: {config_path}")
    with open(config_path, encoding="utf-8") as handle:
        data = json.load(handle)
    return BrowserSiteConfig(**data)


def list_available_browser_sites(sites_dir: str | None = None) -> list[str]:
    """List all available browser site config files."""
    sites_path = Path(sites_dir or BrowserScraperSettings().sites_dir)
    if not sites_path.exists():
        return []
    return sorted(path.stem for path in sites_path.glob("*.json"))
