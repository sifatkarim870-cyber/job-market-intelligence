"""JSON, XML, zlib, and salary-mapping helpers for the generic HTML scraper."""

from __future__ import annotations

import json
import re
import zlib
from html import escape, unescape
from typing import Any
from xml.etree import ElementTree

from loguru import logger

from .config import SiteConfig


def dotted(value: Any, path: str) -> Any:
    """Walk a dotted ``a.b.c`` path through nested dicts.

    A segment ending in ``[]`` maps the rest of the path over a list, so
    ``components[].text`` returns the text of every component.
    """
    keys = [key.strip() for key in path.split(".") if key.strip()]
    return walk_dotted(value, keys)


def walk_dotted(node: Any, keys: list[str]) -> Any:
    """Walk ``keys`` through nested dicts and lists (supporting ``[]`` fan-out)."""
    if not keys:
        return node
    key, rest = keys[0], keys[1:]
    if key.endswith("[]"):
        key = key[:-2]
        if key:
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        if node is None:
            return None
        if not isinstance(node, list):
            node = [node]
        values = [walk_dotted(item, rest) for item in node]
        return [value for value in values if value not in (None, "")]
    if not isinstance(node, dict):
        return None
    return walk_dotted(node.get(key), rest)


def mapped_json_html(site_config: SiteConfig, payload: Any, url: str, listing: dict | None = None) -> str:
    """Render mapped JSON fields into the minimal HTML the parser expects."""
    mapping = site_config.detail_json_map
    if not mapping:
        return ""

    def text_of(value: str | list[str]) -> str:
        paths = value if isinstance(value, list) else [value]
        parts: list[str] = []
        for path in paths:
            found = _mapped_value(payload, path, listing)
            if isinstance(found, list):
                parts.extend(str(item) for item in found if item not in (None, ""))
            elif found not in (None, ""):
                parts.append(str(found))
        return "\n".join(parts)

    def location_of(value: str | list[str]) -> str:
        parts = [part.strip() for part in text_of(value).split("\n") if part.strip()]
        return ", ".join(parts)

    def plain(value: str | list[str]) -> str:
        return escape(unescape(text_of(value)))

    title = plain(mapping.get("title", ""))
    company = plain(mapping.get("company", ""))
    if not company.strip():
        company = escape(unescape(site_config.detail_company_constant.strip()))
    location = escape(unescape(location_of(mapping.get("location", ""))))
    employment_type = plain(mapping.get("employment_type", ""))
    description = text_of(mapping.get("description", ""))
    if site_config.detail_html_unescape:
        description = unescape(description)
    posted_date = plain(mapping.get("posted_date", ""))
    closing_date = plain(mapping.get("closing_date", ""))
    salary = plain(mapping.get("salary", ""))
    salary_attrs, salary_text = _structured_salary_html(site_config, payload, listing)
    if not salary:
        salary = salary_text
    return (
        "<html><body>"
        f"<h1>{title}</h1>"
        f"<div id='company'>{company}</div>"
        f"<div id='location'>{location}</div>"
        f"<div id='employment_type'>{employment_type}</div>"
        f"<div id='description'>{description}</div>"
        f"<div id='posted_date'>{posted_date}</div>"
        f"<div id='closing_date'>{closing_date}</div>"
        f"<div id='salary'{salary_attrs}>{salary}</div>"
        f"<a href='{escape(url)}'>apply</a>"
        "</body></html>"
    )


def _structured_salary_html(site_config: SiteConfig, payload: Any, listing: dict | None) -> tuple[str, str]:
    """Render a mapped ``baseSalary`` as node attributes plus readable text."""
    mapping = site_config.detail_json_salary
    if not mapping:
        return "", ""
    band = _salary_band(mapping, payload, listing)
    if band is None:
        return "", ""
    currency, unit, minimum, maximum = band

    attributes = []
    if currency:
        attributes.append(("data-salary-currency", currency))
    attributes.append(("data-salary-min", f"{minimum:g}"))
    attributes.append(("data-salary-max", f"{maximum:g}"))
    if unit:
        attributes.append(("data-salary-unit", unit))
    rendered = "".join(f" {name}='{escape(value)}'" for name, value in attributes)

    band_text = f"{minimum:g}" if minimum == maximum else f"{minimum:g} - {maximum:g}"
    text = " ".join(part for part in (currency, band_text, unit) if part)
    return rendered, escape(text)


