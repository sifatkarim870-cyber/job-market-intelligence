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
