"""Phase 3.1: release manifest builder tests (no network; fakes Hub+DB)."""

from __future__ import annotations

from unittest.mock import patch

import scripts.publish_release_manifest as m

LEDGER = {
    "a": {
        "last_bytes": 100,
        "last_path": "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet",
        "last_rows": 5,
    },
    "b": {"last_bytes": 200, "last_path": "shards/source=b/dt=2027-01-01/part-3.parquet", "last_rows": 7},
}
FILES = [
    "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet",  # referenced increment
    "shards/source=a/dt=2026-12-31/part-0.parquet",  # unreferenced full
    "shards/source=b/dt=2027-01-01/part-3.parquet",  # referenced increment
    "shards/source=b/dt=2027-01-01/part-0.parquet",  # referenced? no: last_path is part-3
    "state/schema.sql",  # not a shard
]


def _fake_ledger(path):  # noqa: ARG001
    return LEDGER


def _fake_list(token):  # noqa: ARG001
    return FILES


def _fake_rows(dsn):  # noqa: ARG001
    return {"jobs": 950, "canonical_jobs": 900}


def _test_build(monkeypatch):
    # everything read via _download_ledger/_list_files/_db_rows (faked)
    with (
        patch.object(m, "_download_ledger", side_effect=_fake_ledger),
        patch.object(m, "_list_files", side_effect=_fake_list),
        patch.object(m, "_db_rows", side_effect=_fake_rows),
    ):
        return m.build(token=None, dsn="postgresql://x")


def test_manifest_shape(monkeypatch):
    manifest = _test_build(monkeypatch)
    assert manifest["rows"] == 950
    assert manifest["canonical_rows"] == 900
    assert manifest["schema_version"] == len(list(m.MIGRATIONS_DIR.glob("*.sql")))
    shard_files = {s["file"] for s in manifest["shards"]}
    assert shard_files == {
        "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet",
        "shards/source=a/dt=2026-12-31/part-0.parquet",
        "shards/source=b/dt=2027-01-01/part-3.parquet",
        "shards/source=b/dt=2027-01-01/part-0.parquet",
    }
    assert "state/schema.sql" not in shard_files


def test_manifest_kind_and_referenced(monkeypatch):
    manifest = _test_build(monkeypatch)
    by_file = {s["file"]: s for s in manifest["shards"]}
    assert by_file["shards/source=a/dt=2026-12-31/part-0.parquet"]["kind"] == "full"
    assert by_file["shards/source=a/dt=2026-12-31/part-0.parquet"]["referenced"] is False
    assert by_file["shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet"]["referenced"] is True
    # ledger copy
    assert manifest["sources"]["a"]["last_rows"] == 5
    assert manifest["sources"]["b"]["last_path"].endswith("part-3.parquet")


def test_manifest_reader_contract_present(monkeypatch):
    manifest = _test_build(monkeypatch)
    assert "reader_contract" in manifest
    assert "never glob shards/**/*" in manifest["reader_contract"]


def test_latest_manifest_lookup(tmp_path):
    (tmp_path / "release_manifest_2027-01-01.json").write_text("{}", encoding="utf-8")
    old = m.REPORTS_DIR
    m.REPORTS_DIR = tmp_path
    try:
        assert m.latest_manifest().name == "release_manifest_2027-01-01.json"
    finally:
        m.REPORTS_DIR = old


def test_pointer_names_snapshot_and_lists_parts(monkeypatch):
    manifest = _test_build(monkeypatch)
    ptr = m.build_pointer(manifest)
    assert ptr["current_release"] == manifest["snapshot_id"]
    assert ptr["rows"] == 950
    assert set(ptr["full_parts"]) == {
        "shards/source=a/dt=2026-12-31/part-0.parquet",
        "shards/source=b/dt=2027-01-01/part-0.parquet",
    }
    assert "part-20270101T000000Z.parquet" in ptr["increment_parts"][0]
    assert "manifest_file" in ptr
    assert "reader_contract" in ptr


def test_checksums_mode_hashes_referenced_files(monkeypatch):
    # fake the hasher; build must record sha256 only for referenced files
    monkeypatch.setattr(m, "_sha256", lambda repo, f, tok: f"sha-{f}")
    with (
        patch.object(m, "_download_ledger", side_effect=_fake_ledger),
        patch.object(m, "_list_files", side_effect=_fake_list),
        patch.object(m, "_db_rows", side_effect=_fake_rows),
    ):
        manifest = m.build(token=None, dsn="postgresql://x", checksums=True)
    assert "sha256_referenced" in manifest
    sha = manifest["sha256_referenced"]
    assert sha["shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet"].startswith("sha-")
    # every referenced file is hashed; every unreferenced one is not
    assert len(sha) == len(manifest["referenced_files"])
    for p in manifest["unreferenced_files"]:
        assert p not in sha
