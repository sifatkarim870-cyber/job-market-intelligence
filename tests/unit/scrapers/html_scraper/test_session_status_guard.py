"""Phase 2B.2: HTML/browser engine must only write schema-allowed session statuses.

The ck_scraping_sessions_status CHECK constraint allows exactly
('running', 'completed', 'failed', 'partial'). The HTML engine historically
wrote 'completed_with_issues' on a failed batch, which violated the CHECK --
so the exact runs that were failing also could not record their session
telemetry (the constraint error observed for fne_cm/rozee_pk in CI). This
guard keeps the engine on the allowed vocabulary.
"""

from __future__ import annotations

import pathlib

ALLOWED_SESSION_STATUSES = frozenset({"running", "completed", "failed", "partial"})

ENGINE = pathlib.Path(__file__).resolve().parents[4] / "src" / "job_market_intel" / "scrapers" / "html_scraper"
PIPELINE = ENGINE / "pipeline.py"


def _pipeline_source() -> str:
    return PIPELINE.read_text(encoding="utf-8")


def test_engine_never_writes_completed_with_issues():
    src = _pipeline_source()
    assert "completed_with_issues" not in src


def test_engine_session_status_uses_allowed_vocabulary():
    src = _pipeline_source()
    import ast

    tree = ast.parse(src)
    statuses: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.keyword) or node.arg != "status":
            continue
        # collects literals from a value, including inside a conditional
        # expression like "completed" if report.passed else "partial"
        for sub in ast.walk(node.value):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                statuses.add(sub.value)
    assert statuses, "no status= literals found -- the guard may be stale"
    assert statuses <= ALLOWED_SESSION_STATUSES, f"unallowed statuses: {statuses - ALLOWED_SESSION_STATUSES}"


def test_engine_uses_partial_for_failed_batch():
    src = _pipeline_source()
    assert '"completed" if report.passed else "partial"' in src.replace("\n", " ").replace("  ", " ")
