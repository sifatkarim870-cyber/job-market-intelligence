"""Conservative rule-based backfills for the three sparse ``core.jobs`` FKs.

P1.12 decided that ``experience_level_id``, ``employment_type_id`` and
``remote_work_type_id`` may only be backfilled where a *reliable*, testable
rule exists, and that everything without such a rule stays NULL with the
limitation documented. This module is the single home for every new rule;
``scripts/backfill_sparse_attributes.py`` is the only caller.

Design constraints recorded while the rules were built (2026-12-26):
* ``ref.normalized_job_titles.seniority_hint`` is **not** used. The
  paraphrase-title classifier's normalized titles *augment* seniority
  (e.g. ``"Project Engineer"`` -> ``"Senior Project Engineer"`` and
  ``"Dishwasher"`` -> ``"Lead Dishwasher"`` at confidence 1.0), so the hint
  is a property of the normalized title, not of the posting. Only explicit
  seniority markers that the publisher wrote in the original ``job_title``
  are trusted.
* ``job_title_en`` is **not** used: rows are machine-translated by
  ``translation.py``, and translations can introduce seniority words the
  original never claimed (``"ст.м Шулявська"`` metro station -> "Senior
  Shulavskaya", ``"Medior"`` -> "Senior"). Only the publisher's own
  ``job_title`` carries reliable explicit markers.
* ``experience_years_min`` / description years are **not** mapped to levels:
  ``ref.experience_levels.min_years/max_years`` overlap (junior 1-3, mid
  3-6, senior 6-10, lead 8-14, principal 12+) and a posting's stated years
  is a *requirement*, not the candidate's level.
* No free-text body keyword scanning is backfilled for any of the three
  fields. Structured description *labels* ("Experience Level: ...",
  "Employment Type: ...", "Work Arrangement: ...") are accepted only when
  the value is an explicit taxonomy member and unambiguous.
* Remote work scope is never invented: bare "Remote" without a geography is
  left NULL, because ``ref.remote_work_types`` has no "remote, scope
  unspecified" code and ``remote_country`` claims a specific-country
  restriction that bare text does not assert. Global claims are only
  accepted from explicit global phrases, hybrid/on-site markers are their
  own scope, and country/city-scoped remote is only accepted when the
  publishing source's own location text (via ``core.location_aliases``)
  asserts it.
"""

from __future__ import annotations

import re

# ============================================================================
# Experience level (explicit title markers only)
# ============================================================================

#: Strong, self-contained executive phrases. Bare C-level acronyms (CEO/CTO/
#: ...) are handled separately where they cannot be an assistant/office role.
_EXEC_EXECUTIVE = re.compile(
    r"\bChief\s+(?:[A-Za-z]+\s+)*Officer\b|\bC[- ]?suite\b|\bPresident\b|"
    r"\bVice\s+President\b|\bManaging\s+Director\b|\bExecutive\s+Director\b|"
    r"\bSVP\b|(?:^|[^A-Za-z])V\.?P\.?(?![A-Za-z-])",
    re.IGNORECASE,
)

#: C-level acronyms accepted only when the title is *only* a C-level role;
#: support/engineering/office wording means the acronym is a department tag
#: or a different role ("Personal Assistant CEO", "CTO Operations Engineer",
#: "Credit Marketing Officer (CMO)").
_EXEC_ACRONYM = re.compile(r"\b(?:CEO|CTO|CFO|COO|CMO|CIO|CHRO)\b", re.IGNORECASE)
_EXEC_ACRONYM_EXCLUDE = re.compile(
    r"\b(?:Assistant|Assist\s+to|Secretary|Office|Admin|Administrat|Engineer|Developer|Analyst|"
    r"Specialist|Associate|Technician|Coordinator|Officer)\b",
    re.IGNORECASE,
)

_EXEC_PRINCIPAL = re.compile(
    r"\bPrincipal\s+(?=[A-Za-z])"
    r"(?:[A-Za-z]+\s+){0,3}"
    r"(?:Engineer|Architect|Scientist|Consultant|Designer|Analyst|Developer|Researcher|"
    r"Investigator|Technologist|Programmer|SDE)\b",
    re.IGNORECASE,
)

