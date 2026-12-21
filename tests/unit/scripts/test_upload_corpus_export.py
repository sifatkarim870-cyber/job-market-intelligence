"""Unit tests for scripts/upload_corpus_export.py (P0.6 batched export)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import scripts.upload_corpus_export as mod


def _entry(source: str, rows: int = 2) -> dict:
    rel = f"shards/source={source}/dt=2026-12-21/part-1.parquet"
    return {
        "source": source,
        "rows": rows,
        "bytes": 8,
        "path": rel,
        "state": {
            "watermark": "2026-12-21T00:00:00+00:00",
            "last_rows": rows,
            "last_bytes": 8,
            "last_path": rel,
            "last_export_at": "2026-12-21T00:00:00+00:00",
            "oldest_first_scraped_in_shard": None,
        },
    }


def _write_bundle(root: Path, shard: int, entries: list[dict]) -> None:
    base = root / f"html-export-{shard}"
    base.mkdir(parents=True, exist_ok=True)
    lines = []
    for entry in entries:
        local = base / entry["path"]
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"PAR1fake")
        lines.append(json.dumps(entry))
    (base / "manifest.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


class _FakeApi:
    def __init__(self, fail_first: int = 0) -> None:
        self.calls: list[dict] = []
        self.fail_first = fail_first
        self.token = "test-token"

    def create_commit(self, **kwargs: object) -> None:
        self.calls.append(kwargs)
        if self.fail_first > 0:
            self.fail_first -= 1
            raise RuntimeError("429 Too Many Requests")


def test_collect_entries_reads_every_shard_bundle(tmp_path: Path) -> None:
    _write_bundle(tmp_path, 0, [_entry("glints"), _entry("remoteok", rows=3)])
    _write_bundle(tmp_path, 1, [])
    _write_bundle(tmp_path, 2, [_entry("wuzzuf")])

    entries = mod.collect_entries(tmp_path)

    assert sorted(e["source"] for e in entries) == ["glints", "remoteok", "wuzzuf"]
    assert all(Path(e["_local"]).is_file() for e in entries)


def test_collect_entries_rejects_duplicate_source(tmp_path: Path) -> None:
    _write_bundle(tmp_path, 0, [_entry("glints")])
    _write_bundle(tmp_path, 1, [_entry("glints")])

    with pytest.raises(ValueError, match="duplicate source"):
        mod.collect_entries(tmp_path)


def test_collect_entries_rejects_missing_shard_file(tmp_path: Path) -> None:
    _write_bundle(tmp_path, 0, [_entry("glints")])
    (tmp_path / "html-export-0" / _entry("glints")["path"]).unlink()

    with pytest.raises(FileNotFoundError):
        mod.collect_entries(tmp_path)


def _prepared_entries(tmp_path: Path, names: list[str]) -> list[dict]:
    entries = []
    for i, name in enumerate(names):
        entry = _entry(name, rows=i + 1)
        local = tmp_path / entry["path"]
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"x")
        entry["_local"] = str(local)
        entries.append(entry)
    return entries


def test_upload_entries_batches_and_updates_ledger(tmp_path: Path) -> None:
    entries = _prepared_entries(tmp_path, ["a", "b", "c"])
    state = {"existing": {"watermark": "keep"}}
    api = _FakeApi()

    summary = mod.upload_entries(api, "owner/repo", entries, state, tmp_path, batch_files=2)

    assert summary["commits"] == 2
    assert summary["errors"] == []
    assert summary["sources"] == 3
    assert summary["rows"] == 6
    assert len(api.calls) == 2
    # batch 1: two parquet files + ledger; batch 2: one parquet file + ledger
    first_ops = api.calls[0]["operations"]
    second_ops = api.calls[1]["operations"]
    assert len(first_ops) == 3
    assert len(second_ops) == 2
    assert [op.path_in_repo for op in second_ops].count("_export_state.json") == 1
    assert set(state) == {"existing", "a", "b", "c"}
    assert state["existing"] == {"watermark": "keep"}


def test_upload_entries_retries_429_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)
    entries = _prepared_entries(tmp_path, ["a"])
    api = _FakeApi(fail_first=1)

    summary = mod.upload_entries(api, "owner/repo", entries, {}, tmp_path, batch_files=10)

    assert summary["commits"] == 1
    assert summary["errors"] == []
    assert len(api.calls) == 2


def test_upload_entries_failure_leaves_ledger_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_is_retryable", lambda _exc: False)
    entries = _prepared_entries(tmp_path, ["a"])
    state = {"existing": {"watermark": "keep"}}
    api = _FakeApi(fail_first=1)

    summary = mod.upload_entries(api, "owner/repo", entries, state, tmp_path, batch_files=10)

    assert summary["commits"] == 0
    assert len(summary["errors"]) == 1
    assert state == {"existing": {"watermark": "keep"}}
