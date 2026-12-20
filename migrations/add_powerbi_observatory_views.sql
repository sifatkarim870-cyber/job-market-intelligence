-- Power BI Observatory Views (analytics.v_pbi_*)
-- Provides clean, pre-joined, analytics-ready views over core, ref, salary, and ops tables
-- for direct connection from Microsoft Power BI Desktop.

CREATE OR REPLACE VIEW analytics.v_pbi_jobs_observatory AS
SELECT
    j.job_id,
    j.posting_date,
    date_trunc('month', j.posting_date)::date AS posting_month,
    j.posting_date_source,
    j.first_scraped_at,
    j.first_scraped_at::date AS scraped_date,
    j.last_scraped_at,
    j.job_status,
    s.source_code,
    s.source_name,
    s.source_type,
    co.company_id,
    co.company_name,
    c.iso_code_2 AS country_code,
    c.country_name,
    c.continent,
    l.raw_location_text,
    COALESCE(j.job_title_en, j.job_title) AS job_title_display,
    j.job_title AS job_title_original,
    j.language_code,
    j.translated_by,
    j.title_classification_status,
    nt.normalized_title,
    nt.job_family,
    el.label AS experience_level,
    et.label AS employment_type,
    rwt.label AS remote_work_type,
    ed.label AS education_level,
    (j.skills_normalized IS NOT NULL AND j.skills_normalized <> '') AS has_skills,
    (j.job_title_en IS NOT NULL) AS has_title_en,
    (j.normalized_title_id IS NOT NULL) AS has_normalized_title,
    COALESCE(js.salary_disclosed, false) AS salary_disclosed,
    js.normalized_annual_min_usd,
    js.normalized_annual_max_usd,
    (
        (COALESCE(js.normalized_annual_min_usd, js.normalized_annual_max_usd)
         + COALESCE(js.normalized_annual_max_usd, js.normalized_annual_min_usd)) / 2.0
    )::numeric(14, 2) AS normalized_annual_mid_usd,
    j.data_quality_score
FROM core.jobs j
JOIN ref.sources s ON s.source_id = j.source_id
LEFT JOIN core.companies co ON co.company_id = j.company_id
LEFT JOIN ref.locations l ON l.location_id = j.location_id
LEFT JOIN ref.countries c ON c.country_id = l.country_id
LEFT JOIN ref.normalized_job_titles nt ON nt.normalized_title_id = j.normalized_title_id
LEFT JOIN ref.experience_levels el ON el.experience_level_id = j.experience_level_id
LEFT JOIN ref.employment_types et ON et.employment_type_id = j.employment_type_id
LEFT JOIN ref.remote_work_types rwt ON rwt.remote_work_type_id = j.remote_work_type_id
LEFT JOIN ref.education_levels ed ON ed.education_level_id = j.education_level_id
LEFT JOIN salary.job_salaries js ON js.job_id = j.job_id AND js.posting_date = j.posting_date
WHERE j.is_duplicate_of IS NULL;

CREATE OR REPLACE VIEW analytics.v_pbi_skills_demand AS
SELECT
    d.stat_date,
    date_trunc('month', d.stat_date)::date AS stat_month,
    d.skill_id,
    sk.skill_name,
    sk.is_technology,
    sc.category_name AS skill_category,
    c.iso_code_2 AS country_code,
    c.country_name,
    c.continent,
    d.job_count,
    d.pct_of_total_postings
FROM analytics.skill_demand_daily d
JOIN ref.skills sk ON sk.skill_id = d.skill_id
LEFT JOIN ref.skill_categories sc ON sc.skill_category_id = sk.skill_category_id
LEFT JOIN ref.countries c ON c.country_id = d.country_id;

CREATE OR REPLACE VIEW analytics.v_pbi_salary_benchmarks AS
SELECT
    js.job_id,
    js.posting_date,
    date_trunc('month', js.posting_date)::date AS posting_month,
    s.source_code,
    s.source_name,
    co.company_name,
    c.iso_code_2 AS country_code,
    c.country_name,
    c.continent,
    COALESCE(j.job_title_en, j.job_title) AS job_title,
    nt.normalized_title,
    nt.job_family,
    el.label AS experience_level,
    et.label AS employment_type,
    rwt.label AS remote_work_type,
    cur.iso_code AS currency_code,
    js.pay_period AS salary_period,
    js.salary_min,
    js.salary_max,
    js.normalized_annual_min_usd,
    js.normalized_annual_max_usd,
    (
        (COALESCE(js.normalized_annual_min_usd, js.normalized_annual_max_usd)
         + COALESCE(js.normalized_annual_max_usd, js.normalized_annual_min_usd)) / 2.0
    )::numeric(14, 2) AS normalized_annual_mid_usd