_EXEC_LEAD = re.compile(
    r"\b(?:Team|Tech(?:nical)?)\s+Lead\b|"
    r"\b(?:Sales|Marketing|Engineering|Product|Operations|Shift|Project|Program|Department|Warehouse|"
    r"Store|Site|Construction|Maintenance|Production|Service|Kitchen|Bar|Restaurant|Retail|Nursing|"
    r"Clinical|Care|Data|Software|Security|Platform|Infrastructure|Cloud|QA|Quality|Design|Creative|"
    r"Content|Finance|Accounting|Recruitment|Talent|People|HR|Logistics|Delivery|Facilities|Lab|"
    r"Laboratory|Dispatch|Front|Back|Scrum)\s+Lead\b|"
    r"\bLead\s+(?!Generation|Qualification|Scoring|Nurturing|Development|Magnet)(?:Engineer|"
    r"Developer|Designer|Analyst|Architect|Consultant|Scientist|Technician|Technologist|Coordinator|"
    r"Specialist|Product\s+Manager|Product\s+Designer|Software|Data|Machine\s+Learning|AI|Cloud|Security|"
    r"DevOps|Platform|Infrastructure|QA|Tester|Scientist)\b",
    re.IGNORECASE,
)

_EXEC_SENIOR = re.compile(
    r"\b(?:Senior|\bSr\.?)\b"
    r"(?!\s+(?:Living|Care|Housing|Community|Communities|Services|Center|Centre|Centers|Nutrition|"
    r"Wellness|Health\s+Plan|Vice\s+President|Director|Chief|Management\s+Company))",
    re.IGNORECASE,
)

_EXEC_MID = re.compile(r"\b(?:Mid[- ]Level|Mid\s*[-–—]\s*Senior|Midlevel|Medior)\b", re.IGNORECASE)
_EXEC_JUNIOR = re.compile(r"\b(?:Junior|\bJr\.?)\b", re.IGNORECASE)
_EXEC_ENTRY = re.compile(
    r"\b(?:Entry[- ]Level|Intern\b|Internship|Trainee|Apprentice|Apprenticeship|New\s+Grad(?:uate)?|"
    r"Recent\s+Graduate|Working\s+Student|Werkstudent|Praktikant|Praktikum|Pflichtpraktikum|"
    r"Stagiaire|Stage\b(?!\s+Manager))\b",
    re.IGNORECASE,
)

_EXP_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("executive", _EXEC_EXECUTIVE),
    ("principal", _EXEC_PRINCIPAL),
    ("lead", _EXEC_LEAD),
    ("senior", _EXEC_SENIOR),
    ("mid", _EXEC_MID),
    ("junior", _EXEC_JUNIOR),
    ("entry", _EXEC_ENTRY),
)


def experience_level_from_title(title: str | None) -> str | None:
    """Map explicit seniority markers in a publisher's ``job_title``.

    Returns a ``ref.experience_levels.code`` or ``None``. A title that
    carries markers at two different levels (``"Mid - Senior SOC Analyst"``,
    ``"Junior/Senior Marketing Executive"``) is ambiguous and stays ``None``.
    """
    if not title:
        return None
    codes = [code for code, pattern in _EXP_RULES if pattern.search(title)]
    if _EXEC_ACRONYM.search(title) and not _EXEC_EXECUTIVE.search(title) and not _EXEC_ACRONYM_EXCLUDE.search(title):
        # A bare C-level acronym ("CFO", "CEO") with no support/engineering/
        # office wording is itself an executive role title.
        codes.append("executive")
    distinct = tuple(dict.fromkeys(codes))
    if len(distinct) == 1:
        return distinct[0]
    return None


# ============================================================================
# Employment type (explicit title markers)
# ============================================================================

