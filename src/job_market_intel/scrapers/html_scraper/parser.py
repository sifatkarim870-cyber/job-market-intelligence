"""Turns an HTML-scraped page into a :class:`RawHtmlScraperJob` using CSS selectors.

Parsing is driven entirely by the site's :class:`SiteConfig` selectors -- no
custom Python needed per site.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from loguru import logger

from .config import SiteConfig
from .exceptions import HtmlScraperParseError
from .jsonld import json_ld_job_posting
from .models import RawHtmlScraperJob


def _select_one(soup: BeautifulSoup, selector: str):
    """Run a CSS selector, returning the first element."""
    if not selector:
        return None
    try:
        return soup.select_one(selector)
    except Exception:
        return None


def _select_attr(element, attr: str) -> str | None:
    if element is None:
        return None
    val = element.get(attr)
    return val.strip() if val else None


def _extract_text(element) -> str | None:
    if element is None:
        return None
    text = element.get_text(" ", strip=True)
    return text.strip() if text else None


def _split_attr(selector: str) -> tuple[str, str]:
    """Split ``"css@attr"`` into the CSS selector and the attribute to read.

    Some boards keep the machine-readable value in an attribute rather than the
    element's text: gleanerclassifieds prints "Post Date: 10/27 12:00 AM" but
    puts the full date in ``<time datetime="2026-10-27 00:00:00.0">``. A
    trailing ``@attribute`` lets a site config read that value without a
    per-site parser.
    """
    css, separator, attr = selector.rpartition("@")
    if not separator or not css.strip():
        return selector, ""
    return css.strip(), attr.strip()


def _extract_field(soup: BeautifulSoup, selector: str) -> str | None:
    """Read a configured selector: its text, or the attribute after ``@``."""
    if not selector:
        return None
    css, attr = _split_attr(selector)
    element = _select_one(soup, css)
    if attr:
        return _select_attr(element, attr)
    return _extract_text(element)


def _parse_date(text: str | None) -> date | None:
    """Best-effort date parsing from various formats."""
    if not text:
        return None
    text = text.strip()
    # Try common formats
    for fmt in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%d.%m.%Y",
        "%b %d, %Y",
        "%B %d, %Y",
        "%d %b %Y",
        "%d %B %Y",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Try extracting just the date portion from ISO datetime
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    # RFC 2822 (RSS/Atom feeds: "Wed, 18 Nov 2026 00:00:00 +0530").
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError):
        pass
    return None


def _meta_title(soup: BeautifulSoup) -> str | None:
    """``og:title`` is set by the page author for exactly this purpose."""
    for attr in ("property", "name"):
        tag = soup.find("meta", attrs={attr: "og:title"})
        if tag and tag.get("content"):
            return str(tag["content"]).strip()
    return None


def _site_brand(site_host: str) -> str:
    host = site_host.split(":")[0].lower()
    if host.startswith("www."):
        host = host[4:]
    return host.split(".")[0] if host else ""


def _brand_names(site_host: str) -> tuple[str, ...]:
    """Both ``prace.cz`` and ``prace``: sites prefix titles with either."""
    host = site_host.split(":")[0].lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ()
    short = host.split(".")[0]
    return (host, short) if short != host else (host,)


def _usable_title(candidate: str | None, *, site_host: str = "", max_len: int = 120) -> str | None:
    """Filter page furniture masquerading as a job title.

    ``0 €`` and ``Choose language:`` are real examples of an ``h1`` on a
    posting page; both passed the earlier version because it only checked
    length, and they were stored as job titles. A leading site name is also
    stripped: prace.cz publishes ``Prace.cz - Řidič/ka C+E`` as ``og:title``.
    """
    if not candidate:
        return None
    text = candidate.strip().strip("-–—|:")
    brand = _site_brand(site_host)
    for name in _brand_names(site_host):
        for separator in (" - ", " | ", " – ", " — ", " :: "):
            prefix = f"{name}{separator}".lower()
            if text.lower().startswith(prefix):
                text = text[len(prefix) :].strip()
                break
    if not 3 <= len(text) <= max_len:
        return None
    if sum(char.isalpha() for char in text) < 3:
        return None
    from job_market_intel.validation.html_scraper_quality import NAV_TITLES

    lowered = text.lower()
    if lowered in NAV_TITLES:
        return None
    return None if brand and lowered == brand else text


def _clean_doc_title(soup: BeautifulSoup, site_host: str) -> str | None:
    """``<title>`` minus the site name: "Mesar m/z - Posao.hr" -> "Mesar m/z"."""
    tag = soup.find("title")
    text = tag.get_text(" ", strip=True) if tag else ""
    if not text:
        return None
    brand = _site_brand(site_host)
    for separator in (" | ", " – ", " — ", " - ", " :: ", " » ", " · "):
        if separator not in text:
            continue
        parts = [part.strip() for part in text.split(separator)]
        if not any(brand and brand in part.lower() for part in parts):
            continue
        kept = [part for part in parts if not (brand and brand in part.lower())]
        if kept:
            return max(kept, key=len)
    return text


def _strip_children(element, selector: str) -> None:
    """Drop badge/chip elements from a heading before its text is read."""
    if element is None or not selector:
        return
    for child in element.select(selector):
        child.decompose()


def _extract_title(
    soup: BeautifulSoup,
    selector: str,
    *,
    site_host: str = "",
    priority: str = "",
    strip_selector: str = "",
) -> tuple[str | None, str]:
    """Pick the most trustworthy title on the page.

    The default order is ``h1`` first because on a rendered posting page it is
    the job's name: ethiojobs.net's ``og:title`` is the SEO string "Event
    Organizer Jobs and Vacancies in Ethiopia | Ethiojobs." while its ``h1`` is
    "Event Organizer". minajobs.net is the opposite -- its ``h1`` is the
    category heading "OFFRES D'EMPLOIS" and its ``og:title`` is the posting's
    own title -- so the order is configurable per site.

    The generic configs use ``h1, h2, h3, [class*='title']``, and
    ``select_one`` returns whichever appears first in the document -- on
    skill.jobs that was the "Position Summary" heading, on prace.cz an
    employer blurb.

    Titles that are page furniture ("Choose language:", "0 €") are filtered
    out before any of this, so a wrong heading falls through instead of being
    stored.
    """
    order = [part.strip() for part in (priority or "h1,og:title,title-tag,selector").split(",")]

    for source in order:
        if source == "h1":
            heading = soup.find("h1")
            _strip_children(heading, strip_selector)
            candidate = _usable_title(_extract_text(heading), site_host=site_host)
        elif source == "og:title":
            candidate = _usable_title(_meta_title(soup), site_host=site_host)
        elif source == "title-tag":
            candidate = _usable_title(_clean_doc_title(soup, site_host), site_host=site_host)
        elif source == "selector":
            candidate = None
            for element in soup.select(selector) if selector else []:
                _strip_children(element, strip_selector)
                candidate = _usable_title(_extract_text(element), site_host=site_host)
                if candidate:
                    break
        else:
            continue
        if candidate:
            return candidate, source

    return None, ""


#: Class/id fragments that hold the body of a posting on boards across the
#: languages in scope. Used only when the configured selector returns nothing.
_DESCRIPTION_HINTS = (
    "job-description",
    "jobdescription",
    "job-detail",
    "jobdetail",
    "description",
    "desc",
    "detail",
    "content",
    "vacancy",
    "offer",
    "annonce",
    "descripcion",
    "beschreibung",
    "описание",
    "опис",
)

_DESCRIPTION_SELECTOR = ", ".join(
    [f"[class*='{h}']" for h in _DESCRIPTION_HINTS] + [f"[id*='{h}']" for h in _DESCRIPTION_HINTS] + ["article", "main"]
)


def _fallback_description(soup: BeautifulSoup, min_chars: int = 200) -> str | None:
    """Find the posting body when the configured selector misses it.

    Auto-generated configs guess ``.job-description, .description, ...``; on
    kosovajob, prace.cz, kalibrr and enbek.kz that selector matched nothing, so
    the row was stored with an empty description and the quality gate had to
    throw away a real posting. The largest link-light block among the usual
    container hints is a good enough second attempt.
    """
    best = ""
    for element in soup.select(_DESCRIPTION_SELECTOR):
        text = element.get_text(" ", strip=True)
        if len(text) <= len(best) or len(text) < min_chars:
            continue
        link_chars = sum(len(a.get_text(strip=True)) for a in element.find_all("a"))
        if link_chars > 0.5 * len(text):
            continue  # navigation block
        best = text
        if len(best) > 20000:
            break
    return best[:20000] or None


def _first_sentence(text: str | None, max_len: int = 80) -> str | None:
    """The opening clause of a body, used as a label when a board has no title.

    Classifieds sites let the advertiser skip the title field; the ad body then
    opens with the role ("Seeking fulltime Goat Farmer in Portmore area."). The
    alternative fallbacks on such a page are the URL slug ("-Recruitment 29693")
    or the site's reference number, neither of which names the job.
    """
    if not text:
        return None
    head = re.split(r"(?<=[.!?])\s|\n", text.strip(), maxsplit=1)[0]
    head = head.strip(" -–—:;,.|")
    if len(head) > max_len:
        head = head[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    return head if len(head) >= 3 else None


def _resolve_title(
    soup: BeautifulSoup,
    selector: str,
    url: str | None,
    title_hint: str | None,
    source_code: str,
    *,
    site_host: str = "",
    priority: str = "",
    strip_selector: str = "",
    description: str | None = None,
) -> tuple[str, str]:
    """Title + where it came from. Raises when the page names nothing."""
    title, source = _extract_title(
        soup,
        selector,
        site_host=site_host,
        priority=priority,
        strip_selector=strip_selector,
    )
    if title:
        return title, source

    hint = _usable_title(title_hint)
    if hint:
        return hint, "listing"

    # Only boards that opt in (``title_from_description``) reach this: their
    # ads may carry no title at all, while the body still opens with the role.
    label = _first_sentence(description)
    if label:
        return label, "description"

    # Fallback: derive a title from the URL slug before giving up, e.g.
    # "/jobs/senior-developer-role-123" -> "Senior Developer Role".
    if url:
        last_segment = url.rsplit("/", 1)[-1].split("?")[0].split("#")[0]
        slug = re.sub(r"-\d+$", "", last_segment)  # drop the trailing id
        if slug and len(slug) > 3:
            return slug.replace("-", " ").replace("_", " ").title(), "url-slug"

    raise HtmlScraperParseError(f"{source_code} posting has no title. The detail page markup may have changed.")


_LABEL_FIELDS = (
    "company",
    "location",
    "employment_type",
    "salary",
    "posted_date",
    "education_level",
    "experience_level",
    "remote_work_type",
    "job_category",
)

#: Elements that plausibly carry a form-style label. Kept narrow on purpose:
#: a bare ``div`` holding the word "Location" is usually a heading, while a
#: ``span``/``dt``/``th`` beside the value is the label. ``p`` and ``strong``
#: appear on boards that bold the label inside a paragraph.
_LABEL_TAGS = ("span", "dt", "th", "label", "strong", "b", "p", "div")


def _normalise_label(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold().rstrip(":")


def _label_value(soup: BeautifulSoup, label: str) -> str | None:
    """The value printed beside ``label`` on a detail page.

    Three shapes are measured in the wild and all three are handled:

    * ``<li><span>Töökoha asukoht</span><div><p>Harju maakond</p></div></li>``
    * ``<li><span>Töötasu (bruto)</span><span>alates 1970 EUR</span></li>``
    * ``<dt>Location</dt><dd>Tallinn</dd>``

    The label must be the element's *own* text, so a container that happens to
    hold the label plus the value does not match itself. When the label's next
    sibling is empty (a wrapper around a nested value), the *parent's* next
    sibling is tried, which covers ``<div><span>Location</span></div><div>...``.
    """
    wanted = _normalise_label(label)
    if not wanted:
        return None
    for node in soup.find_all(_LABEL_TAGS):
        own = " ".join(string for string in node.find_all(string=True, recursive=False))
        if _normalise_label(own) != wanted:
            continue
        sibling = node.find_next_sibling()
        if sibling is not None:
            text = _extract_text(sibling)
            if text:
                return text
        parent = node.parent
        if parent is not None:
            sibling = parent.find_next_sibling()
            if sibling is not None:
                text = _extract_text(sibling)
                if text:
                    return text
    return None


def _fill_from_labels(
    soup: BeautifulSoup,
    label_map: dict[str, str],
    values: dict[str, str | None],
) -> dict[str, str | None]:
    """Fill empty fields from label/value rows (see ``detail_label_map``).

    Only gaps are filled: a selector that already produced a value wins,
    because it was written for this site and a label can appear twice on one
    page (salary in the ad body and again in the summary table).
    """
    if not label_map:
        return values
    for field, label in label_map.items():
        if field not in _LABEL_FIELDS or not label:
            continue
        current = values.get(field)
        if current and not (field == "company" and current == "Unknown employer"):
            continue
        found = _label_value(soup, label)
        if found:
            values[field] = found
    return values


#: schema.org ``JobPosting`` paths that fill fields the markup may not name.
#: Only fields the detail parser reads from CSS/labels are listed -- the ad body
#: always comes from the markup, never from the block's own summary sentence.
#: ``jobLocation`` is a list of ``Place`` objects on most boards and a single
#: one on the rest, so :func:`_json_ld_value` unwraps a list at every step.
_JSON_LD_FIELDS: dict[str, tuple[str, ...]] = {
    "company": ("hiringOrganization", "name"),
    "location": ("jobLocation", "address", "addressLocality"),
    "employment_type": ("employmentType",),
    "posted_date": ("datePosted",),
    "closing_date": ("validThrough",),
    "education_level": ("educationRequirements",),
    "experience_level": ("experienceRequirements",),
    "remote_work_type": ("jobLocationType",),
    "job_category": ("occupationalCategory",),
}


def _nested_obj_text(node: dict) -> str | None:
    for candidate_key in ("credentialCategory", "name", "value", "text", "description"):
        val = node.get(candidate_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    months = node.get("monthsOfExperience")
    if months is not None:
        return f"{months} months experience"
    return None


def _json_ld_value(posting: dict, keys: tuple[str, ...]) -> str | None:
    """Follow a dotted path through a JSON-LD ``JobPosting`` to a string."""
    node: Any = posting
    for key in keys:
        if isinstance(node, list):
            node = node[0] if node else None
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    if isinstance(node, list):
        str_items = [str(x).strip() for x in node if isinstance(x, (str, int, float)) and str(x).strip()]
        if str_items:
            return ", ".join(str_items)
        node = node[0] if node else None
    if isinstance(node, dict):
        return _nested_obj_text(node)
    if isinstance(node, (str, int, float)):
        val_str = str(node).strip()
        return val_str or None
    return None


def _extract_json_ld_location(posting: dict) -> str | None:
    """Extract a human-readable location string from JSON-LD jobLocation."""
    loc = posting.get("jobLocation")
    if isinstance(loc, list):
        loc = loc[0] if loc else None
    if isinstance(loc, str):
        return loc.strip() or None
    if not isinstance(loc, dict):
        return None
    addr = loc.get("address")
    if isinstance(addr, str):
        return addr.strip() or None
    if isinstance(addr, dict):
        parts = [
            str(addr.get("addressLocality") or "").strip(),
            str(addr.get("addressRegion") or "").strip(),
            str(addr.get("addressCountry") or "").strip(),
        ]
        non_empty = [p for p in parts if p]
        if non_empty:
            return ", ".join(non_empty)
    name = loc.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _parse_salary_min_max(val: Any) -> tuple[float | None, float | None, str | None]:
    if isinstance(val, dict):
        min_val = _as_number(val.get("minValue"))
        max_val = _as_number(val.get("maxValue"))
        if min_val is None and max_val is None:
            min_val = max_val = _as_number(val.get("value"))
        unit_text = str(val.get("unitText") or "").strip().upper()
        return min_val, max_val, unit_text or None
    if isinstance(val, (int, float, str)):
        single = _as_number(val)
        return single, single, None
    return None, None, None


def _format_salary_text(
    min_val: float | None, max_val: float | None, currency: str, unit_text: str | None
) -> str | None:
    parts = []
    if min_val is not None and max_val is not None and min_val != max_val:
        parts.append(f"{min_val:g} - {max_val:g}")
    elif min_val is not None:
        parts.append(f"{min_val:g}")
    if currency:
        parts.append(currency)
    if unit_text:
        parts.append(f"per {unit_text.lower()}")
    return " ".join(parts) if parts else None


def _extract_json_ld_salary(posting: dict) -> tuple[str | None, dict[str, float | str]]:
    """Extract salary text and structured bounds from JSON-LD baseSalary/estimatedSalary."""
    base = posting.get("baseSalary") or posting.get("estimatedSalary")
    if not base:
        return None, {}
    if isinstance(base, str):
        return base.strip() or None, {}
    if isinstance(base, (int, float)):
        return str(base), {"salary_min": float(base), "salary_max": float(base)}
    if not isinstance(base, dict):
        return None, {}

    currency = str(base.get("currency") or "").strip().upper()
    min_val, max_val, unit_text = _parse_salary_min_max(base.get("value"))

    facts: dict[str, float | str] = {}
    if min_val is not None:
        facts["salary_min"] = min_val
    if max_val is not None:
        facts["salary_max"] = max_val
    if currency and re.fullmatch(r"[A-Z]{3}", currency):
        facts["salary_currency"] = currency
    if unit_text:
        facts["salary_unit_text"] = unit_text

    text_repr = _format_salary_text(min_val, max_val, currency, unit_text)
    return text_repr, facts


def _fill_from_json_ld(
    html: str, values: dict[str, str | None]
) -> tuple[dict[str, str | None], dict[str, float | str]]:
    """Fill empty fields from the page's schema.org ``JobPosting`` block.

    See ``SiteConfig.detail_json_ld_fill``. Only gaps are filled, so a CSS
    selector or label that produced a value always wins.
    """
    posting = json_ld_job_posting(html)
    if not posting:
        return values, {}
    for field, path in _JSON_LD_FIELDS.items():
        current = values.get(field)
        if current and not (field == "company" and current == "Unknown employer"):
            continue
        found = _json_ld_value(posting, path)
        if not found and field == "company":
            # schema.org allows ``hiringOrganization`` to be a bare string
            # ("ROYAL WINGS HOTEL") as well as an Organization object
            # (``{"name": "..."}``). The configured two-segment path only
            # resolves the object form, so the string form is read directly
            # rather than leaving the employer as "Unknown employer".
            found = _json_ld_value(posting, ("hiringOrganization",))
        if found:
            values[field] = found

    # Location fallback if addressLocality was empty
    if not values.get("location"):
        loc = _extract_json_ld_location(posting)
        if loc:
            values["location"] = loc

    # Salary extraction
    salary_facts: dict[str, float | str] = {}
    sal_text, sal_facts = _extract_json_ld_salary(posting)
    if not values.get("salary") and sal_text:
        values["salary"] = sal_text
    salary_facts.update(sal_facts)

    return values, salary_facts


def _fill_missing_facts(
    html: str,
    soup: BeautifulSoup,
    site_config: SiteConfig,
    values: dict[str, str | None],
) -> tuple[dict[str, str | None], dict[str, float | str]]:
    """Apply every optional fact source: label rows, then a JSON-LD gap-fill."""
    values = _fill_from_labels(soup, site_config.detail_label_map, values)
    salary_facts: dict[str, float | str] = {}
    if site_config.detail_json_ld_fill:
        values, salary_facts = _fill_from_json_ld(html, values)
    return values, salary_facts


def _salary_number(value: Any) -> float | None:
    """A salary token as a number, honouring thousands-grouped integers.

    Many boards print amounts as ``$610.001`` / ``1.210.001 €``: dot is the
    thousands separator there, not a decimal point. ``float("610.001")`` would
    quietly turn a 610,001 CLP monthly wage into 610.001, so a token that is
    exactly ``\\d{1,3}(.\\d{3})+`` is collapsed to its digits first. US boards
    use a comma the same way (``$78,000.00``), which ``float`` also rejects, so
    a comma-grouped token keeps a genuine decimal tail. Anything else
    (``850.50``, ``1,5``) is left to the normal numeric path.
    """
    if isinstance(value, str):
        token = value.strip()
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", token):
            value = token.replace(".", "")
        elif re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", token):
            value = token.replace(",", "")
    return _as_number(value)


def _salary_from_text(pattern: str, text: str | None) -> dict[str, float | str]:
    """Salary bounds read out of mapped salary text (``salary_text_regex``).

    The framework hands the parser text, so a board that prints "800 - 850
    EUR/luna" in one field has no number anywhere. The site config supplies a
    regex whose named groups (``min``, ``max``, ``currency``, ``unit``) tell
    the parser which part is which.
    """
    if not pattern or not text:
        return {}
    try:
        match = re.search(pattern, text)
    except re.error as exc:
        logger.warning("html_scraper salary_text_regex did not compile: {}", exc)
        return {}
    if not match:
        return {}
    groups = match.groupdict()
    minimum = _salary_number(groups.get("min"))
    maximum = _salary_number(groups.get("max"))
    if minimum is None:
        minimum = maximum
    if maximum is None:
        maximum = minimum
    if minimum is None or maximum is None:
        return {}
    if minimum > maximum:
        minimum, maximum = maximum, minimum

    facts: dict[str, float | str] = {"salary_min": minimum, "salary_max": maximum}
    currency = str(groups.get("currency") or "").strip().upper()
    if currency and re.fullmatch(r"[A-Z]{3}", currency):
        facts["salary_currency"] = currency
    unit = str(groups.get("unit") or "").strip().upper()
    if unit:
        facts["salary_unit_text"] = unit
    return facts


def _structured_salary(soup: BeautifulSoup) -> dict[str, float | str]:
    """The ``data-salary-*`` facts a JSON mapping left on the salary node.

    ``baseSalary`` in a schema.org posting is a currency, a unit and a
    min/max (or single) value. :func:`mapped_json_html` renders it as text and
    keeps the numbers in attributes, because the cleaner stores a salary only
    when it has bounds -- otherwise a disclosed hourly rate is reported as
    "not disclosed" and the analytics lose it.
    """
    node = soup.select_one("#salary")
    if node is None:
        return {}
    facts: dict[str, float | str] = {}
    for name in ("min", "max"):
        number = _as_number(node.get(f"data-salary-{name}"))
        if number is not None:
            facts[f"salary_{name}"] = number
    currency = str(node.get("data-salary-currency") or "").strip().upper()
    if re.fullmatch(r"[A-Z]{3}", currency):
        facts["salary_currency"] = currency
    unit = str(node.get("data-salary-unit") or "").strip()
    if unit:
        facts["salary_unit_text"] = unit
    return facts


def _as_number(value: Any) -> float | None:
    """A rendered attribute as a finite float, or ``None``."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _resolve_description(soup: BeautifulSoup, site_config: SiteConfig, html: str = "") -> str | None:
    """The ad body: selector, then a configured label, then a page-wide guess.

    A few boards (Slovakia's ÚPSVaR) print the ad body beside a visible
    "Náplň práce" label in a <dt>/<dd> row with no addressable class. A
    configured description label wins over the generic fallback, which would
    otherwise return the whole page for a short but complete ad body. When the
    label is configured but this ad carries no value for it, the fallback is
    skipped too: the page text would be navigation, not a body.
    """
    description = _extract_field(soup, site_config.selectors.description)
    description_label = site_config.detail_label_map.get("description", "")
    label_description = _label_value(soup, description_label)
    if label_description:
        return label_description
    if not description_label and (not description or len(description) < 200):
        if html:
            posting = json_ld_job_posting(html)
            if posting and posting.get("description"):
                desc_ld = posting.get("description")
                if isinstance(desc_ld, str) and len(desc_ld.strip()) >= 50:
                    return desc_ld.strip()
        return _fallback_description(soup) or description
    return description