FROM salary.job_salaries js
JOIN core.jobs j ON j.job_id = js.job_id AND j.posting_date = js.posting_date
JOIN ref.sources s ON s.source_id = j.source_id
LEFT JOIN ref.currencies cur ON cur.currency_id = js.currency_id
LEFT JOIN core.companies co ON co.company_id = j.company_id
LEFT JOIN ref.locations l ON l.location_id = j.location_id
LEFT JOIN ref.countries c ON c.country_id = l.country_id
LEFT JOIN ref.normalized_job_titles nt ON nt.normalized_title_id = j.normalized_title_id
LEFT JOIN ref.experience_levels el ON el.experience_level_id = j.experience_level_id
LEFT JOIN ref.employment_types et ON et.employment_type_id = j.employment_type_id
LEFT JOIN ref.remote_work_types rwt ON rwt.remote_work_type_id = j.remote_work_type_id
WHERE js.salary_disclosed = true
  AND j.is_duplicate_of IS NULL;

CREATE OR REPLACE VIEW analytics.v_pbi_pipeline_ops AS
SELECT
    ss.session_id,
    ss.started_at,
    ss.started_at::date AS run_date,
    ss.finished_at,
    EXTRACT(EPOCH FROM (COALESCE(ss.finished_at, ss.started_at) - ss.started_at))::numeric(12, 2) AS duration_seconds,
    ss.status,
    ss.trigger_type,
    ss.scraper_version,
    s.source_id,
    s.source_code,
    s.source_name,
    s.source_type,
    s.is_active AS source_is_active,
    ss.pages_scraped,
    ss.jobs_found,
    ss.jobs_new,
    ss.jobs_updated,
    ss.jobs_failed
FROM ops.scraping_sessions ss
JOIN ref.sources s ON s.source_id = ss.source_id;

CREATE OR REPLACE VIEW analytics.v_pbi_data_quality_summary AS
SELECT
    j.first_scraped_at::date AS scraped_date,
    s.source_code,
    s.source_name,
    s.source_type,
    count(*) AS total_jobs,
    count(*) FILTER (WHERE j.language_code IS NOT NULL) AS language_detected_count,
    count(*) FILTER (WHERE j.job_title_en IS NOT NULL) AS title_en_count,
    count(*) FILTER (WHERE j.normalized_title_id IS NOT NULL) AS title_matched_count,
    count(*) FILTER (WHERE j.skills_normalized IS NOT NULL AND j.skills_normalized <> '') AS skills_extracted_count,
    count(*) FILTER (WHERE js.salary_disclosed = true) AS salary_disclosed_count,
    count(*) FILTER (
        WHERE COALESCE(js.normalized_annual_min_usd, js.normalized_annual_max_usd) IS NOT NULL
    ) AS salary_usd_count
FROM core.jobs j
JOIN ref.sources s ON s.source_id = j.source_id
LEFT JOIN salary.job_salaries js ON js.job_id = j.job_id AND js.posting_date = j.posting_date
WHERE j.is_duplicate_of IS NULL
GROUP BY 1, 2, 3, 4;

CREATE OR REPLACE VIEW analytics.v_pbi_company_intelligence AS
SELECT
    co.company_id,
    co.company_name,
    c.country_name AS hq_country,
    count(j.job_id) AS total_jobs,
    count(DISTINCT j.source_id) AS source_count,
    count(*) FILTER (WHERE js.salary_disclosed = true) AS salary_disclosed_jobs,
    round(
        avg(
            (COALESCE(js.normalized_annual_min_usd, js.normalized_annual_max_usd)
             + COALESCE(js.normalized_annual_max_usd, js.normalized_annual_min_usd)) / 2.0
        ) FILTER (
            WHERE COALESCE(js.normalized_annual_min_usd, js.normalized_annual_max_usd) BETWEEN 1000 AND 1000000
        ),
        2
    ) AS avg_annual_salary_usd,
    min(j.first_scraped_at) AS first_seen_at,
    max(j.first_scraped_at) AS last_seen_at
FROM core.companies co
JOIN core.jobs j ON j.company_id = co.company_id AND j.is_duplicate_of IS NULL
LEFT JOIN ref.countries c ON c.country_id = co.country_id
LEFT JOIN salary.job_salaries js ON js.job_id = j.job_id AND js.posting_date = j.posting_date
GROUP BY co.company_id, co.company_name, c.country_name
HAVING count(j.job_id) >= 3;

GRANT SELECT ON
    analytics.v_pbi_jobs_observatory,
    analytics.v_pbi_skills_demand,
    analytics.v_pbi_salary_benchmarks,
    analytics.v_pbi_pipeline_ops,
    analytics.v_pbi_data_quality_summary,
    analytics.v_pbi_company_intelligence
TO app_user;
