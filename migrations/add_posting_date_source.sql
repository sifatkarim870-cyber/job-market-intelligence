-- Distinguish a publisher's posting date from the scrape-date fallback.
--
-- core.jobs.posting_date is NOT NULL and is part of the partition key, so an
-- undated posting has always been stamped with date.today() at insert. That
-- made 26,843 rows look like they were published on the day they were first
-- scraped. This column records which is true.
--
-- Backfill is deliberately conservative and two-valued, matching the column:
--   source          -- posting_date differs from the first scrape date
--   scrape_fallback -- posting_date equals the first scrape date
--
-- A same-day posting from a source that DOES publish dates is therefore
-- classified as scrape_fallback. That is the safe direction for time-series
-- work: it excludes genuinely same-day rows rather than presenting a
-- fabricated date as a publication date. New rows are classified exactly by
-- JobRepository, which knows whether CleanedJob.posting_date was None.
--
-- Idempotent: safe to re-run.

BEGIN;

ALTER TABLE core.jobs
    ADD COLUMN IF NOT EXISTS posting_date_source TEXT NOT NULL DEFAULT 'source';

UPDATE core.jobs
   SET posting_date_source = CASE
         WHEN posting_date = first_scraped_at::date THEN 'scrape_fallback'
         ELSE 'source'
       END
 WHERE posting_date_source = 'source';

ALTER TABLE core.jobs
    DROP CONSTRAINT IF EXISTS ck_jobs_posting_date_source;

ALTER TABLE core.jobs
    ADD CONSTRAINT ck_jobs_posting_date_source
    CHECK (posting_date_source IN ('source', 'scrape_fallback'));

COMMENT ON COLUMN core.jobs.posting_date_source IS
    'source = posting_date came from the publisher; scrape_fallback = the '
    'publisher omitted it and the first scrape date was substituted. '
    'Time-series analyses should filter on source.';

COMMIT;
