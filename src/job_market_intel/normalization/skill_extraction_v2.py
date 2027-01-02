"""Phase 5.2: skill extraction v2 -- evidence-based confidence + requirement split.

v1 (``skill_extraction.py``) records every exact-vocabulary match with
``requirement_type='required'`` and ``confidence_score=1.0`` (a documented
simplification). v2 keeps the same hardened matcher (boundaries, short/long
term handling, the ``R&D`` regression case) but replaces the flat 1.0 with
**signal-derived scores** and distinguishes **required vs preferred**:

* ``classify_requirement`` looks at an 80-char window around the first
  mention: a strong "required-family" phrase nearby -> ``required``; a
  "preferred-family" phrase nearby (with *no* required phrase) -> ``preferred``;
  otherwise the conservative v1 default ``required``.
* ``score_match_confidence`` starts at 0.75 for a plain long-term hit and adds
  evidence: repeated mentions (+0.10), first mention in the first quarter of
  the description (+0.08), an exact-case short-term token (+0.06), and a
  required phrase nearby (+0.05), capped at 0.99 so no v2 row claims the v1
  certainty. The existing ``derive_confidence_tier`` (>=0.9 high, >=0.7
  medium, else low) then buckets it.

Rows are written with ``extracted_by='rule_based:description_keyword_scan_v2'``
so v1 and v2 are distinguishable in the data (the schema's documented
convention for ``extracted_by``). The same job+skill can legitimately appear
twice (one ``required`` row, one ``preferred`` row) -- the schema's conflict
target is ``(job_id, skill_id, requirement_type)``, so both coexist.

**Structured-text sources.** v1 scans only ``description_clean``. v2 also
scans ``required_skills_text`` and ``preferred_skills_text`` (the source tag
lists persist some scrapers already produced -- the original Step-26 plan's
"persist each source's already-cleaned tag list" direction). Those columns
are exact-ish tag lists, so a match there is strong evidence:

* a term found in ``required_skills_text`` -> ``required``;
* a term found in ``preferred_skills_text`` (and not required) -> ``preferred``;
* otherwise the description phrase classifier applies;
* confidence gets +0.15 for a structured-text hit (explicit tag beats free
  text).

This raises proxy-gold recall (the sample gold counts mentions across
description + required + preferred text; v1 never looked at two of those
columns) and gives the requirement split a real signal.

v2 still records *every* match (scores never drop a match), so recall on the
proxy gold is at least v1's, and the tiers let consumers weight evidence
instead of trusting a uniform 1.0.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.normalization.skill_extraction import (
    build_compiled_patterns,
    derive_confidence_tier,
    extract_skill_ids,
)

#: v2 provenance label -- distinguishable from v1 in bridge.job_skills.extracted_by.
EXTRACTED_BY_V2 = "rule_based:description_keyword_scan_v2"

#: Conservative signal phrase lists. "Plus"-like terms are excluded unless
#: paired into a clear phrase ("a plus") to avoid ordinary-English hits.
REQUIRED_SIGNALS = (
    "required",
    "must have",
    "must-have",
    "proficiency",
    "proficient",
    "experience with",
    "hands-on experience",
    "knowledge of",
    "expertise in",
)
PREFERRED_SIGNALS = (
    "preferred",
    "nice to have",
    "nice-to-have",
    "a plus",
    "beneficial",
    "desired",
    "would be great",
    "advantageous",
    "familiarity with",
)

#: Characters either side of the first mention that are searched for signals.
SIGNAL_WINDOW_CHARS = 80

#: Evidence weights (documented in the module docstring).
_BASE_LONG_TERM = 0.75
_REPEAT_BONUS = 0.10
_EARLY_POSITION_BONUS = 0.08
_EXACT_CASE_SHORT_BONUS = 0.06
_REQUIRED_PHRASE_BONUS = 0.05
_STRUCTURED_SOURCE_BONUS = 0.15
_MAX_CONFIDENCE = 0.99
_FIRST_QUARTER_FRACTION = 0.25
_REPEAT_THRESHOLD = 2
#: Match sources, for per-source reporting.
SOURCE_DESCRIPTION = "description"
SOURCE_REQUIRED_TEXT = "required_text"
SOURCE_PREFERRED_TEXT = "preferred_text"

#: Per-term compiled patterns (Phase 5.2 batch): the batch scans ~450k jobs
#: and ~10-25 term-rows per job; compiling a regex per (job, term) was a real
#: cost. Keyed by (case_sensitive, term); vocab-sized (~600 entries) and
#: single-threaded in the batch, so a plain dict is fine.
_pattern_cache: dict[tuple[bool, str], re.Pattern[str]] = {}


def _pattern_for(term: str, *, case_sensitive: bool) -> re.Pattern[str]:
    key = (case_sensitive, term)
    pat = _pattern_cache.get(key)
    if pat is None:
        pat = re.compile(re.escape(term), 0 if case_sensitive else re.IGNORECASE)
        _pattern_cache[key] = pat
    return pat


@dataclass(frozen=True)
class MatchEvidence:
    confidence: float
    requirement_type: str
    confidence_tier: str
    n_matches: int
    first_index: int
    source: str = SOURCE_DESCRIPTION


@dataclass(frozen=True)
class JobDescriptionRecordV2:
    """One job pending v2 extraction, incl. the structured tag-list columns."""

    job_id: int
    posting_date: object
    description_clean: str
    required_skills_text: str = ""
    preferred_skills_text: str = ""


def _lower_window_around(text: str, name: str, window: int = SIGNAL_WINDOW_CHARS) -> str:
    idx = text.lower().find(name.lower())
    if idx < 0:
        return ""
    lo = max(0, idx - window)
    hi = min(len(text), idx + len(name) + window)
    return text[lo:hi].lower()


def _has_any_signal(window: str, signals: tuple[str, ...]) -> bool:
    return any(signal in window for signal in signals)


def classify_requirement(description_text: str, name: str) -> str:
    """``required`` vs ``preferred`` from phrase evidence near the mention.

    Conservative: a required-family phrase wins outright (v1 default);
    a preferred-family phrase flips to ``preferred`` only when no
    required phrase is nearby; no signal keeps the v1 default ``required``.
    """
    window = _lower_window_around(description_text, name)
    if not window:
        return "required"
    if _has_any_signal(window, REQUIRED_SIGNALS):
        return "required"
    if _has_any_signal(window, PREFERRED_SIGNALS):
        return "preferred"
    return "required"


def _count_and_first(text: str, term: str, *, case_sensitive: bool) -> tuple[int, int]:
    """(occurrence count, first index) for one term, boundary-free counting.
    Uses the module-level compiled-pattern cache (see ``_pattern_for``)."""
    if not text:
        return 0, -1
    pattern = _pattern_for(term, case_sensitive=case_sensitive)
    count = 0
    first = -1
    for m in pattern.finditer(text):
        count += 1
        if first < 0:
            first = m.start()
    return count, first


def _structured_hit(term: str, text: str, *, case_sensitive: bool) -> bool:
    """A term *contained* in a structured tag-list column (tag lists separate
    items with commas/newlines; substring containment on the lowercased list
    is acceptable and matches how the proxy gold checks mentions)."""
    if not text:
        return False
    needle = term if case_sensitive else term.lower()
    haystack = text if case_sensitive else text.lower()
    return needle in haystack


def score_match_confidence(
    description_text: str,
    name: str,
    *,
    n_matches: int,
    first_index: int,
    short_case_sensitive: bool,
    structured_bonus: bool = False,
) -> float:
    """Evidence-based confidence in (0, 0.99] for one matched skill.

    Weights are documented in the module docstring; the score never reaches
    1.0 so no v2 row claims the v1 "certain" semantics, but it still lands in
    the ``high`` tier for well-evidenced matches. ``structured_bonus`` marks
    an explicit hit in the required/preferred tag-list columns (+0.15) --
    an explicit tag is stronger evidence than free text.
    """
    score = _BASE_LONG_TERM
    if n_matches >= _REPEAT_THRESHOLD:
        score += _REPEAT_BONUS
    if first_index >= 0 and description_text and first_index <= len(description_text) * _FIRST_QUARTER_FRACTION:
        score += _EARLY_POSITION_BONUS
    if short_case_sensitive and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", description_text):
        score += _EXACT_CASE_SHORT_BONUS
    # Bonus only when an actual required-family phrase sits near the mention
    # (the classifier's "no signal" default also returns 'required' -- that
    # default must not add evidence).
    if _has_any_signal(_lower_window_around(description_text, name), REQUIRED_SIGNALS):
        score += _REQUIRED_PHRASE_BONUS
    if structured_bonus:
        score += _STRUCTURED_SOURCE_BONUS
    return min(_MAX_CONFIDENCE, score)


def extract_skill_matches_v2(
    description_text: str,
    short_terms: dict[str, int],
    long_terms: dict[str, int],
    vocab_by_id: dict[int, tuple[str, list[str]]],
    *,
    required_text: str = "",
    preferred_text: str = "",
    short_case_sensitive_terms: set[str] | None = None,
    short_pattern: re.Pattern[str] | None = None,
    long_pattern: re.Pattern[str] | None = None,
) -> dict[int, MatchEvidence]:
    """v2 extraction with per-skill evidence across three text sources.

    ``vocab_by_id`` maps ``skill_id -> (canonical name, aliases)`` so the
    evidence pass can locate the skill's own terms. ``short_terms`` keys
    carry the exact case (v1 convention); their keys are the terms matched
    case-sensitively. ``required_text`` / ``preferred_text`` are the
    structured tag-list columns; a hit there sets the requirement explicitly
    and boosts confidence. ``short_pattern`` / ``long_pattern`` are
    precompiled from ``build_compiled_patterns`` (Phase 5.2: the batch
    compiles once; tests may omit them).

    Returns ``{skill_id: MatchEvidence}`` for every matched skill.
    """
    blob = "\n".join(part for part in (description_text, required_text, preferred_text) if part)
    matched_ids = extract_skill_ids(
        blob, short_terms, long_terms, short_pattern=short_pattern, long_pattern=long_pattern
    )
    if not matched_ids:
        return {}

    short_case_sensitive_terms = set(short_case_sensitive_terms or short_terms)
    evidence: dict[int, MatchEvidence] = {}
    for skill_id in matched_ids:
        name, aliases = vocab_by_id.get(skill_id, (f"skill-{skill_id}", []))
        terms = [name, *aliases]

        total_matches = 0
        first_index = -1
        short_cs = False
        in_required = False
        in_preferred = False
        for term in terms:
            if not term:
                continue
            case_sensitive = term in short_case_sensitive_terms
            count, first = _count_and_first(description_text, term, case_sensitive=case_sensitive)
            total_matches += count
            if count and (first_index < 0 or first < first_index):
                first_index = first
            if case_sensitive:
                short_cs = True
            in_required = in_required or _structured_hit(term, required_text, case_sensitive=case_sensitive)
            in_preferred = in_preferred or _structured_hit(term, preferred_text, case_sensitive=case_sensitive)

        if in_required:
            requirement = "required"
            source = SOURCE_REQUIRED_TEXT
        elif in_preferred:
            requirement = "preferred"
            source = SOURCE_PREFERRED_TEXT
        else:
            requirement = classify_requirement(description_text, name)
            source = SOURCE_DESCRIPTION

        structured = source != SOURCE_DESCRIPTION
        confidence = score_match_confidence(
            description_text,
            name,
            n_matches=total_matches,
            first_index=first_index if not structured else -1,
            short_case_sensitive=short_cs,
            structured_bonus=structured,
        )
        evidence[skill_id] = MatchEvidence(
            confidence=round(confidence, 4),
            requirement_type=requirement,
            confidence_tier=derive_confidence_tier(confidence),
            n_matches=total_matches,
            first_index=first_index,
            source=source,
        )
    return evidence


def apply_skill_extractions_v2(
    session: Session,
    job_id: int,
    posting_date: object,
    evidence: dict[int, MatchEvidence],
    extracted_by_label: str = EXTRACTED_BY_V2,
) -> int:
    """Insert ``bridge.job_skills`` rows for v2 evidence (required/preferred +
    scored). ``confidence_tier`` is NOT written: the column is DB-generated
    from ``confidence_score`` (verified 2027-01-02; rule identical to
    ``derive_confidence_tier``). ``ON CONFLICT (job_id, skill_id,
    requirement_type) DO NOTHING`` keeps it idempotent; deterministic like
    v1: evidence order sorted by skill_id so repeated runs produce identical
    insertion order.
    """
    inserted = 0
    for skill_id in sorted(evidence):
        ev = evidence[skill_id]
        result = session.execute(
            text(
                "INSERT INTO bridge.job_skills "
                "(job_id, posting_date, skill_id, requirement_type, "
                "confidence_score, extracted_by) "
                "VALUES (:job_id, :posting_date, :skill_id, :requirement_type, "
                ":confidence_score, :extracted_by) "
                "ON CONFLICT (job_id, skill_id, requirement_type) DO NOTHING"
            ),
            {
                "job_id": job_id,
                "posting_date": posting_date,
                "skill_id": skill_id,
                "requirement_type": ev.requirement_type,
                "confidence_score": ev.confidence,
                "extracted_by": extracted_by_label,
            },
        )
        if result.rowcount:  # type: ignore[attr-defined]
            inserted += 1
    return inserted


def fetch_unscanned_jobs_v2(session: Session, limit: int | None = None) -> list[JobDescriptionRecordV2]:
    """Jobs pending v2 extraction, including the structured columns. Mirrors
    v1's ``fetch_unscanned_jobs`` (same zero-skill rescan semantics; idempotent
    writes) but also selects ``required_skills_text`` / ``preferred_skills_text``
    so the v2 extractor can use explicit tag lists. ``limit`` exists for
    timed test slices and resume-friendly chunking (not for production use --
    the real run relies on the scan markers)."""
    limit_sql = "LIMIT :limit" if limit is not None else ""
    rows = session.execute(
        text(
            "SELECT j.job_id, j.posting_date, "
            "COALESCE(jd.description_en, jd.description_clean) AS description_clean, "
            "COALESCE(jd.required_skills_text, '') AS required_skills_text, "
            "COALESCE(jd.preferred_skills_text, '') AS preferred_skills_text "
            "FROM core.jobs j "
            "JOIN core.job_descriptions jd ON jd.job_id = j.job_id AND jd.posting_date = j.posting_date "
            "WHERE jd.description_clean IS NOT NULL "
            "AND jd.skills_extracted_at IS NULL "
            "AND NOT EXISTS ( "
            "  SELECT 1 FROM bridge.job_skills bjs "
            "  WHERE bjs.job_id = j.job_id AND bjs.extracted_by = :extracted_by "
            ")"
            f" {limit_sql}"
        ),
        {"extracted_by": EXTRACTED_BY_V2, **({"limit": int(limit)} if limit is not None else {})},
    ).all()

    return [
        JobDescriptionRecordV2(
            job_id=r.job_id,
            posting_date=r.posting_date,
            description_clean=r[2],
            required_skills_text=str(r[3] or ""),
            preferred_skills_text=str(r[4] or ""),
        )
        for r in rows
    ]


_INSERT_V2_SQL = text(
    "INSERT INTO bridge.job_skills "
    "(job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by) "
    "VALUES (:job_id, :posting_date, :skill_id, :requirement_type, :confidence_score, :extracted_by) "
    "ON CONFLICT (job_id, skill_id, requirement_type) DO NOTHING"
)
_MARK_SCANNED_SQL = text(
    "UPDATE core.job_descriptions SET skills_extracted_at = now() "
    "WHERE job_id = :job_id AND posting_date = :posting_date"
)


def _fetch_v2_page(
    session: Session, after_pd: object | None, after_jid: int, page_size: int
) -> list[JobDescriptionRecordV2]:
    """One keyset page of pending v2 jobs (Phase 5.2 batch).

    The first live run fetched all ~450k descriptions into RAM at once.
    Paging by ``(posting_date, job_id)`` keeps memory bounded and progress
    steady; committed scan markers shrink the remaining set between pages
    (and between runs -- resume is automatic).
    """
    cursor_clause = ""
    params: dict = {"extracted_by": EXTRACTED_BY_V2, "n": int(page_size)}
    if after_pd is not None:
        cursor_clause = " AND (j.posting_date, j.job_id) > (:pd, :jid)"
        params["pd"] = after_pd
        params["jid"] = int(after_jid)
    rows = session.execute(
        text(
            "SELECT j.job_id, j.posting_date, "
            "COALESCE(jd.description_en, jd.description_clean) AS description_clean, "
            "COALESCE(jd.required_skills_text, '') AS required_skills_text, "
            "COALESCE(jd.preferred_skills_text, '') AS preferred_skills_text "
            "FROM core.jobs j "
            "JOIN core.job_descriptions jd ON jd.job_id = j.job_id AND jd.posting_date = j.posting_date "
            "WHERE jd.description_clean IS NOT NULL "
            "AND jd.skills_extracted_at IS NULL "
            "AND NOT EXISTS ( "
            "  SELECT 1 FROM bridge.job_skills bjs "
            "  WHERE bjs.job_id = j.job_id AND bjs.extracted_by = :extracted_by "
            ")"
            f"{cursor_clause}"
            " ORDER BY j.posting_date, j.job_id"
            " LIMIT :n"
        ),
        params,
    ).all()
    return [
        JobDescriptionRecordV2(
            job_id=r.job_id,
            posting_date=r.posting_date,
            description_clean=r[2],
            required_skills_text=str(r[3] or ""),
            preferred_skills_text=str(r[4] or ""),
        )
        for r in rows
    ]


def run_skill_extraction_batch_v2(
    session: Session,
    *,
    chunk_jobs: int = 5000,
    page_size: int = 25_000,
    limit: int | None = None,
) -> dict[str, int | str]:
    """End-to-end v2 batch run (entry point for the v2 batch script).

    Phase 5.2 perf: the first live run did ~4M individual INSERT round-trips
    in one transaction and was killed at 90 min with nothing to show. This
    version buffers rows and flushes with SQLAlchemy ``executemany`` every
    ``chunk_jobs`` jobs, marking ``skills_extracted_at`` for the same chunk
    **in the same transaction** and committing -- so a crash loses at most
    one chunk and the next run resumes from the clean remainder (the ON
    CONFLICT writes stay idempotent). Extraction patterns are compiled once
    per term via ``_pattern_for`` and once per vocab via
    ``build_compiled_patterns``. Jobs are read in committed keyset pages of
    ``page_size`` so memory stays bounded; progress prints on every flush.
    ``limit`` caps the number of jobs scanned (timed slices / resume tests).
    """
    from job_market_intel.normalization.skill_extraction import build_term_index, fetch_skill_vocabulary

    vocabulary = fetch_skill_vocabulary(session)
    short_terms, long_terms = build_term_index(vocabulary)
    short_pattern, long_pattern = build_compiled_patterns(short_terms, long_terms)
    vocab_by_id = {entry.skill_id: (entry.skill_name, list(entry.aliases or [])) for entry in vocabulary}

    scanned = 0
    associations = 0
    row_buf: list[dict] = []
    key_buf: list[dict] = []

    def _flush() -> None:
        nonlocal associations
        if not row_buf:
            return
        result = session.execute(_INSERT_V2_SQL, row_buf)
        rc = result.rowcount  # type: ignore[attr-defined]
        associations += int(rc) if isinstance(rc, int) and rc > 0 else len(row_buf)
        session.execute(_MARK_SCANNED_SQL, key_buf)
        session.commit()
        row_buf.clear()
        key_buf.clear()

    after_pd: object | None = None
    after_jid = 0
    while True:
        page = _fetch_v2_page(session, after_pd, after_jid, page_size)
        if not page:
            break
        for job in page:
            evidence = extract_skill_matches_v2(
                job.description_clean,
                short_terms,
                long_terms,
                vocab_by_id,
                required_text=job.required_skills_text,
                preferred_text=job.preferred_skills_text,
                short_pattern=short_pattern,
                long_pattern=long_pattern,
            )
            for skill_id, ev in evidence.items():
                row_buf.append(
                    {
                        "job_id": job.job_id,
                        "posting_date": job.posting_date,
                        "skill_id": skill_id,
                        "requirement_type": ev.requirement_type,
                        "confidence_score": ev.confidence,
                        "extracted_by": EXTRACTED_BY_V2,
                    }
                )
            key_buf.append({"job_id": job.job_id, "posting_date": job.posting_date})
            scanned += 1
            if len(key_buf) >= chunk_jobs:
                _flush()
                print(f"v2 batch progress: {scanned} jobs, {associations} rows", flush=True)
            if limit is not None and scanned >= limit:
                break
        after_pd, after_jid = page[-1].posting_date, page[-1].job_id
        _flush()  # commit at the page boundary too (bounds unflushed rows)
        print(f"v2 batch page done: {scanned} jobs, {associations} rows", flush=True)
        if limit is not None and scanned >= limit:
            break

    _flush()
    return {
        "jobs_scanned": scanned,
        "skill_associations_created": associations,
        "label": EXTRACTED_BY_V2,
    }
