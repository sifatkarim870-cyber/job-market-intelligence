"""Configuration for the generic HTML scraper framework.

Each site is configured via a JSON file in sites/ directory.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

#: The link selector the config generator writes for every site it cannot
#: inspect. It is a hypothesis, not a verified selector, so discovery applies
#: the same URL test to its matches that auto-detection uses.
GENERIC_LINK_SELECTOR = "a[href*='/job/'], a[href*='/vacancy/'], a[href*='/listing/'], a[href*='/career/']"


class SelectorConfig(BaseModel):
    job_card: str = Field(default="", description="CSS selector for job listing cards")
    job_link: str = Field(default="", description="CSS selector for job detail link")
    job_title: str = Field(default="", description="CSS selector for job title")
    company: str = Field(default="", description="CSS selector for company name")
    location: str = Field(default="", description="CSS selector for location")
    description: str = Field(default="", description="CSS selector for job description")
    posted_date: str = Field(default="", description="CSS selector for posting date")
    salary: str = Field(default="", description="CSS selector for salary")
    skills: str = Field(default="", description="CSS selector for skills list")
    employment_type: str = Field(default="", description="CSS selector for employment type")
    education_level: str = Field(default="", description="CSS selector for education level requirement")
    experience_level: str = Field(default="", description="CSS selector for experience level requirement")
    remote_work_type: str = Field(default="", description="CSS selector for remote / hybrid work type")
    job_category: str = Field(default="", description="CSS selector for job category / industry")


class SiteConfig(BaseModel):
    source_code: str = Field(..., description="Unique source code")
    source_name: str = Field(..., description="Human-readable source name")
    country: str = Field(..., description="Country name")
    base_url: str = Field(..., description="Site base URL")
    listing_path: str = Field(default="/jobs", description="Listing page path")
    #: Extra listing fronts walked after :attr:`listing_path`, each with the
    #: same pagination. A classifieds board whose pager is disallowed by its
    #: robots.txt (Subito's ``?o=`` offset is one) still publishes fresh ads on
    #: many category fronts, one per region; walking page 1 of each reaches a
    #: real volume without touching the disallowed parameter. De-duplicated
    #: against :attr:`listing_path`.
    listing_paths: list[str] = Field(default_factory=list, description="Extra listing fronts walked after listing_path")
    listing_pagination: str = Field(default="?page={page}", description="Pagination URL pattern")
    max_pages: int = Field(default=10, ge=1, description="Max listing pages")
    max_jobs_per_run: int = Field(default=60, ge=1, description="Max jobs per run")
    min_expected_jobs: int = Field(default=1, ge=1, description="Minimum expected jobs per run for validation")
    selectors: SelectorConfig = Field(default_factory=SelectorConfig)
    #: Which title source to trust, most-trusted first. "h1" is the job's name
    #: on a rendered posting page; "og:title" is the SEO string, which on
    #: some boards is the *posting's* title and on others is a category
    #: heading with the site name appended. A site that knows which is which
    #: says so here.
    title_priority: str = Field(
        default="h1,og:title,title-tag,selector",
        description="Comma-separated title sources, most trusted first.",
    )
    #: Some boards put a badge inside the heading itself (Empleos.net renders
    #: ``<h3>Contador <small>Vacante Fresca</small></h3>``), which would end up
    #: in the stored title. Elements matching this selector are removed from
    #: the heading before its text is read.
    title_strip_selector: str = Field(default="", description="Child elements to remove from the title heading")
    #: Some boards print a label and the date in one node ("Publicado el:
    #: 23-10-2026,"), which no CSS selector can split. When set, this regex's
    #: first match inside the posted-date text is the part to parse.
    posted_date_regex: str = Field(default="", description="Regex whose match inside the date text is the date")
    #: Classifieds boards let an advertiser publish without a title; the page
    #: then has an empty heading and the URL slug names nothing ("-Recruitment
    #: 29693"). When set, the opening sentence of the description is used as the
    #: title instead of that slug.
    title_from_description: bool = Field(
        default=False, description="Use the description's first sentence when no title exists"
    )
    detail_url_pattern: str = Field(default="", description="Detail URL pattern")
    id_from_url: bool = Field(default=True, description="Extract job ID from URL")
    #: Boards such as zaplata.bg put the stable numeric ID before a free-form
    #: slug (``/<category>/<city>/703291/servizen-tehnik/``). The last URL
    #: segment is empty for trailing-slash URLs and the slug repeats across
    #: cities, so this regex's first group is used as the job ID when set.
    id_url_regex: str = Field(default="", description="Regex whose first group is the job ID in a detail URL")
    #: Next.js boards embed the rendered job list in the page's
    #: ``__NEXT_DATA__`` JSON while rendering zero anchors server-side. When
    #: set, this dotted path (e.g. ``props.pageProps.jobs``) is read from that
    #: JSON instead of the CSS link selector, and each item is turned into a
    #: detail URL by :attr:`listing_json_url_template`.
    listing_json_path: str = Field(default="", description="Dotted path to the job list inside __NEXT_DATA__")
    listing_json_url: str = Field(default="", description="Absolute JSON endpoint that returns the job list")
    #: Some gateways answer a search only to POST (Karir's
    #: ``/v2/search/opportunities`` returns 405 for every GET). When this is
    #: ``POST``, :attr:`listing_json_body` is sent as the JSON request body.
    listing_json_method: str = Field(default="GET", description="HTTP method for listing_json_url (GET or POST)")
    #: JSON body for a POST listing endpoint. ``{limit}``, ``{offset}``,
    #: ``{zero_page}`` and ``{page}`` are substituted textually, so the body's
    #: own braces stay part of the JSON.
    listing_json_body: str = Field(default="", description="JSON template sent to a POST listing endpoint")
    listing_json_id_field: str = Field(default="id", description="Dotted field in each JSON job that holds its ID")
    listing_json_url_template: str = Field(default="", description="Detail URL template for JSON jobs, e.g. /jobs/{id}")
    #: Some pages embed the listing as a JSON attribute on a custom element
    #: instead of shipping anchors or a ``__NEXT_DATA__`` script (Sapo Emprego:
    #: ``<search-results-component :offers='[...]'>``). This selector names
    #: that element and :attr:`listing_json_attr` the attribute holding JSON.
    listing_json_selector: str = Field(
        default="", description="CSS selector for an element carrying embedded listing JSON"
    )
    listing_json_attr: str = Field(default="", description="Attribute on listing_json_selector that holds the JSON")
    #: A feed that already carries an absolute detail URL (``link``) needs no
    #: template. When set, this dotted field is used verbatim.
    listing_json_url_field: str = Field(default="", description="Dotted field in each JSON job holding its detail URL")
    #: A few boards publish their listing as XML rather than JSON (Personio's
    #: ``<co>.jobs.personio.de/xml`` feed, which already carries every field of
    #: every posting). When set, the response is parsed with ElementTree into
    #: the same nested dict/list shape and mapped through the ordinary
    #: :attr:`listing_json_path` / :attr:`detail_json_map` fields.
    listing_json_xml: bool = Field(default=False, description="Parse the listing_json_url response as XML, not JSON")
    #: Some boards render their listing client-side but publish a server-rendered
    #: XML sitemap of every posting. When set, discovery reads the sitemap's
    #: ``<loc>`` URLs (inflating a ``.gz`` body, and following a sitemap index)
    #: instead of a listing page, so no browser is needed to enumerate jobs.
    listing_sitemap_url: str = Field(default="", description="Sitemap (or sitemap index) URL to enumerate jobs from")
    #: Regex a ``<loc>`` URL must match to count as a posting (e.g. ``/emprego-``).
    listing_sitemap_pattern: str = Field(default="", description="Regex that a sitemap loc URL must match to be a job")
    #: Job URLs taken per sitemap page.
    listing_sitemap_limit: int = Field(default=500, ge=1, description="Max job URLs taken per sitemap page")
    #: Child sitemaps followed when the sitemap URL is a sitemap index.
    listing_sitemap_children: int = Field(default=5, ge=1, description="Child sitemaps followed from a sitemap index")
    #: Some boards make a whole card clickable with JavaScript instead of an
    #: anchor: Serbia's NSZ job search puts
    #: ``onclick="document.location.href='https://.../jobs/preview/104483'"``
    #: on a ``<div>`` and ships no ``<a href>`` at all, so the link selector
    #: matches elements that carry no ``href``. When set, this attribute is
    #: read from each ``job_link`` element and :attr:`listing_link_regex`
    #: extracts the detail URL from its value.
    listing_link_attr: str = Field(default="", description="Attribute holding the detail URL when job_link has no href")
    #: Regex whose first group is the URL inside :attr:`listing_link_attr`
    #: (e.g. ``href='([^']+)'``). Empty means the attribute *is* the URL.
    listing_link_regex: str = Field(
        default="", description="Regex whose first group is the detail URL in listing_link_attr"
    )
    #: Some gateways ship their JSON compressed, as an index-addressed zlib
    #: envelope (``{"_data_": {"0": 120, "1": 156, ...}}``) that the board's own
    #: bundle inflates with pako before parsing. When set, such a payload is
    #: inflated and parsed instead of being mapped as-is; a payload that is not
    #: that envelope is left untouched.
    json_inflate: bool = Field(
        default=False,
        description='Inflate a {"_data_": {index: byte}} zlib envelope before mapping',
    )
    #: Most boards answer plain ``requests`` fine, but a few sit behind an edge
    #: that rejects its TLS/HTTP2 fingerprint whatever the User-Agent (BestJobs
    #: answers 403 to every plain-``requests`` call, its own robots.txt
    #: included, while a browser is served normally). When this names a
    #: ``curl_cffi`` impersonation profile (``"chrome"``), the board's requests
    #: go through curl_cffi with that browser profile -- the same fix jobam's
    #: own client uses for its Cloudflare challenge.
    impersonate: str = Field(default="", description="curl_cffi impersonation profile, e.g. chrome")
    #: Boards that page by cursor (BestJobs puts ``nextCursor`` beside the
    #: cards) cannot be walked with ``{page}``. This names the dotted path to
    #: that cursor; put ``{cursor}`` in :attr:`listing_pagination` and the
    #: client carries the value from one response into the next request.
    listing_json_cursor_path: str = Field(
        default="", description="Dotted path to the listing payload's next-page cursor"
    )
    #: Next.js boards render the posting in the browser but ship the whole
    #: record inside ``<script id="__NEXT_DATA__">``. When set,
    #: :attr:`detail_json_path` is read from that script instead of from an
    #: element attribute (:attr:`detail_json_selector`/``attr``).
    detail_json_next_data: bool = Field(
        default=False, description="Read detail_json_path from the __NEXT_DATA__ script"
    )
    #: JSON APIs often page by offset rather than page number. When
    #: ``listing_pagination`` contains ``{offset}``, the client substitutes
    #: ``(page - 1) * listing_page_size`` instead of ``{page}``.
    listing_page_size: int = Field(default=20, ge=1, description="Items per page, used to compute {offset}")
    #: Some boards (Portugal's IEFP) only page a search through the form's own
    #: POST: the "next" button submits every hidden field alongside
    #: ``currentPage``/``pos``. When :attr:`listing_form_pagination` is non-empty
    #: the client reads the listing form once, then POSTs it back with the
    #: fields below overridden instead of requesting ``?page=N``.
    listing_form_selector: str = Field(
        default="form", description="CSS selector for the listing form in form-POST mode"
    )
    #: Form field name -> value template, applied before the pagination POST.
    #: ``{page}``, ``{offset}`` (``(page - 1) * listing_page_size``) and
    #: ``{page_size}`` are substituted.
    listing_form_pagination: dict[str, str] = Field(
        default_factory=dict,
        description="Form field -> value template for a form-POST listing page",
    )
    #: Some boards only serve a detail page as JSON. When set, the client fetches
    #: this template (``{id}`` substituted) and renders the mapped fields as a
    #: minimal HTML document, so the existing parser and validator keep working.
    detail_json_url: str = Field(
        default="", description="Absolute JSON detail URL template, e.g. https://api/jobs/{id}"
    )
    #: Some APIs address a posting in one language and answer 404 for another
    #: (Jobbnorge publishes each ad in only one of nb/en/nn/se). When set, and
    #: :attr:`detail_json_url` includes ``{language}``, these IDs are tried in
    #: order until one returns a payload.
    detail_json_languages: list[int] = Field(
        default_factory=list,
        description="Language IDs tried in order when detail_json_url has {language}",
    )
    #: Laravel/Inertia apps render nothing server-side but carry the whole page
    #: payload as JSON in an attribute (``<div id="app" data-page='{...}'>``).
    #: This selector/attribute pair names that element, and
    #: :attr:`detail_json_path` the dotted path to the posting object inside it.
    detail_json_selector: str = Field(
        default="", description="CSS selector for an element carrying embedded detail JSON"
    )
    detail_json_attr: str = Field(default="", description="Attribute on detail_json_selector that holds the JSON")
    detail_json_path: str = Field(
        default="", description="Dotted path inside the embedded detail JSON, e.g. props.offre"
    )
    #: Many boards publish a schema.org ``JobPosting`` block in the detail page's
    #: ``application/ld+json`` script, while the visible markup wraps the same
    #: fields in unlabelled layout divs. When set, the client reads that block and
    #: maps it through :attr:`detail_json_map` instead of using CSS selectors.
    detail_json_ld: bool = Field(default=False, description="Read the detail page's JobPosting JSON-LD block")
    #: Some boards print the ad body as ordinary markup while also publishing a
    #: schema.org ``JobPosting`` summary whose ``datePosted`` /
    #: ``hiringOrganization`` / ``jobLocation`` name fields the markup leaves
    #: unlabelled (Slovakia's HelloWorld prints the deadline as a bare date and
    #: the posted date nowhere). Unlike :attr:`detail_json_ld`, which replaces
    #: the page with the mapped block, this keeps the real markup for the
    #: description and only fills fields the CSS selectors left empty.
    detail_json_ld_fill: bool = Field(default=True, description="Fill empty fields from the page's JobPosting JSON-LD")
    detail_json_map: dict[str, str | list[str]] = Field(
        default_factory=dict,
        description="Output field -> dotted JSON path (or list of paths to concatenate)",
    )
    #: A few boards ship their body already entity-escaped ("&lt;div&gt;" instead
    #: of "<div>", Greenhouse's ``content`` among them). When set, the mapped
    #: description is ``html.unescape``-d once before rendering, so the parser
    #: sees real markup instead of literal ``<div>`` text.
    detail_html_unescape: bool = Field(
        default=False,
        description="html.unescape() the mapped description once before rendering",
    )
    #: Per-company ATS feeds (Lever, Ashby) are parameterised by an employer
    #: slug but never echo the company name in the payload, so a mapped feed
    #: would store "Unknown employer" for every ad. This constant fills the
    #: company only when the map produced no employer.
    detail_company_constant: str = Field(
        default="",
        description="Employer name used when detail_json_map has no company",
    )
    #: A schema.org ``baseSalary`` is structured -- a currency, a unit and a
    #: min/max or single value -- while :attr:`detail_json_map` can only render
    #: text, so a JSON-LD board's pay read as "not disclosed" even when the ad
    #: published a number. This maps the logical parts (``currency``, ``min``,
    #: ``max``, ``value``, ``unit``) to their dotted paths: the client puts them
    #: on the rendered ``#salary`` node as ``data-salary-*`` attributes and the
    #: parser lifts them into the raw record, keeping the salary numeric.
    detail_json_salary: dict[str, str] = Field(
        default_factory=dict,
        description="currency/min/max/value/unit -> dotted path in the payload",
    )
    #: A board that prints pay as one string ("800 - 850 EUR/luna") publishes no
    #: numeric field, so the cleaner (which stores a salary only from
    #: ``salary_min``/``salary_max``) reads the ad as "not disclosed". This
    #: regex is applied to the mapped salary text and may name the groups
    #: ``min``, ``max``, ``currency`` and ``unit`` (schema.org's HOUR/YEAR/...);
    #: whatever it captures lands in the raw record, where the cleaner's
    #: per-record unit and currency already apply.
    salary_text_regex: str = Field(
        default="", description="Regex with min/max/currency/unit named groups over salary text"
    )
    #: Some detail payloads carry the posting's canonical page URL, while the
    #: listing API only knows its numeric id (Navent boards build a
    #: ``/empleos/<slug>-<id>.html`` link the listing never sees). When set, the
    #: dotted path is read after the detail fetch and becomes the record's URL,
    #: so stored links are the ones the site itself publishes.
    detail_json_url_path: str = Field(default="", description="Dotted path in the detail payload holding its page URL")
    #: Some boards print each fact as a label beside its value in an unlabelled
    #: container (``<li><span>Töökoha asukoht</span><span>Harju maakond</span></li>``
    #: or ``<dt>Location</dt><dd>Tallinn</dd>``), which no CSS selector can
    #: address without pinning Tailwind class names that change on every deploy.
    #: This maps a field name (company, location, employment_type, salary,
    #: posted_date, and description on boards whose ad body sits in the same
    #: label/value shape) to the visible label whose sibling carries the value,
    #: and is consulted only when the normal selector produced nothing (except
    #: description, whose label wins over the generic fallback).
    detail_label_map: dict[str, str] = Field(
        default_factory=dict,
        description="Output field -> visible label whose sibling holds the value",
    )
    #: Some feeds return the complete posting in the listing payload, so the
    #: detail page adds nothing. When set, each listing item is mapped through
    #: :attr:`detail_json_map` directly instead of being fetched again.
    detail_json_from_listing: bool = Field(default=False, description="Build the record from the listing JSON item")
    #: Extra request headers, for APIs that require a custom token or flag
    #: (Jobnet's BFF rejects requests without ``x-csrf``).
    extra_headers: dict[str, str] = Field(
        default_factory=dict, description="Extra HTTP headers sent with every request"
    )
    user_agent: str = Field(
        default="job-market-intel-research (research@example.org)",
        description="Identifying UA",
    )
    request_timeout_seconds: int = Field(default=30, ge=1)
    inter_request_delay_seconds: float = Field(default=0.1, ge=0.0)
    currency_iso_code: str = Field(default="USD", description="Default currency")
    pay_period: str = Field(default="monthly", description="Default pay period")
    #: Some boards emit a schema.org ``baseSalary`` whose ``currency`` says USD
    #: while the numeric value is clearly the home-market currency (measured
    #: on the Latin-American Computrabajo platforms: a Paraguay posting stored
    #: 30,440,000 "USD" monthly whose scale is guaranies). By default the
    #: ad's own published currency wins over the board default, which is right
    #: for most boards (an NZ hourly wage must not be stamped NZD default).
    #: Opting in makes a board's configured currency always win, so those
    #: mislabelled payloads are stored in the home currency instead of USD.
    #: Only set on boards verified to mislabel currency in their own payloads.
    prefer_config_currency: bool = Field(
        default=False, description="Ignore the ad's published currency; always use the site default"
    )
    country_fallback: str = Field(default="", description="Fallback country name")
    #: The quality gate drops a parsed record whose body is shorter than this,
    #: because an auto-generated listing that links to navigation yields a page
    #: with no room for a real ad. 80 is the measured default; a government
    #: registry whose employers legitimately write a one-line "Náplň práce"
    #: (ÚPSVaR prints bodies as short as 30 chars) can lower it per site.
    min_description_chars: int = Field(
        default=80, ge=0, description="Shortest description that still counts as a posting"
    )


class HtmlScraperSettings(BaseSettings):
    """Global settings for the HTML scraper framework."""

    model_config = SettingsConfigDict(env_prefix="HTML_SCRAPER_", extra="ignore")

    @property
    def sites_dir(self) -> str:
        """Absolute path to the sites config directory."""
        # __file__ is scrapers/html_scraper/config.py; parents[4] is the project root.
        project_root = Path(__file__).resolve().parents[4]
        return str(project_root / "src" / "job_market_intel" / "scrapers" / "html_scraper" / "sites")


def load_site_config(source_code: str, sites_dir: str | None = None) -> SiteConfig:
    """Load a site config from JSON file.

    ``sites_dir`` used to default to the relative string
    ``scrapers/html_scraper/sites``, which only exists if the process happens to
    run from inside ``src/``. Every caller passed the absolute settings path, so
    the broken default was never exercised -- calling it without an argument
    raised ``FileNotFoundError``. It now resolves through the settings object.
    """
    config_path = Path(sites_dir or HtmlScraperSettings().sites_dir) / f"{source_code}.json"
    if not config_path.exists():
        raise FileNotFoundError(f"Site config not found: {config_path}")
    with open(config_path, encoding="utf-8") as f:
        data = json.load(f)
    return SiteConfig(**data)


def list_available_sites(sites_dir: str | None = None) -> list[str]:
    """List all available site config files."""
    sites_path = Path(sites_dir or HtmlScraperSettings().sites_dir)
    if not sites_path.exists():
        return []
    return sorted(p.stem for p in sites_path.glob("*.json"))