_EMP_INTERNSHIP = re.compile(r"\b(?:Intern|Internship|Co-op|Coop)\b", re.IGNORECASE)
_EMP_APPRENTICE = re.compile(r"\bApprentice(?:ship)?\b", re.IGNORECASE)
_EMP_FREELANCE = re.compile(r"\b(?:Freelance|Freelancer|Independent\s+Contractor|1099\s+Contractor)\b", re.IGNORECASE)
_EMP_TEMPORARY = re.compile(r"\b(?:Temporary|Seasonal|Interim)\b", re.IGNORECASE)
_EMP_CONTRACT = re.compile(
    r"[([]\s*Contract\b[^)\]]*[)\]]|"
    r"(?:^|[-/|:;,]\s*)\s*Contract\s*(?:$|[-/|:;,)]|\s)|\s+Contract\s*$|"
    r"\bContract\s+(?:Position|Role|Job|Opportunity|Assignment|Employment|Work)\b|"
    r"\bFixed[- ]Term(?: Contract)?\b|\bContract\s+to\s+Hire\b|"
    r"\b\d+\s*[-–—]?\s*(?:year|month|week)s?\s+Contract\b",
    re.IGNORECASE,
)
#: "Contract <role>" titles are job *functions*, not contract engagements.
_EMP_CONTRACT_ROLE = re.compile(
    r"\bContract\s+(?:Manager|Specialist|Administrator|Admin|Analyst|Attorney|Advisor|Consultant|"
    r"Coordinator|Officer|Engineer|Reviewer|Sales|Compliance|Processor|Law|Management)\b",
    re.IGNORECASE,
)
#: Markers that make a title's "Contract" a genuine engagement even beside
#: a contractual job-function role name.
_EMP_CONTRACT_ENGAGEMENT = re.compile(
    r"[([]\s*Contract\b|\bContract\s+(?:Position|Role|Job|Opportunity|Assignment|Employment|Work)\b|"
    r"\bFixed[- ]Term\b|\bContract\s+to\s+Hire\b|\b\d+\s*[-–—]?\s*(?:year|month|week)s?\s+Contract\b",
    re.IGNORECASE,
)
_EMP_PART_TIME = re.compile(
    r"\b(?:Part[- ]?Time|Parttime|Teilzeit|Mi[- ]Temps|Temps\s+Partiel|Medio\s+Tiempo|"
    r"Tiempo\s+Parcial|Jornada\s+Parcial|Tempo\s+Parcial|Meio\s+Per[ií]odo)\b",
    re.IGNORECASE,
)
_EMP_FULL_TIME = re.compile(
    r"\b(?:Full[- ]?Time|Fulltime|Vollzeit|Temps\s+Plein|Plein[- ]Temps|Tiempo\s+Completo|"
    r"Jornada\s+Completa|Tempo\s+Integral|Voltijd)\b",
    re.IGNORECASE,
)
_EMP_TEMP_TO_FULL = re.compile(r"\bTemp\s*[-/]?\s*to\s+Full[- ]?Time\b", re.IGNORECASE)

_EMP_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("internship", _EMP_INTERNSHIP),
    ("apprenticeship", _EMP_APPRENTICE),
    ("freelance", _EMP_FREELANCE),
    ("temporary", _EMP_TEMPORARY),
    ("contract", _EMP_CONTRACT),
    ("part_time", _EMP_PART_TIME),
    ("full_time", _EMP_FULL_TIME),
)


def employment_type_from_title(title: str | None) -> str | None:
    """Map explicit employment-type markers in a publisher's ``job_title``.

    Only one unambiguous type may be present. ``"Part time/Full time"``,
    ``"Temp to Full Time"`` and other mixed types stay ``None``. General
    "Contract Manager/Specialist" roles are deliberately **not** classified
    as contract employment.
    """
    if not title:
        return None
    if _EMP_TEMP_TO_FULL.search(title):
        return None
    if _EMP_CONTRACT_ROLE.search(title) and not _EMP_CONTRACT_ENGAGEMENT.search(title):
        # "Contract <role>" or bare "Contract" is a job function here -- the
        # title carries no engagement marker (paren, duration, position, ...).
        codes = [code for code, pattern in _EMP_RULES if pattern.search(title) and code != "contract"]
    else:
        codes = [code for code, pattern in _EMP_RULES if pattern.search(title)]
    distinct = tuple(dict.fromkeys(codes))
    if len(distinct) == 1:
        return distinct[0]
    return None


# ============================================================================
# Remote work type (explicit title markers; scope never invented)
# ============================================================================

