-- CHG-002 — 2026-12-07 — additive provenance / telemetry / taxonomy columns.
-- Idempotent. Safe to re-run. Executed on the live local DB as the `postgres`
-- superuser (the tables are owned by postgres; app_user has no ALTER right).
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE core.jobs
    ADD COLUMN IF NOT EXISTS raw_posting_date_text TEXT,
    ADD COLUMN IF NOT EXISTS minhash_signature BYTEA;

ALTER TABLE core.job_descriptions
    ADD COLUMN IF NOT EXISTS pii_scrubbed BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS pii_scrubbed_at TIMESTAMPTZ;

ALTER TABLE salary.job_salaries
    ADD COLUMN IF NOT EXISTS salary_raw_string TEXT;

ALTER TABLE ops.failed_scrapes
    ADD COLUMN IF NOT EXISTS http_status SMALLINT;

ALTER TABLE ref.skills
    ADD COLUMN IF NOT EXISTS esco_uri TEXT,
    ADD COLUMN IF NOT EXISTS taxonomy_version TEXT;

ALTER TABLE ref.normalized_job_titles
    ADD COLUMN IF NOT EXISTS onet_soc_code TEXT,
    ADD COLUMN IF NOT EXISTS isco_08_code TEXT;

COMMIT;