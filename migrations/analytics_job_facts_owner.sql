-- P3.5: let the nightly maintenance job (which connects as app_user) refresh
-- the materialized analytics.job_facts.
--
-- Only the materialized view's OWNER (or a superuser) can run REFRESH
-- MATERIALIZED VIEW. Migrations create analytics.job_facts owned by postgres,
-- so without this the wrapper's refresh step would fail with "must be owner".
-- Idempotent: re-running simply transfers ownership again.
ALTER MATERIALIZED VIEW analytics.job_facts OWNER TO app_user;