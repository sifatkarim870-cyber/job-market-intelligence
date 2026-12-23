-- P1.2 - canonical identity lookup index for core.jobs.
--
-- Identity is (source_id, source_job_id) for every posting, regardless of
-- posting_date / posting_date_source. PostgreSQL requires every UNIQUE index on
-- a partitioned table to include the partition key (posting_date), so a global
-- UNIQUE (source_id, source_job_id) cannot be declared on core.jobs without
-- giving up monthly posting_date partitions. Uniqueness is therefore enforced
-- in the two write paths -- db/job_repository.py save_cleaned_job() and
-- scripts/merge_incoming_shards.py insert_shard() -- both of which look up by
-- (source_id, source_job_id) and update the existing row when posting_date
-- moves. This index makes those identity lookups cheap across all partitions.
--
-- Existing cross-partition duplicate groups (the 9,858 groups measured by
-- P1.1) are removed by P1.3 before this can ever be tightened into a unique
-- constraint/identity table; this migration is additive and safe to apply now.
--
-- Idempotent: safe to re-run.
-- Down migration: DROP INDEX IF EXISTS core.idx_jobs_source_job_identity;

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS idx_jobs_source_job_identity
    ON core.jobs (source_id, source_job_id);

COMMENT ON INDEX core.idx_jobs_source_job_identity IS
    'P1.2 canonical identity lookup: (source_id, source_job_id) across all posting_date partitions.';

COMMIT;