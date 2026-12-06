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
        assert 'if: always() && steps.persisted.outputs.has_rows == \'true\'' in text, name
        assert "count_source_rows.py" in text, name


def test_export_is_not_gated_on_success_alone() -> None:
    for name in ("scrape_api.yml", "scrape_html.yml", "scrape_browser.yml"):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "if: success()" not in text.split("- name: Export")[1].split("- name:")[0], name
