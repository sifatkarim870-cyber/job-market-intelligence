-- P1.7 - persist salary-outlier rule on salary.job_salaries.
--
-- WHY THIS EXISTS
-- ---------------
-- Before P1.7 an over-$1M normalized salary was indistinguishable from any
-- other row: nothing flagged it, so analytics either silently capped it or
-- let it skew benchmarks. The accepted rule is "flag, never silently
-- cap": every normalized annual bound above $1,000,000 USD must carry
-- `is_salary_outlier = true` and a documented, closed-set reason in
-- `salary_outlier_reason`. The raw salary_min/salary_max/currency/pay_period
-- are preserved untouched -- the flag is a label for consumers
-- (`analytics.v_*` and `ml/datasets.py` filter or drop flagged rows), not
-- a rewrite of the evidence.
--
-- The rule is enforced in SQL as well as in Python: the check below makes
-- it impossible (in PostgreSQL) to persist a row with a >$1M bound that is
-- not flagged, and impossible to flag a row with a reason outside the
-- documented set or with an inconsistent flag/reason pair. The Python-side
-- classifier lives in
-- normalization/salary_standardization.py::classify_salary_outlier and
-- guards the same threshold, so application writes and direct SQL agree by
-- construction.
--
-- MIGRATION STATE
-- ---------------
-- At authoring time (2026-12-24) `salary.job_salaries` had 814,462 rows and
-- 413 rows carried a normalized bound above $1M (measured 2026-12-24; mostly
-- the mislabelled-currency Computrabajo rows). The new columns get NOT NULL
-- DEFAULT false / NULL, and the migration FIRST flags the 413 pre-existing
-- over-threshold rows with the default reason, then adds the constraints, so
-- applying the file leaves the table satisfying the invariant immediately.
-- The P1.7 backfill (`scripts/backfill_salary_usd.py`) then re-normalizes and
-- re-derives per-source reasons. Idempotent: safe to re-run.
--
-- Down migration:
--   ALTER TABLE salary.job_salaries
--       DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_reason_known;
--   ALTER TABLE salary.job_salaries
--       DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_flag_reason_consistent;
--   ALTER TABLE salary.job_salaries
--       DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_only_above_1m;
--   ALTER TABLE salary.job_salaries
--       DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_flagged_above_1m;
--   ALTER TABLE salary.job_salaries
--       DROP COLUMN IF EXISTS is_salary_outlier,
--       DROP COLUMN IF EXISTS salary_outlier_reason;

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE salary.job_salaries
    ADD COLUMN IF NOT EXISTS is_salary_outlier boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS salary_outlier_reason text;

-- Flag the pre-existing over-threshold rows BEFORE the check constraints go
-- live: at authoring time 413 rows had a normalized bound above $1M (all of
-- them mislabelled-currency rows that the P1.7 remediation later fixes); the
-- constraints must see a consistent state the moment they are added. The
-- backfill (scripts/backfill_salary_usd.py) re-derives reasons per source.
UPDATE salary.job_salaries
   SET is_salary_outlier = true,
       salary_outlier_reason = 'annualized_over_1m_usd'
 WHERE GREATEST(
           COALESCE(normalized_annual_min_usd, 0),
           COALESCE(normalized_annual_max_usd, 0)
       ) > 1000000;

-- 1. Every normalized bound above the $1M threshold must be flagged.
--    GREATEST over (COALESCE(x,0)) means a row with only one bound is
--    still caught; normalized values are non-negative by construction.
ALTER TABLE salary.job_salaries
    DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_flagged_above_1m;
ALTER TABLE salary.job_salaries
    ADD CONSTRAINT ck_job_salaries_outlier_flagged_above_1m CHECK (
        GREATEST(
            COALESCE(normalized_annual_min_usd, 0),
            COALESCE(normalized_annual_max_usd, 0)
        ) <= 1000000
        OR is_salary_outlier
    );

-- 2. The flag and reason must be consistent: flagged rows carry a
--    non-blank reason, unflagged rows carry no reason.
ALTER TABLE salary.job_salaries
    DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_flag_reason_consistent;
ALTER TABLE salary.job_salaries
    ADD CONSTRAINT ck_job_salaries_outlier_flag_reason_consistent CHECK (
        (is_salary_outlier AND salary_outlier_reason IS NOT NULL AND btrim(salary_outlier_reason) <> '')
        OR
        (NOT is_salary_outlier AND salary_outlier_reason IS NULL)
    );

-- 3. The reason is one of the documented closed set.
ALTER TABLE salary.job_salaries
    DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_reason_known;
ALTER TABLE salary.job_salaries
    ADD CONSTRAINT ck_job_salaries_outlier_reason_known CHECK (
        salary_outlier_reason IS NULL
        OR salary_outlier_reason IN (
            'annualized_over_1m_usd',
            'suspected_currency_mislabel',
            'suspected_period_mislabel'
        )
    );

-- 4. A flagged row must actually be above the threshold (the mirror of #1),
--    so flags can never linger on rows that were later corrected.
ALTER TABLE salary.job_salaries
    DROP CONSTRAINT IF EXISTS ck_job_salaries_outlier_only_above_1m;
ALTER TABLE salary.job_salaries
    ADD CONSTRAINT ck_job_salaries_outlier_only_above_1m CHECK (
        NOT is_salary_outlier
        OR GREATEST(
            COALESCE(normalized_annual_min_usd, 0),
            COALESCE(normalized_annual_max_usd, 0)
        ) > 1000000
    );

COMMENT ON COLUMN salary.job_salaries.is_salary_outlier IS
    'P1.7: true when either normalized annual bound exceeds $1,000,000 USD (rule enforced by ck_job_salaries_outlier_flagged_above_1m / ck_job_salaries_outlier_only_above_1m). Label only: raw salary bounds and currency are never rewritten.';

COMMENT ON COLUMN salary.job_salaries.salary_outlier_reason IS
    'P1.7 closed-set reason for an outlier flag: annualized_over_1m_usd (unresolved over-threshold value); suspected_currency_mislabel / suspected_period_mislabel (assigned by scripts/backfill_salary_usd.py where source evidence shows a currency/period labelling bug).';

COMMIT;

-- Verification (expected after applying, before the backfill):
--   SELECT column_name, data_type, is_nullable, column_default
--     FROM information_schema.columns
--    WHERE table_schema = 'salary' AND table_name = 'job_salaries'
--      AND column_name IN ('is_salary_outlier', 'salary_outlier_reason')
--    ORDER BY ordinal_position;
--   SELECT conname FROM pg_constraint
--    WHERE conrelid = 'salary.job_salaries'::regclass
--      AND conname LIKE 'ck_job_salaries_outlier%' ORDER BY conname;