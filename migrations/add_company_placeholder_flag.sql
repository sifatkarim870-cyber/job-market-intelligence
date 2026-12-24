-- P1.9 - flag placeholder employers on core.companies.
--
-- WHY THIS EXISTS
-- ---------------
-- Three special company rows stand in for a job whose employer could not be
-- recovered (the cleaner's "Unknown employer" fallback), was erased by the
-- historical CI-merge ("(unknown -- merged from CI shard)"), or was withheld
-- by the board ("Confidential employer"). ~175,570 rows (21.5% of the corpus
-- on 2026-12-24) point at these three identities. Analytics need a single,
-- explicit flag to exclude/downweight them -- the "flag" half of the P1.9
-- acceptance ("Resolve ... OR flag is_placeholder"); the resolve half is a
-- data backfill (scripts/backfill_placeholder_careers_companies.py).
--
-- Flagging the COMPANY (not each job row) is deliberate: every job's
-- placeholder status is derived by (or excluding) from its company_id, so
-- there is one source of truth and re-pointing a job to a real company
-- automatically removes it from the placeholder class. A companion
-- exclusion via core.jobs join needs no per-row denormalization.
--
-- Idempotent: safe to re-run.
-- Down migration:
--   ALTER TABLE core.companies DROP COLUMN IF EXISTS is_placeholder;

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE core.companies
    ADD COLUMN IF NOT EXISTS is_placeholder boolean NOT NULL DEFAULT false;

UPDATE core.companies
   SET is_placeholder = true
 WHERE company_name IN (
    'Unknown employer',
    '(unknown -- merged from CI shard)',
    'Confidential employer'
 );

COMMENT ON COLUMN core.companies.is_placeholder IS
    'P1.9: true for the three sentinel/unrecoverable employer identities a job '
    'row points to when its real employer could not be resolved (Unknown '
    'employer; (unknown -- merged from CI shard); Confidential employer). '
    'Analytics should exclude placeholder companies or downweight them. Jobs '
    're-resolved to a real company by scripts/backfill_placeholder_careers_companies.py '
    'leave the placeholder automatically (their company_id changes).';

COMMIT;

-- Verification:
--   SELECT company_name, is_placeholder FROM core.companies
--    WHERE is_placeholder ORDER BY company_name;