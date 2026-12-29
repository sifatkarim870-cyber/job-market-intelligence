"""P3.6: confidence-tier derivation must match the generated DB column."""

from __future__ import annotations

from job_market_intel.normalization.skill_extraction import derive_confidence_tier


def test_tier_buckets():
    assert derive_confidence_tier(None) == "unknown"
    assert derive_confidence_tier(0.95) == "high"
    assert derive_confidence_tier(0.9) == "high"
    assert derive_confidence_tier(0.85) == "medium"
    assert derive_confidence_tier(0.7) == "medium"
    assert derive_confidence_tier(0.3) == "low"
    assert derive_confidence_tier(0.0) == "low"


def test_tier_matches_generated_column_sql():
    migration = (
        __import__("pathlib").Path(__file__).resolve().parents[2] / "migrations" / "p36_skill_confidence_tier.sql"
    ).read_text(encoding="utf-8")
    for literal in ("THEN 'unknown'", "THEN 'high'", "THEN 'medium'", "ELSE 'low'"):
        assert literal in migration
