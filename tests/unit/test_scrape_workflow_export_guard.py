"""A failed scrape must not silently discard the rows it did persist.

The scrape workflows used to gate export on ``if: success()``. A scraper that
committed rows and then exited non-zero (or timed out) never wrote a shard, and
the ephemeral database was destroyed. These pin the replacement contract:

* a ``count_source_rows`` guard runs with ``always()``;
* export runs with ``always()`` and only when that guard saw rows.
"""

from __future__ import annotations

from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def test_scrape_workflows_export_after_failure() -> None:
    for name in ("scrape_api.yml", "scrape_html.yml", "scrape_browser.yml"):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "id: persisted" in text, name
        assert "if: always() && steps.persisted.outputs.has_rows == 'true'" in text, name
        assert "count_source_rows.py" in text, name


def test_export_is_not_gated_on_success_alone() -> None:
    import yaml

    for name in ("scrape_api.yml", "scrape_html.yml", "scrape_browser.yml"):
        doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
        export_steps = []
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                step_name = str(step.get("name", ""))
                if step_name.startswith(("Export", "Write new rows")):
                    export_steps.append(step)
        assert export_steps, f"{name}: no export step found"
        for step in export_steps:
            condition = str(step.get("if", ""))
            assert "always()" in condition and "steps.persisted.outputs.has_rows == 'true'" in condition, (
                f"{name}::{step.get('name')} must export with always() when rows were persisted, got: {condition!r}"
            )


def test_browser_export_is_skipped_when_the_source_reported_blocked() -> None:
    """P0.7: a challenge_non_fatal source exits 0 without collecting rows.

    Its seeded rows still make ``count_source_rows`` non-zero, so the export
    step must also check the scrape step's ``blocked`` output or it would
    re-upload the source's old shard for a run that scraped nothing.
    """
    import yaml

    doc = yaml.safe_load((WORKFLOWS / "scrape_browser.yml").read_text(encoding="utf-8"))
    steps = doc["jobs"]["scrape"]["steps"]
    scrape = next(s for s in steps if str(s.get("name", "")).startswith("Run "))
    assert scrape.get("id") == "scrape"
    export = next(s for s in steps if str(s.get("name", "")).startswith("Export"))
    assert "steps.scrape.outputs.blocked != 'true'" in str(export.get("if", ""))