def parse_detail(
    source_code: str,
    site_config: SiteConfig,
    html: str,
    *,
    url: str | None = None,
    job_id: str | None = None,
    title_hint: str | None = None,
    listing_page: int | None = None,
) -> RawHtmlScraperJob:
    """Parse one HTML detail page using CSS selectors from site config."""
    soup = BeautifulSoup(html or "", "html.parser")
    sel = site_config.selectors

    # The body is read before the title because a board whose ads may omit the
    # title can name the posting from its opening sentence instead.
    description = _resolve_description(soup, site_config, html=html)

    title, title_source = _resolve_title(
        soup,
        sel.job_title,
        url,
        title_hint,
        source_code,
        site_host=urlparse(site_config.base_url).netloc if site_config.base_url else "",
        priority=site_config.title_priority,
        strip_selector=site_config.title_strip_selector,
        description=description if site_config.title_from_description else None,
    )

    company_name = _extract_field(soup, sel.company) or "Unknown employer"
    location = _extract_field(soup, sel.location)
    employment_type = _extract_field(soup, sel.employment_type) if sel.employment_type else None
    salary = _extract_field(soup, sel.salary) if sel.salary else None
    posted_date_text = _extract_field(soup, sel.posted_date) if sel.posted_date else None
    # A JSON-mapped detail renders these into ``#salary`` / ``#posted_date``
    # (see ``mapped_json_html``); fall back to those nodes so a map-driven board
    # (Workday, Ashby, Recruiterbox, ...) actually reads its date and pay text
    # instead of silently storing the scrape date.
    salary = salary or _extract_field(soup, "#salary")
    posted_date_text = posted_date_text or _extract_field(soup, "#posted_date")
    # A JSON-mapped detail renders the mapped deadline into ``#closing_date``
    # (see ``mapped_json_html``); a plain HTML board simply has no such node.
    closing_date_text = _extract_field(soup, "#closing_date")
    education_level = _extract_field(soup, sel.education_level) if sel.education_level else None
    experience_level = _extract_field(soup, sel.experience_level) if sel.experience_level else None
    remote_work_type = _extract_field(soup, sel.remote_work_type) if sel.remote_work_type else None
    job_category = _extract_field(soup, sel.job_category) if sel.job_category else None

    # Label/value rows (see ``detail_label_map``), for boards whose facts sit
    # beside a visible label rather than under a stable class name; and, where
    # configured, a schema.org ``JobPosting`` block that names fields the
    # markup leaves unlabelled (see ``detail_json_ld_fill``).
    values, json_ld_salary_facts = _fill_missing_facts(
        html,
        soup,
        site_config,
        {
            "company": company_name,
            "location": location,
            "employment_type": employment_type,
            "salary": salary,
            "posted_date": posted_date_text,
            "closing_date": closing_date_text,
            "education_level": education_level,
            "experience_level": experience_level,
            "remote_work_type": remote_work_type,
            "job_category": job_category,
        },
    )
    company_name = values["company"] or company_name
    location = values["location"]
    employment_type = values["employment_type"]
    salary = values["salary"]
    posted_date_text = values["posted_date"]
    closing_date_text = values.get("closing_date")
    education_level = values["education_level"]
    experience_level = values["experience_level"]
    remote_work_type = values["remote_work_type"]
    job_category = values["job_category"]

    # A structured salary (schema.org ``baseSalary``) survives as attributes on
    # the node the JSON mapping rendered, so the number is not lost to text.
    # A board that prints pay as one string ("800 - 850 EUR/luna") publishes no
    # numeric field; a configured regex recovers the bounds from that text.
    salary_facts = {
        **_salary_from_text(site_config.salary_text_regex, salary),
        **_structured_salary(soup),
        **json_ld_salary_facts,
    }

    if posted_date_text and site_config.posted_date_regex:
        match = re.search(site_config.posted_date_regex, posted_date_text)
        posted_date_text = match.group(0) if match else posted_date_text
    posted_date = _parse_date(posted_date_text)
    closing_date = _parse_date(closing_date_text) if closing_date_text else None

    # Extract skills as a list
    skills: list[str] = []
    if sel.skills:
        skill_elems = soup.select(sel.skills)
        skills = [_extract_text(el) or "" for el in skill_elems if _extract_text(el)]

    # Extract job ID
    if job_id:
        source_job_id = job_id
    elif site_config.id_url_regex and url:
        match = re.search(site_config.id_url_regex.strip(), url)
        source_job_id = match.group(1) if match else url.rsplit("/", 1)[-1].split("?")[0].split("#")[0]
    else:
        source_job_id = url.rsplit("/", 1)[-1] if url else ""
        if source_job_id and "/" in source_job_id:
            source_job_id = source_job_id.split("/")[-1]
        # Clean up: remove file extensions, query strings
        source_job_id = source_job_id.split("?")[0].split("#")[0]
        if not source_job_id:
            source_job_id = url or ""

    raw_payload: dict[str, Any] = {
        "selectors_used": {
            "job_title": sel.job_title,
            "company": sel.company,
            "location": sel.location,
            "description": sel.description,
            "posted_date": sel.posted_date,
            "salary": sel.salary,
            "skills": sel.skills,
        },
        "page_bytes": len(html or ""),
        "url": url,
        "skills": skills,
        "title_source": title_source,
    }
    if salary:
        raw_payload["salary_raw"] = salary
    if posted_date_text:
        # The publisher's original date string, before _parse_date. Provenance
        # for core.jobs.raw_posting_date_text (CHG-002 / Batch A).
        raw_payload["posted_date_raw"] = posted_date_text
    if salary_facts:
        raw_payload["salary_raw_structured"] = salary_facts
        raw_payload.update(salary_facts)

    return RawHtmlScraperJob(
        source_job_id=source_job_id,
        title=title.strip(),
        company_name=company_name.strip(),
        description=description,
        location=location,
        country=site_config.country,
        employment_type=employment_type,
        education_level=education_level,
        experience_level=experience_level,
        remote_work_type=remote_work_type,
        job_category=job_category,
        posted_date=posted_date,
        closing_date=closing_date,
        url=url,
        listing_page=listing_page,
        raw=raw_payload,
    )


