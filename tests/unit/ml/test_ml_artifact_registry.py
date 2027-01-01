"""Phase 5.6: unit tests for the ML artifact registry (checksums + drift)."""

from __future__ import annotations

import hashlib
import json

from scripts.publish_ml_artifact_registry import (
    ARTIFACTS,
    build_registry,
    drift,
    scan_artifacts,
)


def _make_tree(tmp_path, artifacts=None) -> object:
    artifacts = artifacts or ARTIFACTS
    for rel, _kind in artifacts:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"artifact payload for {rel}", encoding="utf-8")
    return tmp_path


def test_registry_records_correct_sha256(tmp_path):
    root = _make_tree(tmp_path)
    reg = build_registry(root)
    assert reg["registry_schema"] == 1
    assert reg["artifact_version"]  # git short rev or unknown
    for rel, entry in reg["artifacts"].items():
        expected = hashlib.sha256((tmp_path / rel).read_bytes()).hexdigest()
        assert entry["sha256"] == expected
        assert entry["size"] == (tmp_path / rel).stat().st_size
        assert entry["kind"] is not None


def test_drift_empty_when_unchanged(tmp_path):
    root = _make_tree(tmp_path)
    old = build_registry(root)
    fresh = scan_artifacts(root)
    assert drift(old, fresh) == []


def test_drift_finds_content_change(tmp_path):
    root = _make_tree(tmp_path)
    old = build_registry(root)
    target = tmp_path / ARTIFACTS[0][0]
    target.write_bytes(b"tampered bytes" + target.read_bytes()[:10])
    fresh = scan_artifacts(root)
    findings = drift(old, fresh)
    assert any("CONTENT-CHANGED" in f or "SIZE-CHANGED" in f for f in findings)


def test_drift_finds_missing_and_new_unregistered(tmp_path):
    root = _make_tree(tmp_path)
    old = build_registry(root)

    (tmp_path / ARTIFACTS[1][0]).unlink()  # remove salary_benchmark.json
    fresh = scan_artifacts(root)
    assert any("MISSING" in f for f in drift(old, fresh))

    extra = tmp_path / "reports" / "ml_artifacts" / "surprise.joblib"
    extra.write_bytes(b"new artifact not in the registry")
    fresh2 = scan_artifacts(root)
    fresh2[str(extra.relative_to(tmp_path))] = {
        "kind": "model",
        "size": extra.stat().st_size,
        "sha256": "0" * 64,
        "mtime": "x",
    }
    assert any("NEW-UNREGISTERED" in f for f in drift(old, fresh2))


def test_registry_json_roundtrip_via_drift(tmp_path):
    root = _make_tree(tmp_path)
    reg = build_registry(root)
    assert drift(json.loads(json.dumps(reg)), scan_artifacts(root)) == []
