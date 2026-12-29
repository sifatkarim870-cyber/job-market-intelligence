"""P5.4: the scheduling architecture doc and retirement decision are pinned.

Scheduler consolidation would be judged Done just by writing a doc — this
guard makes sure the doc (a) names every active workflow + task, (b) pins the
retired status of the in-repo APScheduler, and (c) records the remoteok/indeed
ownership facts from config/sources.json, so a later edit cannot silently
reintroduce a duplicate scheduler without a test failure.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOC = ROOT / "docs" / "scheduler_architecture.md"
SOURCES = ROOT / "config" / "sources.json"


def _doc() -> str:
    return DOC.read_text(encoding="utf-8", errors="replace")


def _source(code: str) -> dict:
    data = json.loads(SOURCES.read_text(encoding="utf-8"))
    srcs = data["sources"] if isinstance(data, dict) and "sources" in data else data
    return next(s for s in srcs if s.get("code") == code)


def test_doc_records_every_active_ci_workflow():
    text = _doc()
    for name in (
        "scrape_api",
        "scrape_html",
        "scrape_browser",
        "scraper_canary",
        "corpus_dump",
        "corpus_watchdog",
        "quality",
    ):
        assert f"`{name}`" in text, name
        assert re.search(rf"`{name}`.*\|", text, re.M), name


def test_doc_records_every_active_task_scheduler_job():
    text = _doc()
    for task in ("JMI Corpus Sync (daily)", "JMI Corpus Sync (weekly full)", "JMI Kaggle Translation Watchdog (daily)"):
        assert task in text, task
    assert "Disabled" in text and "JMI_KaggleRetranslate" in text


def test_legacy_scheduler_is_retired_and_not_duplicating():
    text = _doc()
    assert "retired" in text.lower() and "do not start" in text.lower()
    # remoteok is an enabled api-group source (CI-owned)...
    r = _source("remoteok")
    assert r["enabled"] is True and r["group"] == "api"
    # ...and indeed is disabled everywhere.
    assert _source("indeed")["enabled"] is False
    # The retirement header must exist at the code level too.
    service = (ROOT / "src" / "job_market_intel" / "scheduler" / "service.py").read_text(encoding="utf-8")
    runner = (ROOT / "scripts" / "run_scheduler.py").read_text(encoding="utf-8")
    assert "SUPERSEDED" in service and "SUPERSEDED" in runner
    assert "docs/scheduler_architecture.md" in service and "docs/scheduler_architecture.md" in runner


def test_doc_ownership_summary_excludes_duplicate_owners():
    text = _doc()
    # The retirement section must state the remoteok duplication explicitly.
    assert "remoteok_pipeline" in text
    assert "second time" in text and "remoteok" in text.lower()
    # Top-level structure intact: design, inventory, legacy retirement,
    # ownership, verification (sub-inventories are H3s).
    for section in (
        "## The system uses two schedulers by design",
        "## Inventory of every scheduled job",
        "## The legacy in-repo scheduler is retired",
        "## Ownership summary",
        "## Verification",
    ):
        assert section in text