class HtmlScraperParser:
    """Turns HTML-scraped records into models using site config."""

    def __init__(self, site_config: SiteConfig, source_code: str):
        self._site_config = site_config
        self._source_code = source_code

    def parse(
        self,
        job_id: str,
        html: str | None = None,
        url: str | None = None,
        listing_page: int | None = None,
        title_hint: str | None = None,
    ) -> RawHtmlScraperJob:
        if not html:
            raise HtmlScraperParseError(f"{self._source_code} posting {job_id} has no HTML.")
        return parse_detail(
            self._source_code,
            self._site_config,
            html,
            url=url,
            job_id=job_id,
            listing_page=listing_page,
            title_hint=title_hint,
        )

    def parse_many(self, records: list[dict]) -> tuple[list[RawHtmlScraperJob], list[str]]:
        parsed: list[RawHtmlScraperJob] = []
        issues: list[str] = []
        for record in records:
            try:
                parsed.append(
                    self.parse(
                        str(record.get("job_id") or ""),
                        record.get("html"),
                        url=record.get("url"),
                        listing_page=record.get("listing_page"),
                        title_hint=record.get("title_hint"),
                    )
                )
            except HtmlScraperParseError as exc:
                issues.append(str(exc))
        if issues:
            logger.warning(
                "dropped {} of {} html_scraper records that failed to parse",
                len(issues),
                len(records),
            )
        return parsed, issues
