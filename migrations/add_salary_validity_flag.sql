-- ============================================================================
-- MIGRATION: Salary validity flag + quarantine semantics (Phase 1.1).
--
-- WHY THIS EXISTS
-- ----------------
-- The corpus intentionally stores every disclosed salary the way the source
-- gave it, and only flags extremes with `is_salary_outlier`. That leaves a
-- middle zone that downstream analytics and ML must re-check every time:
--
--   * disclosed rows with a NULL normalized bound     (1,476 both-NULL /
--     18,589 any-NULL on 2027-01-01)
--   * disclosed rows with a NONPOSITIVE normalized bound (7,407; zero min
--     7,043, zero max 361 on 2027-01-01)
--   * rows whose normalized bound exceeds $1M (already flagged
--     `is_salary_outlier` with a closed-set reason)
--
-- Aggregate windows or unguarded joins over `salary.job_salaries` have
-- therefore been able to silently include $0 rows or multi-million-dollar
-- outliers (dashboard salary views handle some of this ad hoc). Phase 1.1
-- makes the "trustworthy salary" set explicit and cheap to filter:
--
--     is_salary_valid = (salary_disclosed
--                        AND normalized_annual_min_usd > 0
--                        AND normalized_annual_max_usd > 0
--                        AND NOT is_salary_outlier)
--
-- QUARANTINE, NOT DELETION
-- ------------------------
-- Nothing here deletes or rewrites a stored salary. Rows that fail the
-- predicate stay in the table with `is_salary_valid = FALSE` so the raw data
-- survives and remediation (1.1 re-normalization / period / currency fixes in
-- the master plan) can be measured against it. A one-direction CHECK
-- (`valid` IMPLIES the predicate) is added so the flag can never drift out of
-- sync with the predicate; FALSE rows are deliberately unconstrained (they
-- carry whatever the source said).
--
-- HOW TO RUN
-- ----------------
--   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -h localhost \
--       -d job_market_intelligence -f add_salary_validity_flag.sql
-- ============================================================================

BEGIN;

ALTER TABLE salary.job_salaries
    ADD COLUMN IF NOT EXISTS is_salary_valid BOOLEAN NOT NULL DEFAULT FALSE;

-- Backfill is idempotent: re-running recomputes the flag from the predicate.
UPDATE salary.job_salaries
SET is_salary_valid = (
    salary_disclosed
    AND normalized_annual_min_usd IS NOT NULL
    AND normalized_annual_max_usd IS NOT NULL
    AND normalized_annual_min_usd > 0
    AND normalized_annual_max_usd > 0
    AND NOT COALESCE(is_salary_outlier, FALSE)
);

COMMENT ON COLUMN salary.job_salaries.is_salary_valid IS
    'Phase 1.1 quarantine flag: TRUE only when the row is a disclosed salary with BOTH normalized USD bounds strictly positive and not an is_salary_outlier. FALSE does not mean "bad data" -- it means "not part of the trustworthy salary kernel"; the raw values are never rewritten or deleted.';

-- One-direction CHECK: a TRUE flag must satisfy the predicate, so ingestion
-- code cannot silently mark garbage valid. FALSE rows stay unconstrained.
ALTER TABLE salary.job_salaries
    ADD CONSTRAINT ck_job_salaries_valid_implies_positive_bounds
    CHECK (
        NOT is_salary_valid
        OR (
            salary_disclosed
            AND normalized_annual_min_usd > 0
            AND normalized_annual_max_usd > 0
            AND NOT COALESCE(is_salary_outlier, FALSE)
        )
    );

-- Fast path for the kernels every analyst query should start from.
CREATE INDEX IF NOT EXISTS idx_job_salaries_is_valid
    ON salary.job_salaries (is_salary_valid)
    WHERE is_salary_valid;

-- ----------------------------------------------------------------------------
-- GRANTS (same guarded pattern as add_reed_search_queue_table.sql: app_user is
-- local-only; connect-as-owner deployments already have access).
-- ----------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_user') THEN
        GRANT SELECT, INSERT, UPDATE ON salary.job_salaries TO app_user;
    ELSE
        RAISE NOTICE 'Role app_user does not exist; skipping GRANT (expected when the role is absent).';
    END IF;
END
$$;

COMMIT;

-- ============================================================================
-- VERIFICATION
-- ============================================================================

SELECT 'total' AS check_name, count(*) FROM salary.job_salaries
UNION ALL
SELECT 'is_salary_valid', count(*) FROM salary.job_salaries WHERE is_salary_valid
UNION ALL
SELECT 'invalid (quarantined)', count(*) FROM salary.job_salaries WHERE NOT is_salary_valid
UNION ALL
SELECT 'CHECK violations (must be 0)', count(*)
FROM salary.job_salaries WHERE is_salary_valid AND NOT (
    salary_disclosed
    AND normalized_annual_min_usd > 0
    AND normalized_annual_max_usd > 0
    AND NOT COALESCE(is_salary_outlier, FALSE)
);