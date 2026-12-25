-- P1.11 - populate or retire the four empty bridge tables (2026-12-25).
--
-- DECISIONS (each table either populated with documented coverage or retired)
-- ---------------------------------------------------------------------------
--   bridge.job_benefits       POPULATED. Derived from core.jobs.benefits_normalized
--                             (the existing 9-tag taxonomy in
--                             cleaning/qualification_mappers.py) through the
--                             deterministic tag -> ref.benefits.benefit_name map
--                             in BENEFIT_TAG_TO_NAMES / benefit_names_for_tags.
--                             dental_vision maps to BOTH Dental Insurance and
--                             Vision Insurance; wellness_perks maps to a new
--                             'Wellness Perks' ref.benefits row added below
--                             (seed parity: seed/benefits.py) because no
--                             pre-existing row captures that tag's disjunction.
--                             Population: scripts/backfill_bridge_tables.py;
--                             kept in step on every write by
--                             db.job_repository.sync_job_bridges (ingestion) and
--                             scripts/merge_incoming_shards.py (CI fold-back).
--   bridge.job_categories_map POPULATED. Primary-category projection of
--                             core.jobs.job_category_id (is_primary = true);
--                             no secondary-category source data exists, so the
--                             map currently carries one row per categorised
--                             job. Same backfill + write-path maintenance as
--                             job_benefits.
--   bridge.job_languages      RETIRED (dropped). No language-requirement data
--                             exists anywhere: core.jobs.language_code is the
--                             language the posting is written in, not a
--                             requirement, and nothing stores proficiency
--                             (basic/conversational/fluent/native) or
--                             is_required. Keeping an always-empty table would
--                             claim a capability the corpus does not have.
--                             ref.languages stays as a 35-row ISO 639-1
--                             vocabulary, now unused.
--   bridge.company_industries RETIRED (dropped). ref.industries has 0 rows,
--                             core.jobs.industry_id and
--                             core.companies.primary_industry_id are 0% filled,
--                             and raw employer industry text is not retained.
--                             ref.industries and the two industry_id columns
--                             stay because analytics.job_facts (materialized
--                             view) joins ref.industries on core.jobs.industry_id;
--                             they remain documented as not implemented.
--
-- Idempotent: safe to re-run.
-- Down migration:
--   Best effort: restore the two dropped empty tables from the pre-migration
--   dump (corpus_backup/pre_p111_bridges_2026-12-25.dump) or schema.sql; then
--   DELETE FROM bridge.job_benefits WHERE benefit_id IN
--     (SELECT benefit_id FROM ref.benefits WHERE benefit_name = 'Wellness Perks');
--   DELETE FROM ref.benefits WHERE benefit_name = 'Wellness Perks';
--   (dropping the new benefit row also cascades its bridge.job_benefits rows).

BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO ref.benefits (benefit_name, benefit_category, description)
VALUES ('Wellness Perks', 'perks', NULL)
ON CONFLICT (benefit_name) DO NOTHING;

DROP TABLE IF EXISTS bridge.job_languages;
DROP TABLE IF EXISTS bridge.company_industries;

COMMENT ON TABLE bridge.job_benefits IS
    'P1.11: job <-> benefit association derived from core.jobs.benefits_normalized '
    '(9-tag taxonomy -> ref.benefits via BENEFIT_TAG_TO_NAMES; dental_vision -> '
    'Dental + Vision Insurance; wellness_perks -> Wellness Perks). Maintained by '
    'db.job_repository.sync_job_bridges (ingestion), scripts/merge_incoming_shards.py '
    '(CI fold-back) and scripts/backfill_bridge_tables.py (idempotent reconcile).';

COMMENT ON TABLE bridge.job_categories_map IS
    'P1.11: job <-> category map; currently the primary-category projection of '
    'core.jobs.job_category_id (is_primary = true). No secondary-category source '
    'exists, so the table is future-proofing for multi-label categories while '
    'carrying one primary row per categorised job. Maintained by '
    'db.job_repository.sync_job_bridges, scripts/merge_incoming_shards.py and '
    'scripts/backfill_bridge_tables.py.';

COMMENT ON TABLE ref.industries IS
    'P1.11: unused vocabulary (0 rows). Retained because analytics.job_facts / '
    'core.jobs.industry_id join it; bridge.company_industries was retired as no '
    'source populates industry data.';

COMMENT ON TABLE ref.languages IS
    'P1.11: unused vocabulary (35 ISO 639-1 rows). Retained for the state '
    'snapshot / future use; bridge.job_languages was retired because no '
    'language-requirement or proficiency data exists (core.jobs.language_code is '
    'the posting language, not a requirement).';

COMMIT;

-- Verification:
--   SELECT count(*) FROM bridge.job_benefits;
--   SELECT count(*) FROM bridge.job_categories_map;
--   SELECT to_regclass('bridge.job_languages') IS NULL,
--          to_regclass('bridge.company_industries') IS NULL;
--   SELECT benefit_id, benefit_name, benefit_category FROM ref.benefits
--    WHERE benefit_name = 'Wellness Perks';
