-- P3.6: confidence tiers for bridge.job_skills.
--
-- The extractor records confidence_score (currently a flat 1.0 for exact
-- vocabulary matches, but a probabilistic extractor may use the full range).
-- A generated column keeps the tier in sync automatically; Python-side logic
-- is duplicated by define_confidence_tier in
-- src/job_market_intel/normalization/skill_extraction.py and covered by tests.
ALTER TABLE bridge.job_skills
    ADD COLUMN IF NOT EXISTS confidence_tier text
    GENERATED ALWAYS AS (
        CASE
            WHEN confidence_score IS NULL THEN 'unknown'
            WHEN confidence_score >= 0.9 THEN 'high'
            WHEN confidence_score >= 0.7 THEN 'medium'
            ELSE 'low'
        END
    ) STORED;

CREATE INDEX IF NOT EXISTS idx_job_skills_conf_tier ON bridge.job_skills (confidence_tier);