_TITLE_REMOTE_GLOBAL = re.compile(
    r"\b(?:Work\s+from\s+Anywhere|Anywhere\s+in\s+the\s+World|Remote\s+Worldwide|Worldwide\s+Remote|"
    r"Global\s+Remote|100%\s+Remote\s+Worldwide|Remote\s*\([^)]*Worldwide[^)]*\))\b",
    re.IGNORECASE,
)
_TITLE_HYBRID = re.compile(
    r"(?:[([]\s*Hybrid\b|(?:^|[\s/|:;,-])\s*Hybrid\s*(?:$|[)/-]|,))|\bHybrid\s+(?:Role|Position|Work|Working|"
    r"Schedule|Model|Arrangement|Remote)\b",
    re.IGNORECASE,
)
_TITLE_ONSITE = re.compile(
    r"(?:[([]\s*(?:On[- ]?Site|Onsite|In[- ]Office|In[- ]Person)\b|"
    r"(?:^|[\s/|:;,-])\s*(?:On[- ]?Site|Onsite)\b|\b(?:On[- ]?Site|Onsite)\s+(?:Role|Position|Opportunity|Job)\b)",
    re.IGNORECASE,
)


def remote_work_type_from_title(title: str | None) -> str | None:
    """Map explicit remote-scope markers in a publisher's ``job_title``.

    Only markers whose scope is self-contained are accepted: global phrases,
    "hybrid", or on-site phrasing. A bare "Remote"/"Fully Remote" without a
    named scope is left ``None`` (see module docstring). Mixed signals
    ("Hybrid, On-Site") are ambiguous and stay ``None``.
    """
    if not title:
        return None
    codes: list[str] = []
    if _TITLE_HYBRID.search(title):
        codes.append("hybrid")
    if _TITLE_ONSITE.search(title):
        codes.append("on_site")
    if _TITLE_REMOTE_GLOBAL.search(title):
        codes.append("remote_global")
    distinct = tuple(dict.fromkeys(codes))
    if len(distinct) == 1:
        return distinct[0]
    return None


# ============================================================================
# Remote work type (explicit raw-location aliases)
# ============================================================================

#: Legacy missing-location placeholder collapsed onto ref.locations row 3 by
#: the resolver. It says nothing about the job (on-site mechanics postings
#: carry it too) and is never evidence of remote work.
PLACEHOLDER_REMOTE_LOCATION = "Worldwide / remote (unspecified location)"

_GLOBAL_PHRASE = re.compile(
    r"\banywhere\s+in\s+the\s+world\b|\bworldwide\b|\bwork\s+from\s+anywhere\b|"
    r"\bremote[\s,/-]*(?:worldwide|global)\b|\bglobal\s+remote\b|\bglobally\s+remote\b",
    re.IGNORECASE,
)
_HYBRID_PHRASE = re.compile(r"\bhybrid\b|\bhybride\b|h[ií]brido|semi[- ]?presencial|\bmixto\b", re.IGNORECASE)
_ONSITE_PHRASE = re.compile(
    r"\bon[- ]?site\b|\bonsite\b|\bpresencial\b|\bsur[- ]?site\b|\bin[- ]?office\b|\bin[- ]?person\b",
    re.IGNORECASE,
)
_REMOTE_PHRASE = re.compile(
    r"\bremote\b(?![- ]friendly)|teletrabajo|t[eé]l[eé]travail|home[- ]office|\bwfh\b|\btelework\b|"
    r"work\s+from\s+home",
    re.IGNORECASE,
)

#: A text whose whole content is a global assertion, with no trailing
#: concrete geography ("Anywhere in the World; London" is deliberately NOT
#: matched -- it is a broken picker artifact, not a global claim).
_PURE_GLOBAL_EXACT = re.compile(
    r"^(?:anywhere\s+in\s+the\s+world|worldwide|global\s+remote|remote\s+worldwide|"
    r"remote,\s+worldwide|worldwide\s*/\s*remote|work\s+from\s+anywhere|remote\s*-\s*anywhere|"
    r"remote\s+anywhere)\s*[.\s]*$",
    re.IGNORECASE,
)

#: Words/stopwords that don't count as geographic evidence inside a
#: remote location string.
_REMOTE_GEO_STOP = re.compile(
    r"\b(?:remote|hybrid|onsite|on|site|work|from|in|with|at|of|the|and|or|only|anywhere|world|"
    r"worldwide|global|wfh|home|office|fully|100|base|based|flexible|flex)\b",
    re.IGNORECASE,
)


