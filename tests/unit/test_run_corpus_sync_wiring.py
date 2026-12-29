"""P3.4: the nightly sync wrapper must refresh analytics.skill_demand_daily.

Before P3.4 no workflow/scheduler called ``populate_skill_demand_daily.py``,
so ``analytics.skill_demand_daily`` was frozen at 2026-12-18. The wrapper
should now run it after enrichment and fold its failure into the final rc.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _cmd() -> str:
    return (ROOT / "scripts" / "run_corpus_sync.cmd").read_text(encoding="utf-8", errors="replace")


def test_wrapper_runs_skill_demand_refresh_before_export():
    text = _cmd()
    assert "populate_skill_demand_daily.py" in text
    # It must run before the export block (export failures must not skip it).
    skill_pos = text.index("populate_skill_demand_daily.py")
    export_cmd = text.index('export_corpus_to_hf.py" --incremental')
    assert skill_pos < export_cmd


def test_wrapper_captures_skill_failure_into_final_rc():
    text = _cmd()
    assert 'set "SKILL_RC=0"' in text
    assert re.search(r'if "%SKILL_RC%"=="1"\s+set "FINAL_RC=1"', text)
    assert "populate_skill_demand_daily FAILED" in text
    assert "SKILL_RC" not in text.split('set "SKILL_RC=0"', 1)[0], "SKILL_RC must not be referenced before init"


def test_wrapper_refreshes_job_facts_matview_before_export():
    text = _cmd()
    assert "refresh_analytics_matviews.py" in text
    matview_pos = text.index("refresh_analytics_matviews.py")
    export_cmd = text.index('export_corpus_to_hf.py" --incremental')
    assert matview_pos < export_cmd
    assert re.search(r'if "%MATVIEW_RC%"=="1"\s+set "FINAL_RC=1"', text)
    assert 'set "MATVIEW_RC=0"' in text


def test_wrapper_rotates_sync_log_before_pull():
    text = _cmd()
    rotate_pos = text.index("rotate_backup_logs.py")
    pull_pos = text.index("sync_corpus_from_hf.py")
    assert rotate_pos < pull_pos


def test_log_rotation_keeps_bounded_archives(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "rotate_backup_logs_under_test", ROOT / "scripts" / "rotate_backup_logs.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    log = tmp_path / "sync.log"
    log.write_text("x" * (20 * 1024 * 1024), encoding="utf-8")  # > 10 MB
    assert mod.rotate(log, max_bytes=10 * 1024 * 1024, keep=3) is True
    assert log.exists() and log.stat().st_size == 0
    assert (tmp_path / "sync.log.1").exists()
    assert not (tmp_path / "sync.log.3").exists()

    small = tmp_path / "small.log"
    small.write_text("tiny", encoding="utf-8")
    assert mod.rotate(small, max_bytes=10 * 1024 * 1024, keep=3) is False


def test_job_facts_owner_migration_is_tracked():
    migration = (ROOT / "migrations" / "analytics_job_facts_owner.sql").read_text(encoding="utf-8")
    assert "ALTER MATERIALIZED VIEW analytics.job_facts OWNER TO app_user;" in migration
