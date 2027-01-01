"""Phase 2A.3: canary runner report rendering + full-sweep wiring (no network)."""

from __future__ import annotations

import importlib.util
import json
import pathlib

from job_market_intel.scrapers.canary import CanaryResult

REPO = pathlib.Path(__file__).resolve().parents[3]
RUNNER = REPO / "scripts" / "run_scraper_canary.py"


def _load():
    spec = importlib.util.spec_from_file_location("run_scraper_canary_under_test", RUNNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _result(code: str, tier: str, status: str, n: int = 0, dur: float = 1.0, detail: str = ""):
    return CanaryResult(
        code=code, tier=tier, status=status, postings_count=n, duration_s=dur, returncode=0, detail=detail
    )


def test_render_md_table_and_counts():
    mod = _load()
    results = [
        _result("remoteok", "api", "OK", n=5, detail="Postings fetched: 5"),
        _result("glints", "html_dedicated", "BLOCKED", detail="403 Cloudflare"),
        _result("site_a", "html_generic", "EMPTY"),
    ]
    md = mod._render_md(results, "2027-01-01T00:00:00Z")
    assert "# Scraper Canary Results" in md
    assert "| OK | 1 |" in md
    assert "| remoteok | api | OK | 5 |" in md
    assert "| glints | html_dedicated | BLOCKED | 0 |" in md
    # details are pipe-escaped
    assert "Cloudflare" in md


def test_runner_dry_run_with_report_disabled(tmp_path, monkeypatch):
    mod = _load()
    rc = mod.main(["--sources-file", str(REPO / "config/sources.json"), "--dry-run", "--no-report"])
    assert rc == 0


def test_runner_writes_json_and_md(tmp_path, monkeypatch):
    mod = _load()
    out = tmp_path / "canary.json"
    monkeypatch.setattr(mod, "load_sources", lambda p: [])
    monkeypatch.setattr(mod, "run_canary_probe", lambda *a, **k: _result("remoteok", "api", "OK", n=3))
    # sources empty -> selects nothing; use empty results path
    rc = mod.main(
        [
            "--sources-file",
            str(REPO / "config/sources.json"),
            "--limit-per-tier",
            "0",
            "--json-out",
            str(out),
        ]
    )
    assert rc == 0
    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["counts"] == {}  # empty selection -> no probes, ok_ratio=1.0
    assert data["results"] == []
    # md sibling written next to the custom json path (canary.json -> canary.md)
    md_path = out.with_name("canary.md")
    assert md_path.exists()