def classify_remote_location_text(text: str) -> frozenset[str]:
    """Classify one raw location string into signal categories.

    Returns a frozenset subset of ``{"global", "remote", "hybrid", "onsite"}``
    (possibly empty when the text carries no remote-work signal at all).
    """
    out: set[str] = set()
    if _HYBRID_PHRASE.search(text):
        out.add("hybrid")
    if _ONSITE_PHRASE.search(text):
        out.add("onsite")
    if _GLOBAL_PHRASE.search(text):
        out.add("global")
    if _REMOTE_PHRASE.search(text):
        out.add("remote")
    return frozenset(out)


def is_pure_global_location_text(text: str) -> bool:
    """True when ``text`` is an explicit global assertion and nothing else."""
    return bool(_PURE_GLOBAL_EXACT.match(text.strip()))


def location_text_names_geography(text: str, place_tokens: tuple[str, ...] = ()) -> bool:
    """True when ``text`` names a place more specific than saying "Remote".

    When ``place_tokens`` (lowercased city/region/country names, ISO codes and
    aliases) is provided, at least one token must appear as a word in the text
    -- this is what prevents a missing-location fallback such as
    "Remote - LPN - Day Shift" from being treated as a country-scoped remote
    claim. Without a lexicon, falls back to "any non-stopword token" so the
    rule stays usable outside the backfill script.
    """
    if not text:
        return False
    stripped = _REMOTE_PHRASE.sub(" ", text)
    stripped = _GLOBAL_PHRASE.sub(" ", stripped)
    stripped = _HYBRID_PHRASE.sub(" ", stripped)
    stripped = _ONSITE_PHRASE.sub(" ", stripped)
    if not place_tokens:
        words = [w for w in re.split(r"[^A-Za-zÀ-ÿ]+", stripped) if w and not _REMOTE_GEO_STOP.fullmatch(w)]
        return len(words) >= 1
    lowered = stripped.lower()
    for token in place_tokens:
        token_l = token.lower().strip()
        if token_l and re.search(rf"(?<![a-z0-9]){re.escape(token_l)}(?![a-z0-9])", lowered):
            return True
    return False


# ============================================================================
# Structured description labels
# ============================================================================

#: Labels whose value is captured greedily up to a sentence/field separator or
#: a 60-character bound; flat cleaned text keeps metadata fields on one line,
#: so classification reads the value prefix and ignores anything trailing.
_LABEL_EMPLOYMENT = re.compile(
    r"\b(?:employment|job|position|work|contract)\s*[-_ ]?type\s*[:=\-–—]\s*([^.;|]{1,60})",
    re.IGNORECASE | re.DOTALL,
)
_LABEL_EXPERIENCE = re.compile(
    r"\b(?:experience|seniority|career)\s*[-_ ]?level\s*[:=\-–—]\s*([^.;|]{1,60})",
    re.IGNORECASE | re.DOTALL,
)
_LABEL_REMOTE = re.compile(
    r"\b(?:workplace|work|location|remote)\s*[-_ ]*(?:type|arrangement|mode)\s*[:=\-–—]\s*([^.;|]{1,60})",
    re.IGNORECASE | re.DOTALL,
)

#: ref.employment_types.code keys.
_LABEL_EMP_CONTRACT_EXCLUDE = re.compile(
    r"\bcontract\s+(?:management|manager|specialist|administrator|administration|analyst|law|compliance|"
    r"attorney|coordinator|negotiations|review)\b",
    re.IGNORECASE,
)
_EMP_VALUE_PREFIX: tuple[tuple[str, str], ...] = (
    ("full time", "full_time"),
    ("full-time", "full_time"),
    ("fulltime", "full_time"),
    ("permanent", "full_time"),
    ("part time", "part_time"),
    ("part-time", "part_time"),
    ("parttime", "part_time"),
    ("contractor", "contract"),
    ("contract to hire", "contract"),
    ("fixed term", "contract"),
    ("fixed-term", "contract"),
    ("contract", "contract"),
    ("temporary", "temporary"),
    ("seasonal", "temporary"),
    ("interim", "temporary"),
    ("internship", "internship"),
    ("intern", "internship"),
    ("co-op", "internship"),
    ("coop", "internship"),
    ("apprenticeship", "apprenticeship"),
    ("apprentice", "apprenticeship"),
    ("independent contractor", "freelance"),
    ("freelancer", "freelance"),
    ("freelance", "freelance"),
)