def _salary_band(mapping: dict[str, str], payload: Any, listing: dict | None) -> tuple[str, str, float, float] | None:
    """Resolve a mapped salary to ``(currency, unit, min, max)``."""

    def part(name: str) -> str:
        path = mapping.get(name, "")
        if not path.strip():
            return ""
        return _string_of(_mapped_value(payload, path, listing))

    def number(name: str) -> float | None:
        return _as_number(_mapped_value(payload, mapping.get(name, ""), listing))

    minimum = number("min")
    maximum = number("max")
    if minimum is None and maximum is None:
        minimum = maximum = number("value")
    if minimum is None or maximum is None:
        return None
    if minimum > maximum:
        minimum, maximum = maximum, minimum
    return part("currency"), part("unit"), minimum, maximum


def _string_of(value: Any) -> str:
    """One resolved value as text; a list is flattened, as the mapper does."""
    if isinstance(value, list):
        return ", ".join(str(item) for item in value if item not in (None, ""))
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value in (None, "") else str(value)


def _as_number(value: Any) -> float | None:
    """A payload value as a finite float, or ``None`` when it is not one."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _mapped_value(payload: Any, path: str, listing: dict | None) -> Any:
    """Resolve a ``detail_json_map`` path, allowing ``listing.`` fields."""
    if not path.strip():
        return None
    if "{" in path and "}" in path:
        return _fill_json_template(payload, path, listing)
    if path.startswith("listing.") and listing is not None:
        return dotted(listing, path[len("listing.") :])
    return dotted(payload, path)


def _fill_json_template(payload: Any, template: str, listing: dict | None) -> str:
    """Render ``{dotted.path}`` placeholders against a JSON payload."""

    def resolve(path: str) -> str:
        if not path.strip():
            return ""
        if path.startswith("listing."):
            found = dotted(listing or {}, path[len("listing.") :])
        else:
            found = dotted(payload, path)
        if isinstance(found, list):
            return ", ".join(str(item) for item in found if item not in (None, ""))
        if isinstance(found, float) and found.is_integer():
            return str(int(found))
        return "" if found in (None, "") else str(found)

    resolved: list[str] = []

    def substitute(match: re.Match[str]) -> str:
        value = resolve(match.group(1).strip())
        resolved.append(value)
        return value

    rendered = re.sub(r"\{([^{}]+)\}", substitute, template)
    if resolved and not any(resolved):
        return ""
    return rendered


def _discovery_key(job: dict) -> str:
    """Identity key used to deduplicate discovered records."""
    job_id = job.get("id")
    if job_id not in (None, ""):
        return f"id:{job_id}"
    return f"url:{job.get('url', '')}"


def _xml_local_name(tag: str) -> str:
    """The tag name without any ``{namespace}`` prefix."""
    return tag.rsplit("}", 1)[-1]


def _xml_element_value(element: Any) -> Any:
    """Convert one XML element to text, a dict, or a list of either."""
    children = list(element)
    if not children:
        return (element.text or "").strip()
    obj: dict[str, Any] = {}
    for child in children:
        key = _xml_local_name(child.tag)
        value = _xml_element_value(child)
        if key in obj:
            if not isinstance(obj[key], list):
                obj[key] = [obj[key]]
            obj[key].append(value)
        else:
            obj[key] = value
    return obj


def _xml_to_obj(text: str) -> Any:
    """Parse an XML listing feed into nested dicts and lists."""
    root = ElementTree.fromstring(text.strip())
    return {_xml_local_name(root.tag): _xml_element_value(root)}


def _inflate_indexed_zlib(payload: Any) -> Any:
    """Decode a ``{"_data_": {"0": 120, "1": 156, ...}}`` zlib envelope."""
    if not isinstance(payload, dict) or set(payload) != {"_data_"}:
        return payload
    data = payload["_data_"]
    if not isinstance(data, dict) or not data:
        return payload
    try:
        raw = bytes(int(data[str(index)]) for index in range(len(data)))
    except (KeyError, TypeError, ValueError):
        return payload
    try:
        return json.loads(zlib.decompress(raw))
    except (zlib.error, json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("html_scraper: _data_ envelope did not inflate to JSON")
        return payload
