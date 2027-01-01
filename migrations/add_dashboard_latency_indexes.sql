-- ============================================================================
-- MIGRATION: dashboard latency index on core.jobs.first_scraped_at (Phase 4.3)
--
-- Every dashboard query filters on `j.first_scraped_at` for its time window
-- (the default is 30 days), yet core.jobs carries no index on that column --
-- so each aggregate in get_overview_metrics (6 scans) seq-scans ~970k rows.
-- A btree on first_scraped_at lets the planner range-scan the requested
-- window: a no-op for the 30-day default (69% of rows are recent), but a real
-- win for deeper windows (7d/14d/90d, or country/source-scoped ranges) and it
-- is the column every time-series filter keys on.
--
-- Deduped coverage: an index on (posting_date) exists but posting_date is the
-- PUBLISHER date (partition key), not the scrape time the dashboard filters
-- on, so it does not help here.
-- ============================================================================

CREATE INDEX IF NOT EXISTS idx_jobs_first_scraped_at
    ON core.jobs (first_scraped_at);

-- Also index the language filter used by the dashboard (language_code), a
-- small-enough column that it is nearly free and avoids a filter scan.
CREATE INDEX IF NOT EXISTS idx_jobs_language_code
    ON core.jobs (language_code);