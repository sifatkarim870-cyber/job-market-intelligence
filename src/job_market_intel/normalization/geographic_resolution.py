"""Geographic location resolution (Step 28).

Where this fits: the design doc's ``ref.locations`` -- "the table jobs
actually reference; represents a *resolved posting location*, which may
be a real city, 'Remote — Country X,' 'Remote — Global,' or 'Hybrid —
City X.'" Confirmed against the real codebase before writing a line of
this: ``ref.locations`` existed in the schema from day one but nothing
ever wrote to it, and ``core.jobs.location_id`` /
``core.jobs.remote_work_type_id`` have been NULL on every job ever
ingested. This module is the first thing that writes to it.

Why this runs INLINE from ``db.job_repository.save_cleaned_job``, not as
a deferred batch job (unlike Step 25's ``company_resolution.py`` / Step
26's ``skill_extraction.py``) -- a real, confirmed-not-assumed
architectural constraint, not a style preference chosen up front:
``CleanedJob.location_cleaned`` is NEVER itself persisted anywhere in the
schema. Confirmed by reading ``db.job_repository.py`` directly --
``location_cleaned`` is used only as one input to
``compute_job_content_hash`` and is then discarded; no column on
``core.jobs`` or anywhere else stores the raw string. A batch job
scanning already-persisted ``core.jobs`` rows for ones needing location
resolution would therefore have nothing left to resolve them WITH -- the
one point in the entire pipeline where the raw string still exists is
inside ``save_cleaned_job`` itself, while the ``CleanedJob`` is still in
memory. (The original Step 28 proposal assumed a batch-job architecture
mirroring company resolution before this was checked against the real
code -- flagged and corrected here rather than silently building the
wrong thing.)

What this deliberately is NOT:
    - NOT fuzzy matching. Per the confirmed design decision, matching is
      exact (case-insensitive) against ``ref.cities``/``ref.regions``/
      ``ref.countries`` plus a small curated country-name/abbreviation
      map (``_COUNTRY_NAME_ALIASES``) -- country/region names have far
      less spelling variance than company names, and an explicit alias
      map is auditable in a way a similarity threshold isn't. Revisit
      with ``pg_trgm`` (as ``company_resolution.py`` does) only if real
      ``match_method='fallback_unmatched'`` volume in
      ``core.location_aliases`` shows exact matching is missing a lot.
    - NOT auto-widening ``ref.cities``/``ref.regions``/``ref.countries``.
      This module never inserts a new reference-data row into those three
      tables -- only into ``ref.locations`` (the resolved-combo dimension
      table) and ``core.location_aliases`` (the cache/audit table). If the
      curated seed set doesn't cover a real string, it falls back to
      ``remote_global`` (see ``resolve_location_text``'s docstring) rather
      than fabricating a new city/country.

Matching strategy
------------------
A raw string is split on ``;`` into segments (only We Work Remotely's
cleaner currently produces multi-segment strings -- confirmed in
``cleaning/weworkremotely_cleaner.py``, which concatenates up to three raw
signals this way; RemoteOK and Remotive never contain ``;``, so the split
is a no-op single-element list for those sources). Each segment has a
leading remote/hybrid/on-site qualifier stripped (e.g. ``"Remote - US"`` ->
``"US"``), then is matched, in order, against a seeded city name, a seeded
region name, and finally a seeded country name/ISO code (via the alias
map). The MOST SPECIFIC match across all segments wins (city > region >
country > explicit global assertion > unmatched) -- confirmed design
decision for handling We Work Remotely's multi-signal strings without
silently discarding a real match that happens to be listed first but is
least specific (e.g. ``"Anywhere in the World; France; Berlin"`` resolves
to Berlin, a real city match, not "anywhere").

"City, ST"/"City, Country" comma fallback (added once Indeed was the first
source to actually exercise this gap): confirmed against a real capture
that Indeed's location strings are shaped like ``"San Francisco, CA"``,
``"Hybrid work in San Francisco, CA"``, and
``"San Francisco, CA 94105 ( Financial District/South Beach area )"`` --
none of which ever exactly matched a bare seeded city name, so nearly every
Indeed job was silently landing in the ``fallback_unmatched`` bucket
described below. A trailing parenthetical (neighborhood/area detail) and a
trailing US ZIP code are now stripped before matching, and if the whole
segment still doesn't match anything, it's additionally split on the
FIRST comma into a city part and a state/country part -- the city part is
tried against ``ref.cities`` alone (curated seed set is small enough that
dropping the state suffix rarely introduces new ambiguity in practice),
falling back to the state part (converted from a US two-letter
abbreviation via ``_US_STATE_ABBREVIATIONS`` where applicable) against
``ref.regions``, then ``ref.countries``. This fallback only ever runs
after the unmodified segment has already failed every match above, so it
cannot change resolution for any string that already worked (RemoteOK/
Remotive/WWR's existing fixtures are unaffected). Known, accepted gap:
if the city part alone is ambiguous (matches 2+ seeded cities), the
region/country fallback still resolves at that coarser level rather than
using the state to disambiguate the specific city -- not implemented here
since none of the three live sources' real data has hit this case yet;
revisit if real ``core.location_aliases`` volume shows it matters.

Known, accepted limitation of "most specific wins" as a tie-break: it
assumes later/more-specific segments REFINE earlier ones, which holds for
the common case (a country plus one of its own cities/states) but not for
a segment list describing unrelated ALTERNATIVES in different countries
(e.g. ``"Argentina; Texas"``, meaning "open to Argentina OR US/Texas
candidates," not "Texas within Argentina"). A ref.regions (state/province)
match currently outranks a ref.countries match regardless of which
country each belongs to, so a string like that resolves to the region
match (Texas) even though the two segments describe unrelated options,
not a refinement. Not fixed here -- doing so correctly would require
detecting whether a region and a country segment share the same country,
which isn't needed by any of the three live sources' actual fixture data
(see cleaning/weworkremotely_cleaner.py's tests) and would add real
complexity for a case not yet observed in practice. Revisit if real
``core.location_aliases`` data shows this cross-country-alternatives
pattern is common enough to matter.

Global vs. unmatched fallback -- kept distinguishable (confirmed design
decision): a segment that explicitly says "Worldwide"/"Anywhere"/etc. gets
``is_global_remote=True`` and ``match_method='global_assertion'``. A raw
string where NOTHING matched anything (no city/region/country, no global
keyword either) ALSO resolves to ``remote_global`` -- the curated
~90-city/55-country seed set cannot cover every free-text location a
global remote-jobs feed will produce, and leaving ``location_id`` NULL
forever would defeat the point of this step -- but with
``is_global_remote=False`` and ``match_method='fallback_unmatched'``, so a
query can distinguish "this job asserted it's open worldwide" from "we
simply couldn't parse this one" without any schema change.

Deduplication of resolved locations (confirmed Postgres behavior, not an
assumption -- see ``get_or_create_location``'s docstring): PostgreSQL
treats NULL as DISTINCT from NULL in a UNIQUE constraint by default, so
the schema's ``UNIQUE (city_id, region_id, country_id,
remote_work_type_id)`` on ``ref.locations`` does NOT, by itself, stop two
separate INSERTs of ``(NULL, NULL, NULL, remote_global)`` from both
succeeding -- and given the seed coverage gaps, most resolved locations
WILL have all three NULL. ``get_or_create_location`` therefore looks up
existing rows with ``IS NOT DISTINCT FROM`` rather than ``=``, so
``ref.locations`` correctly collapses onto one reusable "unresolved
global remote" dimension row instead of accumulating a duplicate per
distinct unmatched raw string.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


class _MatchLevel(Enum):
    """Specificity ordering used to pick the best match across a
    multi-segment raw string's segments -- higher value wins.
    """

    UNMATCHED = -1
    GLOBAL = 0
    COUNTRY = 1
    REGION = 2
    CITY = 3


@dataclass(frozen=True)
class _SegmentMatch:
    level: _MatchLevel
    city_id: int | None = None
    region_id: int | None = None
    country_id: int | None = None


@dataclass(frozen=True)
class ResolvedLocation:
    """The outcome of resolving one raw location string: what to write to
    (or look up in) ``ref.locations``, plus ``match_method`` for
    ``core.location_aliases``'s audit trail.
    """

    city_id: int | None
    region_id: int | None
    country_id: int | None
    remote_work_type_code: str
    is_global_remote: bool
    match_method: str


#: Common free-text variants mapped onto the exact ref.countries.country_name
#: value seeded by seed/countries.py -- confirmed against the real seed list
#: (53 rows across every populated continent) before writing this, not
#: guessed. Keys are lowercased; matched against an already-lowercased,
#: prefix-stripped segment. Deliberately a narrow, common-sense list (not
#: exhaustive of every possible colloquial country reference); extend it if
#: real core.location_aliases match_method='fallback_unmatched' volume
#: surfaces another recurring pattern.
_COUNTRY_NAME_ALIASES: dict[str, str] = {
    "usa": "United States",
    "u.s.a.": "United States",
    "u.s.": "United States",
    "us": "United States",
    "america": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom",
    "u.k.": "United Kingdom",
    "britain": "United Kingdom",
    "great britain": "United Kingdom",
    "england": "United Kingdom",
    "uae": "United Arab Emirates",
    "holland": "Netherlands",
    "czech republic": "Czechia",
    "korea": "South Korea",
    "south-korea": "South Korea",
}

#: Segments matching one of these (after prefix-stripping and lowering) are
#: treated as an explicit, unambiguous "no narrower claim than fully
#: remote" assertion -- NOT the same as the UNMATCHED fallback; see the
#: module docstring's "Global vs. unmatched fallback" section.
_GLOBAL_ASSERTION_PHRASES: frozenset[str] = frozenset(
    {
        "worldwide",
        "anywhere",
        "anywhere in the world",
        "global",
        "globally",
        "international",
        "world",
    }
)

#: Strips a leading remote/hybrid/on-site qualifier and its trailing
#: separator (space, hyphen, colon, comma) from a segment before matching,
#: e.g. "Remote - US" -> "US", "Remote, Worldwide" -> "Worldwide". Also
#: strips an optional " work" and/or " in" immediately after the keyword
#: (e.g. "Hybrid work in Austin, TX" -> "Austin, TX") -- confirmed against
#: a real Indeed capture as an actual phrasing Indeed uses, which the
#: original regex (matching only RemoteOK/Remotive/WWR fixtures) didn't
#: anticipate. Not exhaustive of every possible phrasing a future source
#: might use.
_REMOTE_PREFIX_RE = re.compile(
    r"^(?:remote|hybrid|on[\s-]?site)\b(?:\s+work)?(?:\s+in)?[\s\-,:]*", re.IGNORECASE
)

#: Strips a parenthetical neighborhood/area detail, e.g. "San Francisco,
#: CA ( Financial District/South Beach area )" -> "San Francisco, CA ".
#: Confirmed against a real Indeed capture -- this shape never appeared in
#: any of the three original sources' fixtures.
_PARENTHETICAL_RE = re.compile(r"\([^)]*\)")

#: Strips a trailing US ZIP or ZIP+4 code, e.g. "San Francisco, CA 94105"
#: -> "San Francisco, CA". Applied after parenthetical stripping since a
#: real Indeed string puts the neighborhood detail after the ZIP.
_US_ZIP_SUFFIX_RE = re.compile(r"\b\d{5}(?:-\d{4})?\s*$")

#: Strips a leading county abbreviation, so "Co. Mayo" -> "Mayo".
#:
#: Needed by jobsireland.ie, which writes every address as
#: "<premises>, <town>, Co. <County>, <Eircode>". Measured on 600 cards:
#: all 26 counties appear, and without this the county segment normalizes to
#: "co. mayo", which matches no seeded region name. Stripping is preferred over
#: seeding the names as "Co. Mayo" so that BOTH "Co. Mayo" and "Mayo" resolve
#: -- the seed holds "Mayo".
#:
#: Gated on the token being exactly "co." followed by more text, so it cannot
#: eat a place genuinely named "Co." or a company suffix like "Limerick. Co".
_COUNTY_PREFIX_RE = re.compile(r"^co\.\s+", re.IGNORECASE)

#: Strips a trailing standalone number from a place name, so "Dublin 12"
#: -> "Dublin".
#:
#: jobsireland.ie writes Dublin addresses with the postal district attached:
#: "MOTHER MCAULEY CENTRE, Curlew Road, Drimnagh, Dublin 12, D12 C432" and
#: "Dublin 2". ref.cities holds "Dublin", so the bare name has to be retried.
#: Anchored on a single trailing number group so "Route 66" keeps its digits.
_TRAILING_NUMBER_RE = re.compile(r"\s+\d+\s*$")

#: Two-letter USPS state/territory abbreviations -> the full name as
#: seeded in ref.regions.region_name (seed/regions.py). Used only in the
#: comma-fallback path below, when a bare abbreviation like "CA" needs
#: converting to "California" before a region-name match can succeed --
#: never used to override an already-successful match.
_US_STATE_ABBREVIATIONS: dict[str, str] = {
    "al": "Alabama",
    "ak": "Alaska",
    "az": "Arizona",
    "ar": "Arkansas",
    "ca": "California",
    "co": "Colorado",
    "ct": "Connecticut",
    # NOTE: several of these keys are also subdivision codes in other
    # countries -- SC (Santa Catarina, Brazil), GA (Georgia the country),
    # LA (Liaoning, China), AL (Alabama vs Albania's "AL"), IN (Indiana vs
    # India), ME (Maine vs Montenegro), MD (Maryland vs Moldova). The gate in
    # _us_abbreviation_allowed below is what keeps that from mattering.
    "de": "Delaware",
    "fl": "Florida",
    "ga": "Georgia",
    "hi": "Hawaii",
    "id": "Idaho",
    "il": "Illinois",
    "in": "Indiana",
    "ia": "Iowa",
    "ks": "Kansas",
    "ky": "Kentucky",
    "la": "Louisiana",
    "me": "Maine",
    "md": "Maryland",
    "ma": "Massachusetts",
    "mi": "Michigan",
    "mn": "Minnesota",
    "ms": "Mississippi",
    "mo": "Missouri",
    "mt": "Montana",
    "ne": "Nebraska",
    "nv": "Nevada",
    "nh": "New Hampshire",
    "nj": "New Jersey",
    "nm": "New Mexico",
    "ny": "New York",
    "nc": "North Carolina",
    "nd": "North Dakota",
    "oh": "Ohio",
    "ok": "Oklahoma",
    "or": "Oregon",
    "pa": "Pennsylvania",
    "ri": "Rhode Island",
    "sc": "South Carolina",
    "sd": "South Dakota",
    "tn": "Tennessee",
    "tx": "Texas",
    "ut": "Utah",
    "vt": "Vermont",
    "va": "Virginia",
    "wa": "Washington",
    "wv": "West Virginia",
    "wi": "Wisconsin",
    "wy": "Wyoming",
    "dc": "District of Columbia",
}


def _us_abbreviation_allowed(default_country_iso2: str | None) -> bool:
    """Whether a bare two-letter token may be expanded as a **US** state code.

    The bug this prevents
    ---------------------
    ``_US_STATE_ABBREVIATIONS`` was applied unconditionally, so *any* two-letter
    token anywhere in the corpus was expanded to a US state name before the
    region lookup. Measured 2026-10-18 on Vagas.com.br::

        raw_location_text                region_id=40   country='United States'
        'Governador Celso Ramos, SC'

    ``Governador Celso Ramos`` is a municipality in **Santa Catarina, Brazil**,
    and ``SC`` is its state code. The city matched nothing -- ``ref.cities``
    holds only 2 Brazilian cities (Sao Paulo, Rio de Janeiro) -- so the comma
    fallback reached the state part, expanded ``SC`` to ``South Carolina``, and
    matched ``region_id=40``. The row was filed under the United States.

    The gate
    --------
    The expansion is applied only when the source's declared home country is the
    US, or when it is unknown. An unknown country keeps the old behaviour on
    purpose: this module must not change what a source with no ``SOURCE_HOME_COUNTRY``
    entry resolves to, and being strict there could silently regress a US board
    that has not been registered yet.

    When the home country is a different country, the token is matched raw. An
    unrecognized abbreviation then simply fails to match, the caller falls through
    to UNMATCHED, and ``source_default_country`` assigns the board's own country --
    which is the honest answer for "Governador Celso Ramos, SC" and an
    improvement on asserting South Carolina.

    A genuinely-US posting on a non-US board is unaffected: ``"Philadelphia,
    Pennsylvania"`` resolves on the **city** part in the comma fallback, before
    the state part is ever consulted. Verified on live data: the one genuinely
    US Vagas.com.br posting still resolves to the US after this change.
    """
    if not default_country_iso2:
        return True  # unknown: preserve existing behaviour for unregistered sources
    return default_country_iso2.upper() == "US"


def _normalize_segment(segment: str) -> str:
    """Lowercases, strips a leading remote/hybrid/on-site qualifier, a leading
    ``Co.`` county abbreviation, a trailing parenthetical, and a trailing US
    ZIP code, and collapses whitespace. Pure text transform, no DB access --
    directly unit-testable without a session.
    """
    cleaned = _REMOTE_PREFIX_RE.sub("", segment.strip())
    cleaned = _PARENTHETICAL_RE.sub("", cleaned)
    cleaned = _US_ZIP_SUFFIX_RE.sub("", cleaned)
    cleaned = _COUNTY_PREFIX_RE.sub("", cleaned)
    return " ".join(cleaned.split()).lower()


def _city_name_candidates(normalized_segment: str) -> list[str]:
    """Place-name spellings to try against ``ref.cities``, most specific first.

    "Dublin 12" -> ["dublin 12", "dublin"]. jobsireland.ie appends the Dublin
    postal district to the city name ("Dublin 8", "Dublin 12", "Dublin 2"), and
    ``ref.cities`` holds "Dublin" -- so without the retry every Dublin posting
    on the board falls through to country-only.

    The full string is tried FIRST on purpose: if some source ever seeds a city
    genuinely called "Hamilton 2", the exact match still wins and this never
    silently rewrites it.
    """
    candidates = [normalized_segment]
    stripped = _TRAILING_NUMBER_RE.sub("", normalized_segment).strip()
    if stripped and stripped != normalized_segment:
        candidates.append(stripped)
    return candidates


def split_location_segments(raw_text: str) -> list[str]:
    """Splits a raw ``location_cleaned`` string on ``;`` into candidate
    segments, stripping whitespace and dropping empties.

    See the module docstring's "Matching strategy" section for why only
    We Work Remotely currently produces multi-segment strings.
    """
    return [seg.strip() for seg in raw_text.split(";") if seg.strip()]


def _match_city(
    session: Session, normalized_segment: str
) -> tuple[int, int | None, int | None] | None:
    """Exact, case-insensitive match against ``ref.cities.city_name``.

    Returns ``(city_id, region_id, country_id)`` for a single unambiguous
    match, or ``None`` if there's no match OR more than one seeded city
    shares this name -- ambiguity is treated conservatively as no match
    rather than guessing (falls through to region/country/global
    matching on the same segment).
    """
    rows = session.execute(
        text(
            "SELECT city_id, region_id, country_id FROM ref.cities WHERE lower(city_name) = :name"
        ),
        {"name": normalized_segment},
    ).all()
    if len(rows) == 1:
        return rows[0].city_id, rows[0].region_id, rows[0].country_id
    return None


def _match_region(session: Session, normalized_segment: str) -> tuple[int, int | None] | None:
    """Exact, case-insensitive match against ``ref.regions.region_name``.
    Same ambiguity handling as ``_match_city``.
    """
    rows = session.execute(
        text("SELECT region_id, country_id FROM ref.regions WHERE lower(region_name) = :name"),
        {"name": normalized_segment},
    ).all()
    if len(rows) == 1:
        return rows[0].region_id, rows[0].country_id
    return None


def _match_country(session: Session, normalized_segment: str) -> int | None:
    """Matches a segment against ``ref.countries``, in order: the curated
    alias map (``_COUNTRY_NAME_ALIASES``), then an exact case-insensitive
    match against ``country_name``, ``iso_code_2``, or ``iso_code_3``.
    """
    aliased_name = _COUNTRY_NAME_ALIASES.get(normalized_segment)
    row = session.execute(
        text(
            "SELECT country_id FROM ref.countries WHERE "
            "lower(country_name) = :name OR lower(iso_code_2) = :code OR lower(iso_code_3) = :code"
        ),
        {"name": (aliased_name or normalized_segment).lower(), "code": normalized_segment},
    ).scalar()
    return int(row) if row is not None else None


def _match_comma_fallback(
    session: Session,
    normalized: str,
    default_country_iso2: str | None = None,
) -> _SegmentMatch | None:
    """Retries a "City, ST"/"City, Country" shaped segment that failed to
    match as a whole: city part alone, then the state/country part alone.
    Returns None (never UNMATCHED) if this fallback also finds nothing,
    so the caller can fall through to its own UNMATCHED return -- kept
    the single source of truth for that rather than duplicating it here.
    Pulled out of _match_segment to keep that function's own branching
    within this project's mccabe complexity limit.

    ``default_country_iso2`` gates the US state-abbreviation expansion. See
    :func:`_us_abbreviation_allowed` for why that gate is necessary.
    """
    if "," not in normalized:
        return None

    city_part, _, rest_part = normalized.partition(",")
    # Both halves are re-normalized rather than used as they came out of
    # `normalized`. Idempotent, and necessary because the parts carry
    # transforms that only apply at the start of a string: "Galbally, Co.
    # Limerick" leaves the county half as "co. limerick", which matches no
    # seeded region name, so the row fell through to country-only even with all
    # 26 Irish counties seeded. See _COUNTY_PREFIX_RE.
    city_part = _normalize_segment(city_part)
    rest_part = _normalize_segment(rest_part)

    if city_part:
        for candidate in _city_name_candidates(city_part):
            city_match = _match_city(session, candidate)
            if city_match is not None:
                city_id, region_id, country_id = city_match
                return _SegmentMatch(
                    level=_MatchLevel.CITY,
                    city_id=city_id,
                    region_id=region_id,
                    country_id=country_id,
                )

    if rest_part:
        if _us_abbreviation_allowed(default_country_iso2):
            state_name = _US_STATE_ABBREVIATIONS.get(rest_part, rest_part)
        else:
            # Not a US source: "SC" is far more likely Santa Catarina than South
            # Carolina. Matching it on the raw token instead means an
            # unrecognized abbreviation simply fails here and the caller falls
            # through to the source's own country, which is the honest answer.
            state_name = rest_part
        region_match = _match_region(session, state_name.lower())
        if region_match is not None:
            region_id, country_id = region_match
            return _SegmentMatch(
                level=_MatchLevel.REGION, region_id=region_id, country_id=country_id
            )

        country_id = _match_country(session, rest_part)
        if country_id is not None:
            return _SegmentMatch(level=_MatchLevel.COUNTRY, country_id=country_id)

    return None


def _country_outranks_region(
    session: Session,
    normalized_segment: str,
    default_country_iso2: str | None,
) -> int | None:
    """A country_id to prefer over a same-named region, or None.

    ``Georgia`` is the only country name in the world that is also a US state
    name, and the region matcher fired first, so every posting whose location
    string was literally "Georgia" was attributed to the **United States**.
    Measured on 2026-10-19: 539 rows -- 537 from ``hrge``, a Georgian board,
    plus one each from ``builtin`` and ``greenhouse``.

    Resolution order matters here. ``_match_segment`` tries city, then region,
    then country, so the region always won. But a bare country name is a
    stronger signal than a region name: "Georgia" said on its own means the
    country.

    Gated on the source's home country exactly like
    :func:`_us_abbreviation_allowed`, and for the same reason: on a **US**
    board "Georgia" means the state essentially every time, and flipping it
    there would break 537 correct rows to fix 539 wrong ones.
    """
    if _us_abbreviation_allowed(default_country_iso2):
        return None
    return _match_country(session, normalized_segment)


def _match_segment(
    session: Session,
    segment: str,
    default_country_iso2: str | None = None,
) -> _SegmentMatch:
    """Resolves a single segment (one piece of a ``;``-split raw string)
    to its most specific match: city, then region, then country, then an
    explicit global assertion, then unmatched -- then, if nothing
    matched and the segment contains a comma, retries against just the
    city part and just the state/country part (see module docstring's
    "City, ST"/"City, Country" comma fallback section, and
    _match_comma_fallback above).

    ``default_country_iso2`` is threaded through to the comma fallback and to
    :func:`_country_outranks_region`, where it gates the US state-abbreviation
    expansion and the country-over-region preference. See
    :func:`_us_abbreviation_allowed` for why an unconditional expansion is
    wrong.
    """
    normalized = _normalize_segment(segment)
    if not normalized or normalized in _GLOBAL_ASSERTION_PHRASES:
        return _SegmentMatch(level=_MatchLevel.GLOBAL)

    city_match = None
    for candidate in _city_name_candidates(normalized):
        city_match = _match_city(session, candidate)
        if city_match is not None:
            break
    if city_match is not None:
        city_id, region_id, country_id = city_match
        return _SegmentMatch(
            level=_MatchLevel.CITY, city_id=city_id, region_id=region_id, country_id=country_id
        )

    country_first = _country_outranks_region(session, normalized, default_country_iso2)
    if country_first is not None:
        return _SegmentMatch(level=_MatchLevel.COUNTRY, country_id=country_first)

    region_match = _match_region(session, normalized)
    if region_match is not None:
        region_id, country_id = region_match
        return _SegmentMatch(level=_MatchLevel.REGION, region_id=region_id, country_id=country_id)

    country_id = _match_country(session, normalized)
    if country_id is not None:
        return _SegmentMatch(level=_MatchLevel.COUNTRY, country_id=country_id)

    fallback_match = _match_comma_fallback(session, normalized, default_country_iso2)
    if fallback_match is not None:
        return fallback_match

    return _SegmentMatch(level=_MatchLevel.UNMATCHED)


def resolve_location_text(
    session: Session,
    raw_text: str,
    *,
    default_country_iso2: str | None = None,
) -> ResolvedLocation:
    """Resolves a raw ``CleanedJob.location_cleaned`` string to a
    city/region/country + remote_work_type combination.

    ``default_country_iso2`` is the ISO 3166-1 alpha-2 code for a
    single-country job board (jobvision -> IR, jobinja -> IR, reed -> GB).
    It is used ONLY when no segment matches and the text does not assert a
    worldwide opening, in which case "this country's board told us nothing we
    could parse" beats "open to the whole world" -- the latter is a real
    claim about the job, not a statement about our parser.

    See the module docstring's "Matching strategy" and "Global vs.
    unmatched fallback" sections for the full rationale. Pure resolution
    logic against already-seeded reference data -- does not write
    anything; pair with ``get_or_create_location`` to persist the result.
    """
    segments = split_location_segments(raw_text) or [raw_text]

    matches = [_match_segment(session, seg, default_country_iso2) for seg in segments]
    best_match = max(matches, key=lambda m: m.level.value)

    if best_match.level == _MatchLevel.CITY:
        return ResolvedLocation(
            city_id=best_match.city_id,
            region_id=best_match.region_id,
            country_id=best_match.country_id,
            remote_work_type_code="remote_city",
            is_global_remote=False,
            match_method="city_exact",
        )
    if best_match.level == _MatchLevel.REGION:
        # NOT remote_work_type_code="remote_region" -- confirmed against
        # the real seed data (seed/remote_work_types.py) before writing
        # this: "remote_region" means a MULTI-COUNTRY bloc (its own
        # description: "Remote within a multi-country region (e.g. EU,
        # LATAM, APAC)"), which is a completely different concept from a
        # ref.regions row (a state/province WITHIN one country, e.g.
        # "Texas", "Ontario"). A state/province match is still
        # fundamentally a single-country restriction -- just a narrower
        # one than the whole country -- so it buckets under
        # "remote_country" here, the same as a country-only match. The
        # extra precision isn't lost: region_id/country_id are still set
        # on the ref.locations row itself, and match_method='region_exact'
        # still records that a region (not just a bare country) was
        # actually matched, for auditability.
        return ResolvedLocation(
            city_id=None,
            region_id=best_match.region_id,
            country_id=best_match.country_id,
            remote_work_type_code="remote_country",
            is_global_remote=False,
            match_method="region_exact",
        )
    if best_match.level == _MatchLevel.COUNTRY:
        return ResolvedLocation(
            city_id=None,
            region_id=None,
            country_id=best_match.country_id,
            remote_work_type_code="remote_country",
            is_global_remote=False,
            match_method="country_exact",
        )
    if best_match.level == _MatchLevel.GLOBAL:
        return ResolvedLocation(
            city_id=None,
            region_id=None,
            country_id=None,
            remote_work_type_code="remote_global",
            is_global_remote=True,
            match_method="global_assertion",
        )
    # Nothing matched and the posting carries no "worldwide" assertion either.
    # If the source is a single-country board, that country is a far better
    # answer than "remote global": jobvision's 390 aliases are all Persian city
    # names ("تهران, تهران", "کرج, البرز") that no English-only seed can match,
    # so 60,982 Iranian jobs were landing in the global-remote bucket purely
    # because the script is unreadable to it.
    if default_country_iso2:
        fallback_country_id = session.execute(
            text("SELECT country_id FROM ref.countries WHERE iso_code_2 = :iso"),
            {"iso": default_country_iso2.upper()},
        ).scalar()
        if fallback_country_id is not None:
            return ResolvedLocation(
                city_id=None,
                region_id=None,
                country_id=int(fallback_country_id),
                remote_work_type_code="remote_country",
                is_global_remote=False,
                match_method="source_default_country",
            )
    return ResolvedLocation(
        city_id=None,
        region_id=None,
        country_id=None,
        remote_work_type_code="remote_global",
        is_global_remote=False,
        match_method="fallback_unmatched",
    )


def _get_remote_work_type_id(session: Session, code: str) -> int:
    row = session.execute(
        text("SELECT remote_work_type_id FROM ref.remote_work_types WHERE code = :code"),
        {"code": code},
    ).scalar()
    if row is None:
        raise RuntimeError(
            f"ref.remote_work_types has no row with code={code!r} -- database not seeded "
            "as expected (see seed/remote_work_types.py)."
        )
    return int(row)


def get_or_create_location(
    session: Session,
    city_id: int | None,
    region_id: int | None,
    country_id: int | None,
    remote_work_type_id: int,
    raw_location_text: str,
    is_global_remote: bool,
) -> int:
    """Get-or-create a ``ref.locations`` row for this exact
    ``(city_id, region_id, country_id, remote_work_type_id)`` combination.

    IMPORTANT (confirmed Postgres behavior -- see module docstring's
    "Deduplication of resolved locations" section): looks up existing rows
    with ``IS NOT DISTINCT FROM`` rather than ``=`` specifically because
    the schema's UNIQUE constraint does not itself prevent duplicate rows
    when city_id/region_id/country_id are all NULL, which is the common
    case given current seed coverage. Skipping this and using plain ``=``
    would silently accumulate one duplicate ``ref.locations`` row per
    distinct unmatched raw string instead of collapsing them.

    Concurrent-insert safety
    -----------------------
    This is a check-then-insert, so two sessions can both find nothing and both
    insert. ``ref.locations`` carries ``uq_locations_combo UNIQUE (city_id,
    region_id, country_id, remote_work_type_id)``, so the loser gets an
    ``IntegrityError`` and its row is lost.

    This is not hypothetical. The first CI run of USAJOBS lost one row in
    twenty to it::

        failed to persist USAJOBS job 26-CB-13082116-DH: Transaction block
        failed and was rolled back: (psycopg.errors.UniqueViolation) duplicate
        key value violates unique constraint "locations_pkey"

    The per-row savepoint in the pipeline is what kept the other nineteen, but
    the failed row was simply gone -- silently, on every run, forever. It never
    reproduced locally because a single sequential writer cannot race itself.

    The fix is the canonical one: attempt the insert, and on IntegrityError
    roll back to a savepoint and re-read the row the winner just committed. A
    savepoint is required rather than a full rollback because the failure would
    otherwise poison the caller's enclosing transaction.
    """
    existing = session.execute(
        text(
            "SELECT location_id FROM ref.locations WHERE "
            "city_id IS NOT DISTINCT FROM :city_id AND "
            "region_id IS NOT DISTINCT FROM :region_id AND "
            "country_id IS NOT DISTINCT FROM :country_id AND "
            "remote_work_type_id = :remote_work_type_id"
        ),
        {
            "city_id": city_id,
            "region_id": region_id,
            "country_id": country_id,
            "remote_work_type_id": remote_work_type_id,
        },
    ).scalar()
    if existing is not None:
        return int(existing)

    params = {
        "city_id": city_id,
        "region_id": region_id,
        "country_id": country_id,
        "remote_work_type_id": remote_work_type_id,
        "raw_location_text": raw_location_text,
        "is_global_remote": is_global_remote,
    }
    insert_sql = text(
        "INSERT INTO ref.locations "
        "(city_id, region_id, country_id, remote_work_type_id, "
        "raw_location_text, is_global_remote) "
        "VALUES (:city_id, :region_id, :country_id, :remote_work_type_id, "
        ":raw_location_text, :is_global_remote) "
        "RETURNING location_id"
    )

    try:
        # A nested savepoint, not a bare INSERT: an IntegrityError inside a
        # transaction poisons it in PostgreSQL until the transaction ends. The
        # pipeline calls this from inside transaction(session) -- a savepoint per
        # job row -- so a full session.rollback() here would discard that job
        # row too and lose two rows instead of none. begin_nested() issues
        # ROLLBACK TO SAVEPOINT, leaving the caller's work intact.
        with session.begin_nested():
            new_id = session.execute(insert_sql, params).scalar()
    except IntegrityError:
        # Lost the race. The savepoint above has already been rolled back by its
        # context manager, so the enclosing transaction is still usable.
        logger.debug(
            "lost the insert race for ref.locations {}; re-reading the winner's row",
            (city_id, region_id, country_id, remote_work_type_id),
        )
        new_id = session.execute(
            text(
                "SELECT location_id FROM ref.locations WHERE "
                "city_id IS NOT DISTINCT FROM :city_id AND "
                "region_id IS NOT DISTINCT FROM :region_id AND "
                "country_id IS NOT DISTINCT FROM :country_id AND "
                "remote_work_type_id = :remote_work_type_id"
            ),
            {
                "city_id": city_id,
                "region_id": region_id,
                "country_id": country_id,
                "remote_work_type_id": remote_work_type_id,
            },
        ).scalar()
        if new_id is None:
            # The winner's row is already gone, or the failure was not the combo
            # constraint at all. Re-raise rather than inventing an id.
            raise

    if new_id is None:
        raise RuntimeError("Failed to insert ref.locations row.")
    return int(new_id)


#: ISO 3166-1 alpha-2 country for each SINGLE-COUNTRY job board. Used only as
#: a last resort, when a posting's location text matches nothing and does not
#: assert worldwide -- see resolve_location_text's docstring.
#:
#: Without this, a board that only lists jobs in one country still produces
#: "remote global" rows, because a national board's city names are often in a
#: script the seed cannot read (jobvision/jobinja are entirely Persian). That
#: is not a harmless default: is_global_remote=True is a factual claim that a
#: job is open to everyone, and 101,471 jobs carried it.
#:
#: Deliberately absent: glints (its sitemap walks many country families, so
#: there is no single home country) and every remote-first board
#: (remoteok, remotive, weworkremotely), where a genuine worldwide claim is
#: the correct answer.
#:
#: usajobs, jobbank and builtin are boards whose postings all sit in one
#: country, and were missing here until 2026-10-14/15 -- precisely the case this
#: map documents. Measured on live runs:
#:
#: * usajobs: 8/10 rows resolved a country from the text, 2/10 fell through to
#:   None. Those two are US federal postings whose location string was
#:   unparseable ("Multiple Locations").
#: * jobbank: every row's location reads "All of Canada", which names no region
#:   or city for the resolver to match, so all 40 had country_code NULL.
#: * builtin: US-only in practice -- every posting sampled carried
#:   ``applicantLocationRequirements: {"@type": "Country", "name": "USA"}`` --
#:   but 9 of 40 live rows landed on the collapsed global-remote row and lost
#:   their country, because their location text names a state without a city
#:   ("Texas, USA") or says "Anywhere in the World".
#:
#: wellfound is deliberately NOT here: its listings cover the US, UK, DE, FR,
#: NL, ES, IE and IN, and individual postings genuinely span countries.
#: careers24: South Africa only. Every posting measured carried
#:   ``jobLocation.address.addressCountry = "South Africa"``, so this is a fact
#:   about the board, not an assumption -- and without it the resolver would
#:   collapse any posting whose location text is province-only ("Gauteng") or
#:   absent onto the global-remote row and lose the country, which is how
#:   builtin lost 9 of 40 and usajobs/jobbank lost 42 between them.
SOURCE_HOME_COUNTRY: dict[str, str] = {
    "adem_lu": "LU",
    "ajira_tz": "TZ",
    "finn_no": "NO",
    "mojposao_hr": "HR",
    "vrabotuvanje_mk": "MK",
    "jobvision": "IR",
    "jobinja": "IR",
    "irantalent": "IR",
    "reed": "GB",
    "51job": "CN",
    "hrge": "GE",
    "myjob": "MU",
    "emploitic": "DZ",  # Algeria, not France -- the board is emploitic.com (DZ)
    "jobam": "AM",
    "jobmaster": "IL",
    "usajobs": "US",
    "jobbank": "CA",
    "builtin": "US",
    "careers24": "ZA",
    #: careerjunction: South Africa. addressCountry is the ISO code 'ZA'
    #:   on every posting measured, same as careers24.
    "careerjunction": "ZA",
    #: vagas_com_br: Brazil. addressCountry is the NAME 'Brasil', not the
    #:   ISO code, so the cleaner normalizes it and this is the fallback for
    #:   rows that carry no usable address at all.
    "vagas_com_br": "BR",
    #: angola_emprego: Angola. addressCountry is not consistently present
    #:   on the postings measured, so this is the fallback rather than a
    #:   read-back of something the payload always carries.
    "angola_emprego": "AO",
    #: jobinrwanda: Rwanda. The board publishes no location field at all,
    #:   so this is the only thing giving its rows a country.
    "jobinrwanda": "RW",
    #: jobwebghana: Ghana. addressCountry is absent on the postings measured,
    #:   so this is the fallback rather than a read-back.
    "jobwebghana": "GH",
    #: acbar_jobs: Afghanistan. Deliberately NOT derived from the board's
    #:   own 'Nationality' row, which reads 'Afghan'/'National' and describes
    #:   who may apply rather than where the job is.
    "acbar_jobs": "AF",
    #: jobs_af: Afghanistan, same country as acbar_jobs. Its addressCountry is
    #:   the name 'Afghanistan', so the cleaner normalizes it; this is the
    #:   fallback for rows whose location text resolves to nothing.
    "jobs_af": "AF",
    "fijisun_jobs": "FJ",
    "corporatestaffing_ke": "KE",
    "philjobnet": "PH",
    "jobsearch_az": "AZ",
    "hiredly": "MY",
    "jobsge": "GE",
    "jobsireland": "IE",
    "forasna": "EG",
    "jobmail": "ZA",
    "hiiraan_jobs": "SO",
    "jobsnepal": "NP",
    "merojob_np": "NP",
    "jobbkk_th": "TH",
    "goodwork_ca": "CA",
    "workinnonprofits_ca": "CA",
    "job_com_bd": "BD",
    "jobkorea_kr": "KR",
    "gallito_uy": "UY",
    "jobnet_mm": "MM",
    "emploi_ci": "CI",
    #: emploi_cd: DR Congo. Same AfricaWork platform as emploi_ci, but the
    #: published country label is "RDC - République Démocratique du Congo",
    #: which matches no ref.countries row. Without this entry the fallback is
    #: a silent no-op and every posting lands with a NULL country.
    "emploi_cd": "CD",
    #: emploibenin_com: Benin. Same AfricaWork platform as emploi_ci and
    #: emploi_cd. The JSON-LD addressCountry is the plain label "Benin" here,
    #: but a remote ad can carry an international city list in addressRegion
    #: with no country at all, so this fallback is what keeps those rows on BJ.
    "emploibenin_com": "BJ",
    #: emploi_cm: Cameroon. Same AfricaWork platform as emploi_ci/emploi_cd/
    #: emploibenin_com. addressCountry is the French label "Cameroun", which is
    #: not a ref.countries name, so without this entry the fallback is a silent
    #: no-op and every posting whose address omits a recognisable country lands
    #: with a NULL country.
    "emploi_cm": "CM",
    #: emploi_ma: Morocco. Same AfricaWork platform as emploi_ci/emploi_cd/
    #: emploibenin_com/emploi_cm. The board is behind a Cloudflare managed
    #: challenge, so it runs through the browser framework; its JobPosting
    #: addressCountry is the French label "Maroc", which is not a ref.countries
    #: name, so this fallback is what keeps every ad on MA.
    "emploi_ma": "MA",
    #: emploiburkina_com: Burkina Faso. Same AfricaWork platform as emploi_ci/
    #: emploi_cd/emploibenin_com/emploi_cm/emploi_ma. The board moved from the
    #: recorded (now NXDOMAIN) emploi.bf host to www.emploiburkina.com; its
    #: JSON-LD addressCountry is the clean label "Burkina Faso", but a remote ad
    #: can carry an international locality ("France") with the home country left
    #: on addressCountry, so this fallback is what keeps a country-less row on BF.
    "emploiburkina_com": "BF",
    #: ghanajob_com: Ghana. The AfricaWork platform, same site family as
    #: emploiburkina_com/emploi_ci/emploibenin_com. Its JSON-LD addressCountry is
    #: the clean label "Ghana", but a remote ad can leave the home country on
    #: addressCountry while carrying an international locality, so this fallback
    #: is what keeps a country-less row on GH. Built as a BROWSER source because
    #: the host sits behind a Cloudflare "Just a moment" challenge that plain
    #: requests cannot clear.
    "ghanajob_com": "GH",
    #: jobat_be: Belgium. Jobat's detail page carries schema.org microdata (not
    #: a JSON-LD block); its jobLocation.addressLocality is a Belgian city
    #: ("Eeklo"), but a remote ad can leave that label international, so this
    #: fallback keeps a country-less row on BE. Built as a BROWSER source
    #: because the listing renders its vacancy cards client-side.
    "jobat_be": "BE",
    #: jobbsafari_se: Sweden. JobbSafari's JobPosting JSON-LD prints a Swedish
    #: county under jobLocation.address.addressLocality ("Stockholms lan") and
    #: no addressCountry at all, so this fallback is what puts a row on SE. Built
    #: as a BROWSER source because the host sits behind a Cloudflare "Just a
    #: moment" challenge that plain requests cannot clear.
    "jobbsafari_se": "SE",
    #: jobs_ps: Palestine. Jobs.ps publishes a schema.org JobPosting JSON-LD
    #: block whose jobLocation[].address.addressCountry is the Arabic word for
    #: Palestine, a value the resolver does not know, and whose
    #: addressLocality is an Arabic city; this fallback is what keeps a
    #: country-less row on PS. Built as a BROWSER source because the host sits
    #: behind a Cloudflare "Just a moment" challenge that plain requests cannot
    #: clear.
    "jobs_ps": "PS",
    #: jobstreet_ph: Philippines. The Seek/Jobstreet JobPosting JSON-LD prints
    #: jobLocation.address.addressCountry as the clean label "Philippines" and a
    #: region name under addressLocality on some ads, but a remote ad can leave
    #: neither, so this fallback keeps a country-less row on PH. Built as a
    #: BROWSER source; its ad links carry a tracking query the board's robots.txt
    #: forbids for a generic crawler, so detail URLs are trimmed to the bare
    #: /job/<id> path (detail_url_strip_query), which robots.txt allows.
    "jobstreet_ph": "PH",
    #: jobstreet_sg: Singapore. Same Seek/Jobstreet platform as jobstreet_ph; the
    #: JSON-LD prints only addressCountry "Singapore" on some ads and a locality
    #: on others, so this fallback is what keeps a country-less row on SG.
    "jobstreet_sg": "SG",
    #: rwandajob_com: Rwanda. Same AfricaWork platform as emploi_ci/emploi_cd/
    #: emploibenin_com/emploi_cm. The JSON-LD addressCountry is the clean label
    #: "Rwanda" here, but a remote ad can carry a province list in addressRegion
    #: with no country at all, so this fallback is what keeps those rows on RW.
    #: It shares the country with the already-built "jobinrwanda" source.
    "rwandajob_com": "RW",
    #: revolico_cu: Cuba. Cuba had no coverage before this source and no Cuban
    #: city is seeded, so this fallback is what assigns CU: an ad names a province
    #: and a municipality (or nothing at all) but never the country, and a
    #: fallback aimed at a country the seed lacks is silently a no-op.
    "revolico_cu": "CU",
    "karriere_at": "AT",
    #: apna: India. All 30 postings measured carried addressCountry 'IN'
    #:   and applicantLocationRequirements name='India', so this is a fact about
    #:   the board rather than an inference. It matters here more than elsewhere:
    #:   the board writes 'Bengaluru' where ref.cities holds 'Bangalore', so
    #:   city_exact misses on spelling and those postings fall through to the
    #:   source default instead of the global-remote row.
    "apna": "IN",
    #: timesjobs_in: India. TimesJobs is India's board (every listing row
    #:   carried currency "INR" and the default feed is India-dominated),
    #:   so this is a fact about the board. Its location text varies (city
    #:   names like "Gurugram", country names on the international minority
    #:   of rows), and this fallback keeps an unresolvable row on IN rather
    #:   than collapsing it onto the global-remote location.
    "timesjobs_in": "IN",
    #: jobz_pk: Pakistan. Jobz.pk is the Pakistan board at jobz.pk (PK). Unlike
    #: its Rozee/Mustakbil siblings it publishes no schema.org block at all: the
    #: location is the "Vacancy Location" cell of the detail page, printed as
    #: "<city>, <province>, Pakistan" (e.g. "Gujrat , Punjab, Pakistan"), which
    #: resolves to PK on its own. A row whose city is a bare town with no country
    #: suffix would otherwise collapse onto the global-remote location, so this
    #: fallback keeps it on PK. Built as a BROWSER source; its listing is a plain
    #: server-rendered page but the framework is shared with the JS boards.
    "jobz_pk": "PK",
    #: mustakbil: Pakistan. Every posting measured carried addressCountry
    #:   'PK' and currency PKR, so this is a measured fact about the board.
    "mustakbil": "PK",
    #: alfred: Iceland. 7 of 10 measured postings carried addressCountry
    #:   'Iceland' and the other 3 carried no location at all, so the home-
    #:   country fallback is load-bearing here rather than a nicety.
    "alfred": "IS",
    #: net_empregos: Portugal. Every posting measured carried addressCountry
    #:   'PT', so this is a measured fact about the board.
    "net_empregos": "PT",
    #: tanitjobs: Tunisia. The board is tanitjobs.com (TN) and its postings
    #:   carry addressCountry name 'Tunisie'; ref.countries had no TN row until
    #:   this source was added, so any posting whose locality is a bare town
    #:   ("Marsa", "Nabeul") would otherwise collapse onto the global-remote
    #:   location and lose its country.
    "tanitjobs": "TN",
    #: sv_tecoloco_com: El Salvador. The board is tecoloco.com.sv (SV). Its
    #:   detail pages publish addressCountry as the NAME 'El Salvador' (not the
    #:   ISO code) and some postings carry only a department ("La Libertad"),
    #:   so ref.countries needed an El Salvador row and this fallback gives a
    #:   country to the rows whose locality resolves to nothing.
    "sv_tecoloco_com": "SV",
    #: kariera_mk: North Macedonia. The board is kariera.mk (MK) and its
    #:   detail pages name only the city ("Скопје", "Куманово", "Тетово"),
    #:   never the country, so without this fallback every posting would
    #:   collapse onto the global-remote location and lose its country.
    "kariera_mk": "MK",
    #: gt_tecoloco_com: Guatemala. Same board family as sv_tecoloco_com; the
    #:   JSON-LD addressCountry is the NAME 'Guatemala', so this fallback gives
    #:   a country to rows whose locality resolves to nothing.
    "gt_tecoloco_com": "GT",
    #: ni_tecoloco_com: Nicaragua. Same board family; the JSON-LD
    #:   addressCountry is the NAME 'Nicaragua', so this fallback gives a
    #:   country to rows whose locality resolves to nothing.
    "ni_tecoloco_com": "NI",
    #: hn_tecoloco_com: Honduras. Same board family; the JSON-LD
    #:   addressCountry is the NAME 'Honduras', so this fallback gives a
    #:   country to rows whose locality resolves to nothing.
    "hn_tecoloco_com": "HN",
    #: ci_educarriere: Côte d'Ivoire. The board's JSON-LD addressCountry is the
    #:   ISO code "CI" and the locality is often just a bare city ("Abidjan")
    #:   or the country name, so this fallback gives those rows a country
    #:   instead of collapsing to global-remote.
    "ci_educarriere": "CI",
    #: rabota_md: Moldova. The board names the city ("Chișinău") and its JSON-LD
    #:   addressCountry is the code "MD", so this fallback gives a country to
    #:   rows whose locality is a district or abroad instead of collapsing to
    #:   global-remote.
    "rabota_md": "MD",
    #: rabota_by: Belarus. Same hh.ru-family board; its JSON-LD addressCountry
    #:   is the code "BY" and the locality is usually the city ("Минск"), so
    #:   this fallback gives a country to rows whose locality is a district or
    #:   abroad instead of collapsing to global-remote.
    "rabota_by": "BY",
    #: brightermonday_co_ug: Uganda. The board's JSON-LD carries the country
    #:   code "UG" and the location selector usually yields only the city
    #:   ("Kampala"), so this fallback gives a country to rows whose locality
    #:   resolves to nothing instead of collapsing to global-remote.
    "brightermonday_co_ug": "UG",
    #: cvbankas_lt: Lithuania. The board's detail pages name only the city
    #:   ("Vilnius"/"Kaunas"/...), so this fallback gives a country to rows
    #:   whose locality is a bare unseeded city instead of collapsing to
    #:   global-remote.
    "cvbankas_lt": "LT",
    #: rekrute_com: Morocco. The board's JSON-LD addressCountry is the NAME
    #:   "Maroc" (not an ISO code) and its locality is a bare city
    #:   ("Casablanca"/"Rabat"), so ref.countries needed a Morocco row and this
    #:   fallback gives a country to those rows instead of collapsing to
    #:   global-remote -- which is what left this source's earlier rows
    #:   country-less.
    "rekrute_com": "MA",
    #: zaposli_me: Montenegro. The board's detail pages print the locality as
    #:   "Podgorica, Crna Gora" (city + country name) and carry no ISO code, so
    #:   ref.countries needed a Montenegro row and this fallback gives a country
    #:   to those rows instead of collapsing to global-remote.
    "zaposli_me": "ME",
    #: trudvsem_ru: Russia. The feed names the region in Russian
    #:   ("Город Санкт-Петербург", "Ставропольский край") and appends a street
    #:   address, none of which resolves against ref.cities (only Moscow is
    #:   seeded), so without this fallback every row collapsed to the shared
    #:   global-remote location instead of Russia.
    "trudvsem_ru": "RU",
    #: duunitori_fi: Finland. The feed names only the municipality
    #:   ("Espoo", "Kuopio", "Seinäjoki") and ref.cities carries just Helsinki,
    #:   so this fallback gives rows a country instead of collapsing them into
    #:   the shared global-remote location.
    "duunitori_fi": "FI",
    #: myjobs_mm: Myanmar. The board's JSON-LD addressCountry is the name
    #:   "Myanmar" and the locality is a township ("Yankin Township"), which
    #:   does not resolve against ref.cities, so this fallback gives rows a
    #:   country instead of collapsing them into the shared global-remote
    #:   location.
    "myjobs_mm": "MM",
    #: hh_kz: Kazakhstan. The SERP is filtered to area 40 and the JSON-LD
    #:   addressCountry is the ISO code "KZ", but the locality is Cyrillic
    #:   ("Астана", "Алматы") and does not resolve against ref.cities, so this
    #:   fallback gives rows a country instead of collapsing them into the
    #:   shared global-remote location.
    "hh_kz": "KZ",
    #: hh_uz: Uzbekistan. The SERP is filtered to area 97 and the JSON-LD
    #:   addressCountry is the ISO code "UZ", but the locality is Cyrillic
    #:   ("Ташкент") and does not resolve against ref.cities, so this fallback
    #:   gives rows a country instead of collapsing them into the shared
    #:   global-remote location.
    "hh_uz": "UZ",
    #: hh_ru: Russia. The SERP is filtered to area 113 (nationwide) and the
    #:   JSON-LD addressCountry is the ISO code "RU", but the locality and
    #:   region are Cyrillic ("Раменский городской округ", "Москва") and do not
    #:   resolve against ref.cities, so this fallback gives rows a country
    #:   instead of collapsing them into the shared global-remote location.
    "hh_ru": "RU",
    #: konzerta_pa: Panama. The board is the Navent platform (same as
    #:   zonajobs_com_ar) and its API location detail is the name
    #:   "Panamá, Panamá, Panama", which carries no ISO code and does not
    #:   resolve against ref.cities, so this fallback gives rows a country
    #:   instead of collapsing them into the shared global-remote location.
    "konzerta_pa": "PA",
    #: multitrabajos_ec: Ecuador. The board is the Navent platform (same as
    #:   konzerta_pa/zonajobs_com_ar) and its API location detail is the name
    #:   "Quito, Pichincha, Ecuador", which carries no ISO code and does not
    #:   resolve against ref.cities, so this fallback gives rows a country
    #:   instead of collapsing them into the shared global-remote location.
    "multitrabajos_ec": "EC",
    #: bumeran_ve: Venezuela. The board is the Navent platform (same as
    #:   konzerta_pa/multitrabajos_ec) and its API location detail is the name
    #:   "El Tigre, Anzoátegui, Venezuela", which carries no ISO code and does
    #:   not resolve against ref.cities, so this fallback gives rows a country
    #:   instead of collapsing them into the shared global-remote location.
    "bumeran_ve": "VE",
    #: laborum_cl: Chile. The board is the Navent platform (same as
    #:   konzerta_pa/multitrabajos_ec/bumeran_ve) and its API location detail is
    #:   the name "Santiago de Chile, Región Metropolitana, Chile"; the region
    #:   segment does not resolve against ref.cities, so this fallback gives
    #:   those rows a country instead of relying only on the trailing country
    #:   name.
    "laborum_cl": "CL",
    #: ergodotisi_cy: Cyprus. The board's JSON-LD addressCountry is the name
    #:   "Cyprus" and its locality is a bare city ("Nicosia", "Limassol"), so
    #:   this fallback gives a country to rows whose locality resolves to
    #:   nothing instead of collapsing to global-remote.
    "ergodotisi_cy": "CY",
    #: trinidadjob_tt: Trinidad and Tobago. The board's JSON-LD
    #:   jobLocation.address is a bare locality list ("Port of Spain/ St James/
    #:   Morvant") with no country, so this fallback gives a country to rows
    #:   whose locality resolves to nothing instead of collapsing to
    #:   global-remote.
    "trinidadjob_tt": "TT",
    #: jobsearchmalawi_com: Malawi. The board's JSON-LD jobLocation.address is
    #:   a bare locality ("Lilongwe", "Mangochi") with no country, so this
    #:   fallback gives a country to rows whose locality resolves to nothing
    #:   instead of collapsing to global-remote.
    "jobsearchmalawi_com": "MW",
    #: bayt_com_jo: Jordan. The board's JSON-LD addressCountry is "JO" and its
    #:   locality/region are Amman; both resolve, but this fallback keeps a row
    #:   whose address is missing a country out of global-remote.
    "bayt_com_jo": "JO",
    #: bayt_com_qa: Qatar. The board's JSON-LD addressCountry is "QA" and its
    #:   locality is Doha; the fallback keeps a row whose address is missing a
    #:   country out of global-remote.
    "bayt_com_qa": "QA",
    #: gulftalent_kw: Kuwait. The board's JSON-LD addressCountry is the name
    #:   "Kuwait" and locality "Kuwait City"; both resolve, but the fallback
    #:   keeps a row whose address is missing a country out of global-remote.
    "gulftalent_kw": "KW",
    #: ss_lv: Latvia. The board prints Latvian locality strings ("Rīga,
    #:   centrs", "Gulbene un raj., Stradu pag.") with no country, so this
    #:   fallback gives a country to rows whose locality does not resolve
    #:   instead of collapsing to global-remote.
    "ss_lv": "LV",
    #: cpjobs_hk: Hong Kong. The JSON-LD jobLocation.address carries
    #:   addressCountry "HK" plus a locality, so rows usually resolve on their
    #:   own; the fallback keeps an ad whose address omits the country field
    #:   from collapsing to global-remote.
    "cpjobs_hk": "HK",
    #: trademe_nz: New Zealand. Trade Me's JSON-LD jobLocation.address carries
    #:   addressCountry "NZ" plus locality/region, so rows usually resolve on
    #:   their own; the fallback keeps an ad whose address omits the country
    #:   field from collapsing to global-remote.
    "trademe_nz": "NZ",
    #: isbul_tr: Turkey. The JSON-LD jobLocation.address carries a locality,
    #:   region and country, so rows usually resolve on their own; the fallback
    #:   keeps an ad whose address omits the country from collapsing to
    #:   global-remote.
    "isbul_tr": "TR",
    #: lavoratorio_it: Italy. The JSON-LD jobLocation.address carries only a
    #:   locality and region (no country), so the fallback supplies Italy for
    #:   every ad and keeps rows from collapsing to global-remote.
    "lavoratorio_it": "IT",
    #: keejob_tn: Tunisia. The JSON-LD jobLocation.address carries locality,
    #:   region and the country code "TN", so rows usually resolve on their
    #:   own; the fallback keeps an ad whose address omits the country from
    #:   collapsing to global-remote.
    "keejob_tn": "TN",
    #: tecoloco_cr: Costa Rica. Same tecoloco family as gt_tecoloco_com; its
    #:   JSON-LD addressCountry is the NAME "Costa Rica", so rows usually
    #:   resolve on their own. The fallback keeps an ad whose address omits the
    #:   country from collapsing to global-remote.
    "tecoloco_cr": "CR",
    #: tecoloco_do: Dominican Republic. Same tecoloco family; its JSON-LD
    #:   addressCountry is the NAME "Republica Dominicana", which does not match
    #:   the seed's English country name, so the fallback is what resolves every
    #:   row to DO and keeps them off the global-remote location.
    "tecoloco_do": "DO",
    #: ethiojobs_et: Ethiopia. EthioJobs publishes each ad's region as the
    #:   "state" field ("Oromia", "Amhara", "Addis Ababa") with no country, so
    #:   the fallback supplies Ethiopia and keeps rows off global-remote.
    "ethiojobs_et": "ET",
    #: jobszimbabwe_co_zw: Zimbabwe. The board's JSON-LD addressCountry is the
    #:   code "ZW", so rows usually resolve on their own; the fallback keeps an
    #:   ad whose address omits the country from collapsing to global-remote.
    "jobszimbabwe_co_zw": "ZW",
    #: jobtech_se: Sweden. Sweden's public employment service (Arbetsförmedlingen
    #:   Platsbanken) publishes each ad's workplace as municipality + region with
    #:   no country, so the fallback supplies Sweden and keeps rows off
    #:   global-remote.
    "jobtech_se": "SE",
    #: mycareersfuture_sg: Singapore. MyCareersFuture is the Singapore
    #:   government's national job portal; its API carries each ad's workplace
    #:   as a postal district (with an isOverseas flag) but no country code, so
    #:   the fallback supplies Singapore and keeps rows off global-remote.
    "mycareersfuture_sg": "SG",
    #: jobs_ch: Switzerland. JobCloud's jobs.ch carries each ad's workplace as
    #:   an addressRegion (city) plus the country code "CH"; the fallback keeps
    #:   an ad whose address omits the country from collapsing to global-remote.
    "jobs_ch": "CH",
    #: 518_tw: Taiwan. 518.com.tw carries each ad's workplace as a city +
    #:   district with the country code "TW"; the fallback keeps an ad whose
    #:   address omits the country from collapsing to global-remote.
    "518_tw": "TW",
    #: trabajos_es: Spain. Trabajos.com labels each ad with its province/city
    #:   but no country code, so the fallback supplies Spain and keeps rows off
    #:   global-remote.
    "trabajos_es": "ES",
    #: activelink_ie: Ireland. Activelink's ads print a county/town ("Dun
    #:   Laoghaire, Co Dublin") with no country code, so the fallback supplies
    #:   Ireland and keeps rows off global-remote.
    "activelink_ie": "IE",
    #: jobsinmalta_mt: Malta. Its JSON-LD names the island regions ("Central
    #:   Malta", "Gozo") and the country, so the fallback only covers ads whose
    #:   address object is absent.
    "jobsinmalta_mt": "MT",
    #: loker_id: Indonesia. Its JSON-LD names the locality and region plus the
    #:   bare ISO code ("Karawang, Jawa Barat, ID"), and a two-letter segment is
    #:   not resolved on its own, so without this the whole feed collapses onto
    #:   global-remote; the fallback pins every ad to Indonesia.
    "loker_id": "ID",
    #: incruit_kr: South Korea. Its JSON-LD names the district and province
    #:   ("Gangnam-gu, Seoul, KR") but the country is the bare two-letter code,
    #:   which the resolver does not match on its own; the Korean place names
    #:   are not in ref.cities, so without this the whole feed collapses onto
    #:   global-remote and the fallback pins every ad to South Korea.
    "incruit_kr": "KR",
    #: staff_am: Armenia. Its Next.js payload names the city and the country
    #:   as English names ("Yerevan, Armenia") but the ad's own city values are
    #:   not in ref.cities, so without this the feed resolves to nowhere; the
    #:   fallback pins every ad to Armenia.
    "staff_am": "AM",
    #: vietnamworks_vn: Vietnam. Its listing payload names the work city as an
    #:   English name ("Hai Phong", "Ho Chi Minh") and carries a bare street
    #:   address; the Vietnamese city spellings are not all in ref.cities, so
    #:   without this the feed would leave some rows unresolved. The fallback
    #:   pins every ad to Vietnam.
    "vietnamworks_vn": "VN",
    #: topcv_vn: Vietnam. TopCV prints each ad's place as a schema.org
    #:   ``PostalAddress`` whose ``addressLocality`` is a ward ("Phường Từ
    #:   Liêm") and whose ``addressRegion`` is a province ("Hà Nội"), and
    #:   ref.cities seeds almost none of them (Ho Chi Minh City is the only
    #:   Vietnamese city), so the fallback keeps the country on every ad
    #:   instead of collapsing the row onto the shared global-remote location.
    "topcv_vn": "VN",
    #: doda_jp: Japan. Its ad payload names the work area as a slash-joined
    #:   free-text string ("東京/神奈川/千葉"), which is not a place the resolver
    #:   can match, so without this the feed would leave every ad unresolved;
    #:   the fallback pins every ad to Japan.
    "doda_jp": "JP",
    #: zhaopin_com: China. Its ad page names the work city but masks the rest
    #:   ("北京*************"), a token the resolver cannot match, so without
    #:   this the feed would leave each ad unresolved; the fallback pins every
    #:   ad to China.
    "zhaopin_com": "CN",
    #: olx_pl: Poland. Its JobPosting block carries a bare ISO code in
    #:   addressCountry ("PL") and a town the resolver may not hold, and a bare
    #:   2-letter code does not resolve on its own; the fallback pins every ad
    #:   to Poland.
    "olx_pl": "PL",
    #: emprego_co_mz: Mozambique. Its JobPosting block carries a bare ISO code
    #:   in addressCountry ("MZ") plus Maputo as the locality; a bare 2-letter
    #:   code does not resolve on its own, so the fallback pins every ad to
    #:   Mozambique once the country row is seeded.
    "emprego_co_mz": "MZ",
    #: jobalert_ie: Ireland. Its page publishes schema.org JobPosting
    #:   *microdata* whose addressCountry is the bare ISO code "IE"; a bare
    #:   2-letter code does not resolve on its own, and county names
    #:   ("Donegal") do not all match ref.cities, so the fallback pins every
    #:   ad to Ireland.
    "jobalert_ie": "IE",
    #: jobberman: Nigeria. Its schema.org JobPosting names only the bare ISO
    #:   code "NG" as ``addressCountry`` and the country name as ``addressRegion``
    #:   (no locality), so the fallback pins every ad to Nigeria while the
    #:   visible city (Abuja, Lagos, "Rest of Nigeria (Kano)") stays the location.
    "jobberman": "NG",
    #: rozee_pk: Pakistan. Rozee.pk's schema.org JobPosting names only the bare
    #: ISO code "PK" as ``addressCountry`` with no locality (the rendered page
    #: adds "Pakistan (Hybrid)" but the address object carries no city), and a
    #: bare two-letter code does not resolve on its own; the fallback pins every
    #: ad to Pakistan.
    "rozee_pk": "PK",
    #: mojedelo: Slovenia. Its schema.org JobPosting names the work town in
    #:   ``addressLocality`` and a statistical region in ``addressRegion``
    #:   (e.g. "Ljubljana", "Osrednjeslovenska") but no ``addressCountry``, so
    #:   without this the resolver leaves rural ads unresolved; the fallback
    #:   pins every ad to Slovenia while the town stays the location.
    "mojedelo": "SI",
    #: 104_tw: Taiwan. 104 Job Bank is Taiwan's largest job board.
    "104_tw": "TW",
    #: 1111_tw: Taiwan. 1111 Job Bank is Taiwan's second largest job portal.
    "1111_tw": "TW",
    #: topjobs_lk: Sri Lanka. The board publishes a town column but never a
    #: country, and its town field is a comma-separated list of areas
    #: ("Battaramulla, Borella, Gampaha (Gampaha)") rather than one place, so
    #: this pins the country even when the first town is not in ref.cities.
    "topjobs_lk": "LK",
    #: xpress_jobs: Sri Lanka. The board publishes a "City, Province" location
    #: string with no country, and only a handful of its cities are seeded, so
    #: this pins the country even when the city is not in ref.cities.
    "xpress_jobs": "LK",
    #: ikman_lk: Sri Lanka. Its location field was mostly unusable (the
    #: scraped value was the label "Location" rather than a place), so all 750
    #: rows predate the LK country row and carry a NULL country. The fallback
    #: gives future runs the country their own board implies.
    "ikman_lk": "LK",
    #: empleate_es: Spain. This is Spain's own public employment service
    #:   (SEPE) portal, and its location string already ends in an ISO-2
    #:   country segment ("<city>; <province>; ES"), so rows resolve on their
    #:   own. The fallback covers the handful of ads that publish a bare
    #:   province with no country: without it those would drop to the shared
    #:   global-remote location instead of Spain.
    "empleate_es": "ES",
    #: chiletrabajos_cl: Chile. The ad's own address is
    #: "<comuna>; <region>; CL", so most rows resolve from their own text; this
    #: fallback covers an ad whose address block is incomplete (postal code
    #: only, or a comuna with no seeded region) so it lands in Chile instead of
    #: the shared global-remote location.
    "chiletrabajos_cl": "CL",
    #: maukerja_my: Malaysia. The ad's own address is
    #: "<town>; <state>; MY", so most rows resolve from their own text; this
    #: fallback covers an ad whose address block is incomplete (a bare town
    #: with no seeded region, or a postal code) so it lands in Malaysia instead
    #: of the shared global-remote location. The board is Malaysian and its few
    #: Singapore ads carry their own "SG" segment, so the fallback is right.
    "maukerja_my": "MY",
    #: jobup_ch: Switzerland. The ad's own address is "<town>; <canton>; CH"
    #: when the block is complete, so most rows resolve from their own text;
    #: this fallback covers an ad whose address block is incomplete (no
    #: addressLocality, an unseeded town, or a canton written only as a town)
    #: so it lands in Switzerland instead of the shared global-remote location.
    #: The board is Swiss and its ads' addressCountry was "CH" on 100% of a
    #: 60-ad sample, so the fallback is right.
    "jobup_ch": "CH",
    #: jobindex_dk: Denmark. The listing row's ``area`` (and ``addresses``) is
    #: empty on many employer-paid rows, and the detail page's ``Lokation`` is a
    #: bare town or a district such as "Kobenhavn K"; this fallback keeps such a
    #: row in Denmark instead of the shared global-remote location. The board is
    #: Danish and no sampled ad carried a foreign country, so the fallback is
    #: right. Complements the pre-existing state board ``jobnet_dk``.
    "jobindex_dk": "DK",
    #: vdab_be: Belgium (Flanders). VDAB's ad payload names only the
    #:   municipality ("OUDENAARDE", "SINT-NIKLAAS") in ALL CAPS and often no
    #:   country at all, and ref.cities holds a single Belgian city (Brussels),
    #:   so without this fallback nearly every row would collapse onto the
    #:   shared global-remote location instead of Belgium.
    "vdab_be": "BE",
    #: lexpress_mu: Mauritius. L'Express Petites Annonces is a Mauritius-only
    #:   classifieds board; ads name a local place ("Moka", "Roches Noires")
    #:   and never a country, so this fallback is what gives its rows a country.
    "lexpress_mu": "MU",
    #: zangia_mn: Mongolia. zangia.mn is Mongolia's long-running job board and
    #:   Mongolia had ZERO coverage before this source; the board names only a
    #:   district ("Баянзүрх дүүрэг") in Cyrillic, which matches no seeded city
    #:   or country, so this fallback is what gives its rows a country.
    "zangia_mn": "MN",
    #: anpe_bf: Burkina Faso. www.anpe.gov.bf is the national employment
    #:   agency's WordPress site and Burkina Faso had ZERO coverage before
    #:   this source; its notices name only a commune/mairie/province in
    #:   French prose, which matches no seeded city or country name, so this
    #:   fallback is what gives its rows a country.
    "anpe_bf": "BF",
    #: anpe_mali: Mali. anpe-mali.org is the national employment agency's
    #:   WordPress + WP Job Manager site and Mali had ZERO coverage before
    #:   this source; its listings name only a free-text place ("Bamako",
    #:   "Mali", "Sur site"), and while "Mali" now resolves to the country
    #:   row, "Bamako" matches no seeded city, so this fallback is what
    #:   gives those rows a country.
    "anpe_mali": "ML",
    #: llv_li: Liechtenstein. The official vacancies of the Principality's
    #:   state administration live on its SmartRecruiters board and name only
    #:   a local place ("Vaduz", "Schaan"), never a country; Liechtenstein had
    #:   no ref.countries row and no seeded city matches, so this fallback is
    #:   what gives its rows a country instead of the global-remote location.
    "llv_li": "LI",
    #: bdjobs_com: Bangladesh. bdjobs.com is Bangladesh's largest job board;
    #:   its postings name a free-text place ("Dhaka", "Chattogram", a bare
    #:   "Bangladesh") and the board is country-specific, so this fallback is
    #:   what gives a row whose address matches no seeded city a country
    #:   instead of collapsing onto the shared global-remote location.
    "bdjobs_com": "BD",
    #: blmis_bt: Bhutan. The recorded workbook domain for this state jobs
    #:   portal ("jobs.molhr") is NXDOMAIN; the portal is now BLMIS at
    #:   www.blmis.gov.bt. Its vacancies name a Bhutanese dzongkhag
    #:   ("Thimphu", "Chukha") and no country, and the curated seed holds no
    #:   Bhutanese city, so this fallback is what gives every local row its
    #:   country instead of collapsing onto the shared global-remote
    #:   location. (The handful of overseas postings name a destination in
    #:   ``placement``, which resolves on its own and never reaches the
    #:   fallback.)
    "blmis_bt": "BT",
    #: bongthom_com: Cambodia. BongThom is one of Cambodia's largest job
    #:   boards; its postings name a province ("Phnom Penh", "Siemreap
    #:   Province"), a home-working label or, rarely, a neighbour ("Laos"),
    #:   never a country, and no Cambodian city is seeded, so this fallback
    #:   is what gives every local row its country instead of collapsing
    #:   onto the shared global-remote location.
    "bongthom_com": "KH",
    #: cvonline_hu: Hungary. CVOnline.hu publishes each posting's place as
    #: JSON-LD ``jobLocation.address`` with ``addressCountry: "HU"`` and a
    #: Hungarian locality ("Budapest", "Szombathely"), and its few overseas ads
    #: name a destination that resolves on its own, so the country is normally
    #: explicit; this fallback covers a locality the curated seed does not hold.
    "cvonline_hu": "HU",
    #: kariyer_net: Turkiye. Kariyer.net is Turkiye's largest private-sector
    #:   board. Its detail gateway names the country as "Turkiye" (the Turkish
    #:   spelling), which does not match the seeded ref.countries row 'Turkey',
    #:   and the locality is written "Istanbul(Asya)" (city plus the Asian-side
    #:   marker), which resolves against no seeded city. Without this fallback
    #:   every posting would collapse onto the shared global-remote location and
    #:   lose its country.
    "kariyer_net": "TR",
    #: nationalevacaturebank_nl: Netherlands. The ad's JobPosting names the
    #: country as the ISO code "NL" and the locality as a Dutch town, but
    #: ref.cities seeds only ONE Dutch city, so most towns ("Groningen",
    #: "Amersfoort", "Emmen") resolve to no seeded city. Without this fallback
    #: every such ad would collapse onto the shared global-remote location and
    #: lose its country; the fallback pins it to the Netherlands.
    "nationalevacaturebank_nl": "NL",
    #: nea_gov_kh: Cambodia. The National Employment Agency's board names the
    #: employer address as a Khmer commune/district/province string, and
    #: ref.cities seeds NO Cambodian city at all, so every province would
    #: resolve to no seeded city. Without this fallback every posting would
    #: collapse onto the shared global-remote location and lose its country;
    #: the fallback pins it to Cambodia.
    "nea_gov_kh": "KH",
    #: occ_com_mx: Mexico. OCC labels an ad with a locality and a state
    #: ("Colón, Querétaro"), but ref.cities seeds only a handful of Mexican
    #: cities and its municipality names do not always match the state/colony
    #: string OCC prints. Without this fallback an ad whose segments match
    #: nothing would collapse onto the shared global-remote location and lose
    #: its country; the fallback pins it to Mexico.
    "occ_com_mx": "MX",
    #: olx_uz: Uzbekistan. Its JobPosting block carries a bare ISO code in
    #:   addressCountry ("UZ") and Cyrillic locality/region names ("Ташкент",
    #:   "Ташкентская область"); ref.cities seeds NO Uzbek city at all, so
    #:   without this fallback every ad would collapse onto the shared
    #:   global-remote location and lose its country. The fallback pins every
    #:   ad to Uzbekistan.
    "olx_uz": "UZ",
    #: pracuj_pl: Poland. The JobPosting block labels the country with the
    #:   Polish name "Polska", which does not resolve through ref.countries, and
    #:   ref.cities holds only a single Polish city, so an ad whose
    #:   "Warszawa, mazowieckie" strings match nothing would otherwise collapse
    #:   onto the shared global-remote location. The fallback pins every ad to
    #:   Poland.
    "pracuj_pl": "PL",
    #: robota_ua: Ukraine. The board is Ukraine-only: city.name is an English
    #:   label ("Kyiv"), city.region an oblast ("Kyiv oblast"), and
    #:   salary.currency is UAH. A remote ad leaves the city populated, so
    #:   without this fallback a row whose text matches no seeded place would
    #:   collapse onto the shared global-remote location and lose its country.
    #:   The fallback pins every ad to Ukraine.
    "robota_ua": "UA",
    #: skywalker_gr: Greece. The board is Greece-only and prints its location as
    #:   a Greek administrative name (a municipality such as the Athens or the
    #:   Heraklion one, or a region such as the Heraklion prefecture) that a
    #:   ref.cities lookup may not resolve; the country label on the page is
    #:   Greek too. Without this fallback a row whose text matches no seeded
    #:   place would collapse onto the shared global-remote location and lose its
    #:   country. The fallback pins every ad to Greece.
    "skywalker_gr": "GR",
    #: snagajob_com: United States. The board is US-only hourly work and prints
    #:   its location as a street address plus "City, ST" (or "City, State"
    #:   spelled out) with the country never named, so a row whose locality text
    #:   carries a street number and a town the curated seed does not hold would
    #:   otherwise collapse onto the shared global-remote location and lose its
    #:   country. The fallback pins every ad to the United States.
    "snagajob_com": "US",
    #: subito_it: Italy. The board is Italy-only and prints its location as a
    #:   town plus province plus region in Italian, one or more of which a
    #:   ref.cities lookup may not resolve; without this fallback a row whose
    #:   text matches no seeded place would collapse onto the shared
    #:   global-remote location and lose its country. The fallback pins every ad
    #:   to Italy.
    "subito_it": "IT",
    #: talent_com: the United States. Talent.com is a multi-country aggregator,
    #:   but this source crawls only its US English edition (/jobs/k-* lands on
    #:   the US front), and every ad prints a US address as "City, ST, US" /
    #:   "City, State, United States". The resolver does not recognise the
    #:   trailing country token on its own, so without this fallback rows whose
    #:   city is not seeded collapse onto the shared global-remote location and
    #:   lose their country. The fallback pins those rows to the country-level
    #:   United States location. If other country editions are added later this
    #:   entry must be removed (the board then becomes multi-country).
    "talent_com": "US",
    #: UWV Werk.nl is the Dutch public employment service's own board: every
    #: vacancy is a Netherlands posting, so an unresolvable city (only
    #: Amsterdam is seeded in ``ref.cities``) is pinned to the NL
    #: country-level location instead of collapsing onto the global-remote one.
    "werk_nl": "NL",
    #: Vinnumalastofnun is Iceland's public employment service board. Its ads
    #: carry one of the eight Icelandic regions (Höfuðborgarsvæðið, Vesturland,
    #: ...), but none of those regions is seeded in ``ref.regions``, so the
    #: resolver cannot match the label. Pinning the source to IS keeps those
    #: rows on the country-level Iceland location instead of collapsing onto
    #: the shared global-remote one.
    "vinnumalastofnun_is": "IS",
    #: work_ua: Ukraine. The board is Ukraine-only and prints its location as a
    #: Ukrainian address ("Київ, вулиця Хрещатик, 1."), whose city is usually
    #: unseeded in ``ref.cities`` (only Kyiv is), so without this fallback a row
    #: whose text matches no seeded place collapses onto the shared global-remote
    #: location and loses its country. The fallback pins every ad to Ukraine.
    "work_ua": "UA",
    #: wuzzuf: Egypt. Egypt's largest board; its ads normally carry a city
    #: ("Cairo", "Giza", "Alexandria") that is unseeded in ``ref.cities``, so
    #: the fallback pins such a row to the country-level Egypt location rather
    #: than the shared global-remote one. A minority of listings are roles
    #: abroad (the payload's ``addressCountry`` names the real country); those
    #: still resolve on their own text when the place is seeded.
    "wuzzuf": "EG",
    #: yenibiris: Turkiye. Yenibiris ads carry a Turkish province/city
    #: ("Istanbul", "Antalya", "Kocaeli") in the JobPosting jobLocation, but
    #: ref.cities seeds only one Turkish city (Istanbul) and the label is
    #: written with the Turkish dotted/dotless letters, so most ads resolve no
    #: seeded place. Without this fallback they collapse onto the shared
    #: global-remote location and lose their country; the fallback pins them to
    #: the country-level Turkey location.
    "yenibiris": "TR",
    #: burzarada_hr: Croatia. HZZ Burza rada is Croatia's public employment
    #:   service portal; its vacancies carry a Croatian town and county
    #:   ("Varaždinske Toplice, Varaždinska Županija") that may not match
    #:   ref.cities, so this fallback pins rows to Croatia.
    "burzarada_hr": "HR",
    #: jobillico_ca: Canada. Jobillico is a Canadian job board whose ads
    #:   frequently carry Quebec/Ontario municipalities that may not match
    #:   ref.cities, so this fallback pins rows to Canada.
    "jobillico_ca": "CA",
    #: infojobs_es: Spain. InfoJobs Spain ads print Spanish province/town
    #:   names ("Madrid ( Madrid )") that may not match ref.cities, so this
    #:   fallback pins rows to Spain.
    "infojobs_es": "ES",
    #: jobsplus_mt: Malta. Jobsplus is Malta's national employment portal;
    #:   its vacancies name Maltese towns ("IN-NAXXAR, MALTA") not seeded in
    #:   ref.cities, so this fallback pins rows to Malta.
    "jobsplus_mt": "MT",
    #: emprego_pt: Portugal. Emprego.pt ads carry Portuguese municipalities
    #:   ("Faro", "Braga") that may not match ref.cities, so this fallback
    #:   pins rows to Portugal.
    "emprego_pt": "PT",
    #: portaljob_mg: Madagascar. PortalJob Madagascar ads carry Malagasy
    #:   cities ("Tananarive") not seeded in ref.cities, so this fallback
    #:   pins rows to Madagascar.
    "portaljob_mg": "MG",
    #: hh_kg: Kyrgyzstan. HeadHunter Kyrgyzstan (area=48) ads carry Kyrgyz
    #:   cities ("Бишкек") not seeded in ref.cities, so this fallback pins
    #:   rows to Kyrgyzstan.
    "hh_kg": "KG",
}


def source_home_country(session: Session, source_id: int | None) -> str | None:
    """Look up a source's home country, or ``None`` for multi-country/global boards."""
    if source_id is None:
        return None
    code = session.execute(
        text("SELECT source_code FROM ref.sources WHERE source_id = :sid"),
        {"sid": source_id},
    ).scalar()
    return SOURCE_HOME_COUNTRY.get(str(code)) if code else None


