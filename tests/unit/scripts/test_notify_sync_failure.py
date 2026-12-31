"""Phase 0.6: sync-failure alert seed tests.

The nightly sync returns a single folded FINAL_RC; without alerting a non-zero
result was only visible in Task Scheduler + sync.log. These tests cover the
alert artifact write path and the "alerting never fails the sync" contract.
No network or DB is involved.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "notify_sync_failure.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("notify_sync_failure_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mod():
    return _load_module()


def test_build_payload_shape(mod):
    payload = mod.build_payload(rc=3, stage="export", details="see sync.log", stages={"merge": 0, "export": 1})
    assert payload["rc"] == 3
    assert payload["level"] == "ERROR"
    assert payload["stages"] == {"merge": 0, "export": 1}
    assert "Corpus sync FAILED" in payload["title"]


def test_parse_stages(mod):
    parsed = mod._stages("pull=0 parity=1 merge=0 export=1")
    assert parsed == {"pull": 0, "parity": 1, "merge": 0, "export": 1}


def test_write_alert_file_creates_json_and_md(mod, tmp_path):
    mod.ALERT_DIR = tmp_path
    payload = mod.build_payload(rc=2, stage="final", details="boom", stages={"merge": 1})
    path = mod.write_alert_file(payload)
    assert path.exists()
    assert path.name.startswith("SYNC_ALERT_")
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["rc"] == 2
    md = tmp_path / path.name.replace(".json", ".md")
    assert md.exists()
    assert "SYNC ALERT" in md.read_text(encoding="utf-8")


def test_main_rc_zero_is_noop(mod, tmp_path, capsys):
    mod.ALERT_DIR = tmp_path
    assert mod.main(["--rc", "0"]) == 0
    assert list(tmp_path.iterdir()) == []  # nothing written
    out = capsys.readouterr().out
    assert out == "" or "nothing" in out  # no alert emitted for success


def test_main_rc_nonzero_writes_alert(mod, tmp_path, capsys):
    mod.ALERT_DIR = tmp_path
    assert mod.main(["--rc", "1", "--rc-by-stage", "parity=1", "--details", "missing table"]) == 0
    files = list(tmp_path.iterdir())
    assert len(files) == 2
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["rc"] == 1
    assert "missing table" in payload["details"]


def test_newline_before_version_match(mod, tmp_path):
    """The cmd call passes per-stage codes; ensure round-trip of that format."""
    code_str = "pull=0 parity=1 merge=0 translate=0 sections=0 title=0 classify=0 skill=0 matview=0 export=1 monitor=0"
    parsed = mod._stages(code_str)
    assert parsed["export"] == 1 and parsed["parity"] == 1 and parsed["matview"] == 0