def classify_employment_label(value: str) -> str | None:
    """Map a structured "Employment Type:" value to a ref code or None."""
    v = value.strip().lower()
    if re.search(r"\bpart[- ]time\b", v) and re.search(r"\bfull[- ]time\b", v):
        return None  # "Part-time to Full-time", "Full- & Part-time", ...
    if _LABEL_EMP_CONTRACT_EXCLUDE.search(v):
        return None
    for prefix, code in _EMP_VALUE_PREFIX:
        if v.startswith(prefix):
            return code
    return None


_EXP_LEVEL_WORDS = (
    "entry",
    "junior",
    "mid",
    "senior",
    "lead",
    "principal",
    "staff",
    "executive",
    "director",
    "manager",
    "chief",
    "vp",
)
_EXP_VALUE_PREFIX: tuple[tuple[str, str], ...] = (
    ("entry level", "entry"),
    ("entry-level", "entry"),
    ("no experience required", "entry"),
    ("no experience", "entry"),
    ("new graduates", "entry"),
    ("fresh graduate", "entry"),
    ("graduate", "entry"),
    ("internship", "entry"),
    ("intern", "entry"),
    ("student", "entry"),
    ("junior", "junior"),
    ("mid-level", "mid"),
    ("mid level", "mid"),
    ("mid", "mid"),
    ("intermediate", "mid"),
    ("medium", "mid"),
    ("senior-level", "senior"),
    ("senior level", "senior"),
    ("seniority", "senior"),
    ("advanced", "senior"),
    ("team lead", "lead"),
    ("leadership", "lead"),
    ("management", "lead"),
    ("manager", "lead"),
    ("lead", "lead"),
    ("staff", "principal"),
    ("principal", "principal"),
    ("executive", "executive"),
    ("director", "executive"),
    ("vp", "executive"),
    ("chief", "executive"),
)


def classify_experience_label(value: str) -> str | None:
    """Map a structured "Experience Level:"/"Seniority Level:" value."""
    v = value.strip().lower()
    # Ranges like "Junior - Mid" or "Mid-Senior Level" only conflict if the
    # level words appear up front; trailing prose ("Executive Reporting To...")
    # must not be mistaken for a range.
    lead = v[:20]
    hits = [w for w in _EXP_LEVEL_WORDS if re.search(rf"\b{w}\b", lead)]
    if len({h for h in hits if h != "staff"}) > 1:
        return None
    for prefix, code in _EXP_VALUE_PREFIX:
        if v.startswith(prefix):
            return code
    return None


def classify_remote_label(value: str) -> str | None:
    """Map a structured "Work Arrangement:"/"Workplace Type:" value.

    Hybrid and on-site are their own scope and are accepted. Global claims
    are accepted from explicit global phrases. A bare remote value is *not*
    enough to pick a remote_* code (see module docstring).
    """
    v = value.strip().lower()
    if _HYBRID_PHRASE.search(v) or re.search(r"\bhybride\b", v):
        return "hybrid"
    if _ONSITE_PHRASE.search(v):
        return "on_site"
    if _GLOBAL_PHRASE.search(v):
        return "remote_global"
    return None


def extract_label_from_description(description: str | None, kind: str) -> tuple[str | None, str | None]:
    """Return ``(code, raw_value)`` for the first matching structured label.

    ``kind`` is one of ``"employment"``, ``"experience"``, ``"remote"``.
    ``code`` is None when no label matches or the value is unmapped.
    """
    if not description:
        return None, None
    label = {"employment": _LABEL_EMPLOYMENT, "experience": _LABEL_EXPERIENCE, "remote": _LABEL_REMOTE}[kind]
    match = label.search(description)
    if match is None:
        return None, None
    raw = match.group(1).strip(" \t\r\n.·–—|;,")
    if kind == "employment":
        return classify_employment_label(raw), raw
    if kind == "experience":
        return classify_experience_label(raw), raw
    return classify_remote_label(raw), raw
