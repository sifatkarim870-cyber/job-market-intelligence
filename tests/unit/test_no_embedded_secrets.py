"""P4.4: no inline credentials / absolute token paths in tracked code.

The live system (src/ and the corpus/API pipeline scripts) must never embed a
database password, an absolute HuggingFace token path, or a production DSN.
Legacy one-off maintenance scripts still carry local `app_user:changeme`
convenience defaults; they are enumerated in `LEGACY_SCRIPTS` as an explicit
accepted-risk allow-list, and the guard asserts that the allow-list EXACTLY
matches the current offenders -- so any new secret-bearing file (or a
regression in the migrated set) fails.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: Pipeline scripts migrated to env-driven resolution (P4.4).
PIPELINE_SCRIPTS = [
    "scripts/apply_classifications.py",
    "scripts/apply_translations.py",
    "scripts/export_corpus_to_hf.py",
    "scripts/export_consolidated_parquet.py",
    "scripts/export_state_snapshot.py",
    "scripts/fill_description_sections.py",
    "scripts/merge_incoming_shards.py",
    "scripts/restore_state_snapshot.py",
    "scripts/sync_corpus_from_hf.py",
    "scripts/verify_hf_corpus.py",
]

#: Legacy one-off maintenance scripts that predate the env-migration and still
#: carry local credentials / token paths (accepted risk, tracked in
#: docs/visibility.md). This list MUST equal the current offenders below.
LEGACY_SCRIPTS = [
    "scripts/audit_all_columns.py",
    "scripts/audit_hf_columns.py",
    "scripts/backfill_company_from_url.py",
    "scripts/backfill_empty_columns_full.py",
    "scripts/backfill_feature_extractors.py",
    "scripts/backfill_job_qualifications.py",
    "scripts/backfill_language_translation.py",
    "scripts/backfill_phase_c_skills.py",
    "scripts/backfill_qualifications_retroactive.py",
    "scripts/build_uniform_job_sites_master.py",
    "scripts/check_kaggle_kernel_token.py",
    "scripts/check_sources_registry.py",
    "scripts/check_unknown_emp.py",
    "scripts/check_zimbojobs_db.py",
    "scripts/clean_existing_descriptions.py",
    "scripts/dedup_jobs.py",
    "scripts/export_taxonomy_to_hf.py",
    "scripts/export_title_backfill_queue.py",
    "scripts/find_invalid_utf8.py",
    "scripts/register_source.py",
    "scripts/repair_translations_overlay.py",
    "scripts/reresolve_locations.py",
    "scripts/verify_local_hf_parity.py",
]

FORBIDDEN = [
    "app_user:changeme@localhost",
    r"D:\Research_Project\API\Hugging_Face_token.txt",
    r"D:\Research_Project\JobMarketAnalysisPlatform\DataBase\Hugging_Face_token.txt",
]


def _hits(text: str) -> list[str]:
    return [token for token in FORBIDDEN if token in text]


def _script_offenders() -> dict[str, list[str]]:
    offenders: dict[str, list[str]] = {}
    for p in (ROOT / "scripts").rglob("*.py"):
        if "archive" in p.parts:
            continue
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        hits = _hits(p.read_text(encoding="utf-8", errors="replace"))
        if hits:
            offenders[rel] = hits
    return offenders


def test_src_has_no_embedded_secrets():
    violations: dict[str, list[str]] = {}
    for p in (ROOT / "src").rglob("*.py"):
        hits = _hits(p.read_text(encoding="utf-8", errors="replace"))
        if hits:
            violations[str(p).replace("\\", "/")] = hits
    assert not violations, f"secrets embedded in src/ (P4.4): {violations}"


def test_migrated_pipeline_scripts_are_clean():
    violations: dict[str, list[str]] = {}
    for rel in PIPELINE_SCRIPTS:
        path = ROOT / rel
        hits = _hits(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else ["<missing>"]
        if hits:
            violations[rel] = hits
    assert not violations, f"pipeline script regressed (P4.4): {violations}"


def test_legacy_allowlist_exactly_matches_current_offenders():
    offenders = _script_offenders()
    assert set(offenders) == set(LEGACY_SCRIPTS), (
        "legacy allow-list drifted from reality (P4.4). offenders not allowed: "
        f"{sorted(set(offenders) - set(LEGACY_SCRIPTS))}; "
        f"allowed but clean: {sorted(set(LEGACY_SCRIPTS) - set(offenders))}"
    )