def resolve_and_cache_location(
    session: Session,
    raw_location_text: str | None,
    source_id: int | None,
) -> int | None:
    """The single entry point ``db.job_repository.save_cleaned_job`` calls.

    Returns a ``core.jobs.location_id``, or ``None`` if
    ``raw_location_text`` is missing/blank -- no signal to resolve, and
    fabricating a "global remote" guess for a job that simply didn't
    report a location at all would be a different, unwarranted claim from
    the ``fallback_unmatched`` case (where a location WAS reported, just
    not one this module could parse).

    Checks ``core.location_aliases`` first (keyed on
    ``(raw_location_text, source_id)`` -- the same raw string can carry
    different implied meaning across sources, so the cache is per-source,
    not global) and only runs the full segment-match logic on a cache
    miss, then records the result back to ``core.location_aliases`` for
    next time. See the module docstring's opening section for why this
    runs inline here rather than as a deferred batch job.
    """
    if raw_location_text is None:
        return None
    cleaned = raw_location_text.strip()
    if not cleaned:
        return None

    home_country = source_home_country(session, source_id)

    cached = (
        session.execute(
            text(
                "SELECT a.location_id, l.country_id, l.is_global_remote, "
                "co.iso_code_2 AS country_iso "
                "FROM core.location_aliases a "
                "JOIN ref.locations l ON l.location_id = a.location_id "
                "LEFT JOIN ref.countries co ON co.country_id = l.country_id "
                "WHERE a.raw_location_text = :raw_text "
                "AND a.source_id IS NOT DISTINCT FROM :source_id"
            ),
            {"raw_text": cleaned, "source_id": source_id},
        )
        .mappings()
        .first()
    )

    # An alias that resolved to "no country, and open to the whole world" is
    # wrong for a single-country board, and wrong in a way that overwrites a
    # real country claim -- is_global_remote is a factual assertion about the
    # job, not a statement about our parser. Such aliases exist because the
    # source was not yet in SOURCE_HOME_COUNTRY when they were cached, so the
    # fallback never ran. Re-resolving is the only remedy available here: the
    # cached row cannot be deleted (the runtime role has INSERT but no DELETE
    # on core.location_aliases) and would be re-applied on every run anyway.
    stale_cached = bool(
        cached is not None
        and home_country is not None
        and cached["country_id"] is None
        and cached["is_global_remote"]
    )

    # Second kind of stale alias: the cache holds a *real, named* country that
    # this resolver would no longer produce.
    #
    # Measured 2026-10-18 on Vagas.com.br (Brazil)::

    #     raw_location_text                region_id=40   country='United States'
    #     'Governador Celso Ramos, SC'
    #
    # 'Governador Celso Ramos' is in Santa Catarina, Brazil, and 'SC' is its state
    # code. It reached US 'South Carolina' because `_US_STATE_ABBREVIATIONS` was
    # applied unconditionally, so any two-letter token became a US state name.
    # That is now gated (see `_us_abbreviation_allowed`) and the city is seeded.
    #
    # This defect is nastier than the global-remote one above precisely because it
    # is *invisible*: the row has a real region_id and a real country_id, so every
    # existing health check passes it. Nothing else would ever notice it.
    #
    # The remedy is the same and for the same reason -- the alias cannot be
    # corrected in place, since the runtime role holds only SELECT and INSERT on
    # core.location_aliases -- so the resolver declines to trust it and computes
    # the answer again. The extra resolve is paid only when a cached country
    # disagrees with the source's own, which is rare and self-limiting: on the
    # next run the fresh answer is what gets written.
    stale_country_conflict = bool(
        cached is not None
        and home_country is not None
        and cached["country_id"] is not None
        and cached["country_iso"] is not None
        and cached["country_iso"].upper() != home_country.upper()
    )
    re_resolve = stale_cached or stale_country_conflict

    if cached is not None and not re_resolve:
        return int(cached["location_id"])
    if stale_cached:
        logger.info(
            "re-resolving stale location alias for {!r} (source_id={}): it claims a "
            "global opening, but this is a single-country ({}) board",
            cleaned,
            source_id,
            home_country,
        )
    elif stale_country_conflict:
        logger.info(
            "re-resolving stale location alias for {!r} (source_id={}): it is cached "
            "under {} but this is a {} board, and the current matching rules no "
            "longer produce that answer",
            cleaned,
            source_id,
            cached["country_iso"],
            home_country.upper(),
        )

    resolved = resolve_location_text(session, cleaned, default_country_iso2=home_country)
    remote_work_type_id = _get_remote_work_type_id(session, resolved.remote_work_type_code)
    location_id = get_or_create_location(
        session,
        city_id=resolved.city_id,
        region_id=resolved.region_id,
        country_id=resolved.country_id,
        remote_work_type_id=remote_work_type_id,
        raw_location_text=cleaned,
        is_global_remote=resolved.is_global_remote,
    )

    if re_resolve:
        # The alias row cannot be corrected from here. core.location_aliases is
        # UNIQUE(raw_location_text, source_id) and the runtime role holds only
        # SELECT and INSERT on it -- no UPDATE, no DELETE -- so an INSERT would
        # violate the key and an UPDATE raises InsufficientPrivilege (measured,
        # not assumed). The row is therefore left in place and simply never
        # trusted again: the checks above bypass it on every call, for this
        # source, for as long as it contradicts what the resolver produces now.
        #
        # Consequence to be aware of: core.location_aliases keeps an audit trail
        # that disagrees with core.jobs for these rows. The job rows are correct;
        # the alias rows are dead entries awaiting a privileged cleanup. This
        # script is what surfaces them: scripts/reresolve_stale_country.py.
        logger.info(
            "alias for {!r} (source_id={}) stays stale in core.location_aliases; "
            "bypassing it and resolving fresh",
            cleaned,
            source_id,
        )
    else:
        session.execute(
            text(
                "INSERT INTO core.location_aliases "
                "(raw_location_text, source_id, location_id, match_method) "
                "VALUES (:raw_text, :source_id, :location_id, :match_method)"
            ),
            {
                "raw_text": cleaned,
                "source_id": source_id,
                "location_id": location_id,
                "match_method": resolved.match_method,
            },
        )

    logger.debug(
        "Resolved location {!r} (source_id={}) -> location_id={} (method={}).",
        cleaned,
        source_id,
        location_id,
        resolved.match_method,
    )
    return location_id
