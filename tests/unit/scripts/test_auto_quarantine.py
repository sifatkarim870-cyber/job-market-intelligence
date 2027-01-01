"""Phase 2A.5: auto-quarantine controller unit tests (no DB, no network)."""

from __future__ import annotations

import json

import pytest
import scripts.auto_quarantine as aq


@pytest.fixture()
def registry(tmp_path):
    entries = [
        {"code": "alpha", "group": "api", "enabled": True, "notes": ""},
        {"code": "beta", "group": "html", "enabled": True, "notes": ""},
        {"code": "gamma", "group": "api", "enabled": False, "notes": "was disabled by hand"},
    ]
    p = tmp_path / "sources.json"
    # committed shape is a dict with a "sources" key (the workflow matrix
    # reads .sources); writes must preserve it.
    p.write_text(json.dumps({"_comment": "test", "sources": entries}), encoding="utf-8")
    return p


@pytest.fixture()
def ledger(tmp_path):
    return tmp_path / "ledger.json"


def test_single_failure_does_not_quarantine(registry, ledger):
    report = aq.auto_quarantine(
        {"alpha": "EMPTY"}, threshold=3, dry_run=True, registry_path=registry, ledger_path=ledger
    )
    assert report["changed"] == []
    assert json.loads(ledger.read_text(encoding="utf-8"))["alpha"]["consecutive"] == 1


def test_reset_on_ok(registry, ledger):
    aq.auto_quarantine({"alpha": "EMPTY"}, threshold=3, dry_run=True, registry_path=registry, ledger_path=ledger)
    report = aq.auto_quarantine({"alpha": "OK"}, threshold=3, dry_run=True, registry_path=registry, ledger_path=ledger)
    assert report["streak_reset"]
    assert "alpha" not in json.loads(ledger.read_text(encoding="utf-8"))


def test_quarantine_after_threshold_applied(registry, ledger):
    for _ in range(3):
        aq.auto_quarantine({"alpha": "BLOCKED"}, threshold=3, dry_run=False, registry_path=registry, ledger_path=ledger)
    data = json.loads(registry.read_text(encoding="utf-8"))
    assert "sources" in data and isinstance(data["sources"], list), "registry must stay a dict with .sources"
    alpha = next(e for e in data["sources"] if e["code"] == "alpha")
    assert alpha["enabled"] is False
    assert "AUTO-QUARANTINED" in alpha["notes"]


def test_disabled_sources_never_re_enable(registry, ledger):
    for _ in range(5):
        aq.auto_quarantine({"gamma": "EMPTY"}, threshold=3, dry_run=True, registry_path=registry, ledger_path=ledger)
    data = json.loads(registry.read_text(encoding="utf-8"))
    gamma = next(e for e in data["sources"] if e["code"] == "gamma")
    assert gamma["enabled"] is False  # still disabled, never auto re-enabled


def test_dry_run_does_not_write_registry(registry, ledger, tmp_path):
    orig = registry.read_text(encoding="utf-8")
    aq.auto_quarantine(
        {"alpha": "BLOCKED", "beta": "EMPTY", "gamma": "TIMEOUT"},
        threshold=1,
        dry_run=True,
        registry_path=registry,
        ledger_path=ledger,
    )
    assert registry.read_text(encoding="utf-8") == orig


def test_verdicts_from_canary_blob():
    blob = {"results": [{"code": "x", "status": "OK"}, {"code": "y", "status": "BLOCKED"}]}
    assert aq._verdicts_from_canary(blob) == {"x": "OK", "y": "BLOCKED"}
