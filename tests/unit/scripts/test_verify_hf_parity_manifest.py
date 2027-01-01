"""Phase 3.4: manifest-driven parity selection tests (pure functions, no live HF)."""

from __future__ import annotations

import json
import pathlib

import scripts.verify_local_hf_parity as m


def _manifest_file(tmp_path: pathlib.Path) -> pathlib.Path:
    p = tmp_path / "release_manifest_test.json"
    p.write_text(
        json.dumps(
            {
                "rows": 950,
                "referenced_files": [
                    "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet",
                    "shards/source=b/dt=2027-01-01/part-3.parquet",
                ],
                "unreferenced_files": [
                    "shards/source=a/dt=2026-12-31/part-0.parquet",
                    "shards/source=c/dt=2026-12-31/part-0.parquet",
                ],
            }
        ),
        encoding="utf-8",
    )
    return p


def test_manifest_referenced_shards_parses(tmp_path):
    p = _manifest_file(tmp_path)
    refs, rows, unref = m._manifest_referenced_shards(p)
    assert len(refs) == 2
    assert refs[0].startswith("shards/source=a/")
    assert rows == 950
    assert unref == 2


class _FakeApi:
    def __init__(self, files):
        self.files = files

    def list_repo_files(self, repo, repo_type="dataset"):  # noqa: ARG002
        return self.files


def test_select_shards_without_manifest_lists_whole_tree():
    api = _FakeApi(["shards/source=a/dt=1/part-0.parquet", "state/schema.sql", "dumps/x.dump"])
    shards, note, rows = m._select_shards(api, None)
    assert shards == ["shards/source=a/dt=1/part-0.parquet"]
    assert note == ""
    assert rows == 0


def test_select_shards_with_manifest_uses_only_referenced(tmp_path):
    p = _manifest_file(tmp_path)
    api = _FakeApi(
        [
            "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet",
            "shards/source=b/dt=2027-01-01/part-3.parquet",
            "shards/source=a/dt=2026-12-31/part-0.parquet",  # referenced? no
        ]
    )
    shards, note, rows = m._select_shards(api, p)
    # only the two referenced files participate; the third is unreferenced
    assert shards == [
        "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet",
        "shards/source=b/dt=2027-01-01/part-3.parquet",
    ]
    assert rows == 950
    assert "unreferenced=2" in note


def test_select_shards_missing_manifest_raises(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError):
        m._select_shards(_FakeApi([]), tmp_path / "nope.json")


def test_read_shard_retries_transient_request_error(monkeypatch, tmp_path):
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq
    import requests.exceptions
    import scripts.verify_local_hf_parity as mod

    table = pa.table(
        {
            "source_job_id": ["1"],
            "posting_date": ["2027-01-01"],
            "description_en": ["hi"],
            "country_code": ["US"],
            "location_raw": ["X"],
        }
    )
    buf = io.BytesIO()
    pq.write_table(table, buf)
    data = buf.getvalue()

    class _Resp:
        ok = True
        content = data

        def raise_for_status(self):
            return None

    called = {"n": 0}

    def fake_get(url, timeout=120):  # noqa: ARG001
        called["n"] += 1
        if called["n"] == 1:
            raise requests.exceptions.ConnectionError("boom")
        return _Resp()

    monkeypatch.setattr(mod.requests, "get", fake_get)
    out = mod.read_shard("https://x/y.parquet", "shards/source=a/dt=1/part-0.parquet")
    assert called["n"] == 2  # first attempt failed, retried once
    assert out["source"] == ["a"]
