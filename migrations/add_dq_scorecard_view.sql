-- ============================================================================
-- MIGRATION: DQ scorecard view (Phase 1.2).
--
-- One row per source (canonical jobs only -- `is_duplicate_of IS NULL`) with
-- the completeness rates the master plan's scorecard needs. Complements
-- analytics.v_pbi_data_quality_summary (per-day) with a per-source, all-time
-- snapshot, and adds the P1.1 `is_salary_valid` quarantine dimension.
--
-- Deliberately a plain aggregate view over live tables (cheap enough at the
-- current corpus scale; a materialized daily refresh can replace it in
-- Phase 6 if needed).
-- ============================================================================

CREATE OR REPLACE VIEW analytics.v_dq_scorecard AS
SELECT
    s.source_code,
    s.source_name,
    count(*)                                                         AS jobs_total,
    count(*) FILTER (WHERE j.normalized_title_id IS NOT NULL)       AS title_matched,
    count(*) FILTER (WHERE j.job_category_id IS NOT NULL)           AS category_set,
    count(*) FILTER (WHERE j.industry_id IS NOT NULL)               AS industry_set,
    count(*) FILTER (WHERE c.country_id IS NOT NULL)                AS country_set,
    count(*) FILTER (WHERE j.posting_date_source = 'source')        AS dates_source,
    count(*) FILTER (WHERE j.skills_normalized IS NOT NULL
                        AND btrim(j.skills_normalized) <> '')       AS skills_set,
    count(*) FILTER (WHERE jd.description_clean IS NOT NULL
                        AND btrim(jd.description_clean) <> '')      AS has_description,
    count(jsl.job_salary_id)                                            AS salary_rows,
    count(*) FILTER (WHERE jsl.salary_disclosed)                    AS salary_disclosed,
    count(*) FILTER (WHERE jsl.is_salary_valid)                     AS salary_valid,
    count(*) FILTER (WHERE j.is_duplicate_of IS NOT NULL)           AS dup_flagged
FROM core.jobs j
JOIN ref.sources s ON s.source_id = j.source_id
LEFT JOIN core.job_descriptions jd ON jd.job_id = j.job_id AND jd.posting_date = j.posting_date
LEFT JOIN ref.locations l ON l.location_id = j.location_id
LEFT JOIN ref.countries c ON c.country_id = l.country_id
LEFT JOIN salary.job_salaries jsl
       ON jsl.job_id = j.job_id AND jsl.posting_date = j.posting_date
WHERE j.is_duplicate_of IS NULL
GROUP BY s.source_code, s.source_name;

COMMENT ON VIEW analytics.v_dq_scorecard IS
    'Phase 1.2 per-source quality scorecard (canonical jobs only). salary_valid is the P1.1 quarantine kernel; every rate is count/total.';

-- ----------------------------------------------------------------------------
-- GRANTS (same guarded pattern as the other migrations: app_user is local-only;
-- connect-as-owner deployments already have access).
-- ----------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_user') THEN
        GRANT SELECT ON analytics.v_dq_scorecard TO app_user;
    ELSE
        RAISE NOTICE 'Role app_user does not exist; skipping GRANT (expected when the role is absent).';
    END IF;
END
$$;

-- ============================================================================
-- VERIFICATION
-- ============================================================================

SELECT count(*) AS sources FROM analytics.v_dq_scorecard;
SELECT round((sum(salary_valid)::numeric / NULLIF(sum(salary_disclosed)::numeric, 0)) * 100, 2) AS salary_valid_pct
FROM analytics.v_dq_scorecard;