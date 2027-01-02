"""Phase 5.2: unit tests for the v2 skill extractor (tiers + requirement split)."""

from __future__ import annotations

from job_market_intel.normalization.skill_extraction_v2 import (
    MatchEvidence,
    classify_requirement,
    extract_skill_matches_v2,
    score_match_confidence,
)


def test_classify_required_wins_over_preferred():
    text = "We prefer any language, but Python is required for this role."
    assert classify_requirement(text, "Python") == "required"


def test_classify_preferred_when_only_soft_signal():
    text = "We use several languages. Python is preferred but not mandatory for this team."
    assert classify_requirement(text, "Python") == "preferred"


def test_classify_defaults_to_required():
    text = "The team uses Python across the stack."
    assert classify_requirement(text, "Python") == "required"


def test_confident_when_repeated_and_early():
    # Mention in the first quarter + repeated -> climbs into high tier.
    text = "Python is essential here. Python dominates the codebase. " + "x " * 200
    c = score_match_confidence(text, "Python", n_matches=2, first_index=0, short_case_sensitive=False)
    assert 0.9 <= c <= 0.99
    assert (0.75 + 0.10 + 0.08) == c  # early + repeated, no required-phrase bonus (no phrase)


def test_confidence_cap_never_reaches_one():
    text = "Must have Python and Python. " + "Python x. " * 40
    c = score_match_confidence(text, "Python", n_matches=10, first_index=0, short_case_sensitive=False)
    assert 0.8 <= c <= 0.99
    assert c < 1.0


def test_low_evidence_stays_below_high_tier():
    text = "x " * 300 + "Python somewhere in the tail."
    c = score_match_confidence(text, "Python", n_matches=1, first_index=309, short_case_sensitive=False)
    assert c == 0.75  # base only
    assert c < 0.9


def test_extract_matches_v2_returns_evidence_map():
    short = {"R": 101}
    long = {"python": 42, "node.js": 7}
    vocab = {
        42: ("Python", ["python"]),
        7: ("Node.js", ["node.js"]),
        101: ("R", ["r"]),
    }
    text = "Python experience required. Python and Node.js in production. R&D is separate."
    ev = extract_skill_matches_v2(text, short, long, vocab)
    assert 42 in ev and 7 in ev
    # "R&D" must NOT match skill "R" (v1 regression preserved)
    assert 101 not in ev
    py: MatchEvidence = ev[42]
    assert py.requirement_type == "required"  # 'required' phrase nearby
    assert py.confidence_tier in {"high", "medium", "low"}
    assert py.n_matches >= 2
    assert py.confidence < 1.0


def test_precompiled_patterns_match_default_path():
    """Phase 5.2: extract_skill_ids with precompiled boundary patterns returns
    exactly what the per-call compile produces (on the v1 regression texts)."""
    from job_market_intel.normalization.skill_extraction import (
        build_compiled_patterns,
        extract_skill_ids,
    )

    short_terms = {"R": 1, "Go": 2}
    long_terms = {"c++": 3, "node.js": 4, "python": 5, "golang": 6}
    sp, lp = build_compiled_patterns(short_terms, long_terms)
    texts = [
        "R&D is not a match for R. Experience with R required.",
        "We use C++, Node.js and Python daily.",
        "Go the extra mile; but Go lang is a skill, golang too.",
        "Nothing here at all",
    ]
    for t in texts:
        assert extract_skill_ids(t, short_terms, long_terms, short_pattern=sp, long_pattern=lp) == (
            extract_skill_ids(t, short_terms, long_terms)
        )


def test_extract_matches_v2_preferred_signal():
    short: dict[str, int] = {}
    long = {"rust": 5}
    vocab = {5: ("Rust", ["rust"])}
    text = "We also value Rust. Rust is preferred for systems work, nice to have for others."
    ev = extract_skill_matches_v2(text, short, long, vocab, short_case_sensitive_terms=set())
    assert 5 in ev
    assert ev[5].requirement_type == "preferred"


def test_empty_text_and_no_matches():
    short, long = {}, {}
    assert extract_skill_matches_v2("", short, long, {}) == {}
    assert extract_skill_matches_v2("nothing here", {"r": 1}, {"python": 2}, {1: ("R", []), 2: ("Python", [])}) == {}


def test_structured_required_text_is_explicit_signal():
    short: dict[str, int] = {}
    long = {"python": 42}
    vocab = {42: ("Python", ["python"])}
    # Python never appears in the free text -- only in the structured tag list.
    ev = extract_skill_matches_v2(
        "We build internal tooling.", short, long, vocab, required_text="Python, SQL", preferred_text=""
    )
    assert 42 in ev
    m = ev[42]
    assert m.requirement_type == "required"
    assert m.source == "required_text"
    assert m.confidence >= 0.9  # base + structured bonus -> high tier


def test_structured_preferred_text_overrides_phrase_default():
    short: dict[str, int] = {}
    long = {"rust": 5}
    vocab = {5: ("Rust", ["rust"])}
    ev = extract_skill_matches_v2(
        "We write backend services.", short, long, vocab, required_text="", preferred_text="Rust"
    )
    assert 5 in ev
    assert ev[5].requirement_type == "preferred"
    assert ev[5].source == "preferred_text"


def test_required_text_wins_over_preferred_text():
    short: dict[str, int] = {}
    long = {"python": 42}
    vocab = {42: ("Python", ["python"])}
    ev = extract_skill_matches_v2("Backend work.", short, long, vocab, required_text="Python", preferred_text="Python")
    assert ev[42].requirement_type == "required" and ev[42].source == "required_text"


def test_insert_sql_never_writes_generated_confidence_tier():
    """Phase 5.2 regression: bridge.job_skills.confidence_tier is a DB
    GENERATED column (from confidence_score; verified 2027-01-02) -- the
    INSERT must not list it or PostgreSQL rejects every row."""
    from job_market_intel.normalization.skill_extraction_v2 import (
        MatchEvidence,
        apply_skill_extractions_v2,
    )

    class _FakeResult:
        rowcount = 1

    class _FakeSession:
        def __init__(self):
            self.sql = ""

        def execute(self, stmt, params=None):
            self.sql = str(stmt)
            return _FakeResult()

    s = _FakeSession()
    did_insert = apply_skill_extractions_v2(
        s,
        1,
        "2027-01-01",
        {42: MatchEvidence(0.8, "required", "medium", 1, 0)},
    )
    assert did_insert == 1
    assert "confidence_tier" not in s.sql  # generated column must not be written
    assert "confidence_score" in s.sql  # the source the DB derives the tier from
