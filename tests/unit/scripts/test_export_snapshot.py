"""Tests for the full-snapshot exporter (scripts/export_corpus_to_hf.py).

Local Postgres is the single database of record. CI writes to a throwaway
container, publishes shards, and those are merged into local before this
exporter runs. These tests pin the two safety properties that survive that
simplification:

  * an empty snapshot never deletes corpus shards;
  * only sources that were actually written this run are pruned.

They also assert that the removed second-database branch stays removed.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load_exporter():
    """Import scripts/export_corpus_to_hf.py by path."""
    path = ROOT / "scripts" / "export_corpus_to_hf.py"
    spec = importlib.util.spec_from_file_location("export_corpus_to_hf", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


exporter = _load_exporter()


class TestNoSecondDatabase:
    """The exporter reads one database. Guard against the union code returning."""

    def test_source_has_no_neon_references(self):
        text = (ROOT / "scripts" / "export_corpus_to_hf.py").read_text(encoding="utf-8")
        assert "neon" not in text.lower()

    def test_no_union_merge(self):
        assert not hasattr(exporter, "_merge_source")

    def test_no_local_only_delete_flag(self):
        text = (ROOT / "scripts" / "export_corpus_to_hf.py").read_text(encoding="utf-8")
        assert "allow-local-only-delete" not in text


class TestDeletableShards:
    OLD_GLINTS = "shards/source=glints/dt=2026-11-07/part-0.parquet"
    OLD_GLINTS_LOCAL = "shards_local/source=glints/dt=2026-11-07/part-0.parquet"
    OLD_REED = "shards/source=reed/dt=2026-11-07/part-0.parquet"

    def test_empty_snapshot_never_deletes(self):
        assert exporter.deletable_shards([self.OLD_GLINTS], ["glints"], set(), rows=0) == []

    def test_only_written_sources_are_pruned(self):
        existing = [self.OLD_GLINTS, self.OLD_REED, self.OLD_GLINTS_LOCAL, "dumps/full.dump"]
        assert exporter.deletable_shards(existing, ["glints"], set(), rows=100) == [
            self.OLD_GLINTS,
            self.OLD_GLINTS_LOCAL,
        ]

    def test_the_path_just_uploaded_is_never_deleted(self):
        uploaded = {"shards/source=glints/dt=2026-11-08/part-0.parquet"}
        existing = [*uploaded, self.OLD_GLINTS]
        assert exporter.deletable_shards(existing, ["glints"], uploaded, rows=100) == [self.OLD_GLINTS]

    def test_unknown_tree_is_ignored(self):
        existing = ["dumps/full.dump", "shards/source=glints/dt=2026-11-07/part-0.parquet"]
        assert exporter.deletable_shards(existing, ["glints"], set(), rows=100) == [self.OLD_GLINTS]

    def test_all_shards_for_a_written_source_are_candidates(self):
        existing = [
            "shards/source=glints/dt=2026-11-06/part-0.parquet",
            "shards/source=glints/dt=2026-11-07/part-0.parquet",
        ]
        assert exporter.deletable_shards(existing, ["glints"], set(), rows=10) == existing

    def test_unmerged_incremental_shard_is_protected(self):
        old_snapshot = "shards/source=glints/dt=2026-11-07/part-0.parquet"
        unmerged = "shards/source=glints/dt=2026-11-08/part-20261108T010000Z.parquet"
        merged = "shards/source=glints/dt=2026-11-07/part-20261107T230000Z.parquet"
        existing = [old_snapshot, unmerged, merged]
        assert exporter.deletable_shards(
            existing,
            ["glints"],
            set(),
            rows=10,
            merged={merged},
        ) == [old_snapshot, merged]


def test_export_source_defaults_to_ci_provenance():
    from job_market_intel.corpus.shard_export import SHARD_COLUMNS, to_arrow

    row = tuple([None] * len(SHARD_COLUMNS))
    table = to_arrow([row], "ci")
    assert table.column("origin").to_pylist() == ["ci"]


# ---------------------------------------------------------------------------
# P0.10 - export state consistency before superseded-shard deletion
# ---------------------------------------------------------------------------


def _shard_tuple(code: str, index: int, *, first: datetime | None = None) -> tuple:
    from job_market_intel.corpus.shard_export import SHARD_COLUMNS

    row: list[object] = [None] * len(SHARD_COLUMNS)
    row[SHARD_COLUMNS.index("source_job_id")] = str(index)
    row[SHARD_COLUMNS.index("source_code")] = code
    row[SHARD_COLUMNS.index("posting_date")] = "2026-12-01"
    row[SHARD_COLUMNS.index("first_scraped_at")] = first
    return tuple(row)


def _parquet_bytes(code: str, rows: int) -> bytes:
    from job_market_intel.corpus.shard_export import to_arrow

    table = to_arrow([_shard_tuple(code, i) for i in range(rows)], "local")
    buf = io.BytesIO()
    pq.write_table(table, buf, compression="snappy")
    return buf.getvalue()


class _FakeBuildConn:
    def __init__(self, rows: list[tuple]):
        self.rows = rows
        self.sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execution_options(self, **kwargs: object):
        return self

    def execute(self, statement: object):
        self.sql = str(statement)
        return iter(self.rows)


class _FakeBuildEngine:
    def __init__(self, rows: list[tuple]):
        self.conn = _FakeBuildConn(rows)

    def connect(self):
        return self.conn


def test_build_writes_snapshot_shards_and_state_records(tmp_path: Path):
    from job_market_intel.corpus.shard_export import SHARD_COLUMNS

    first = datetime(2026, 11, 1, 10, tzinfo=UTC)
    wm1 = datetime(2026, 12, 1, 10, tzinfo=UTC)
    wm2 = datetime(2026, 12, 2, 10, tzinfo=UTC)
    engine = _FakeBuildEngine(
        [
            (*_shard_tuple("glints", 1, first=first), wm1),
            (*_shard_tuple("glints", 2, first=first), wm2),
            (*_shard_tuple("reed", 1, first=first), wm1),
        ]
    )

    total_rows, total_bytes, records = exporter.build(engine, tmp_path, "2026-12-22")

    assert total_rows == 3
    assert set(records) == {"glints", "reed"}
    assert records["glints"]["last_path"] == "shards/source=glints/dt=2026-12-22/part-0.parquet"
    assert records["glints"]["last_rows"] == 2
    assert records["glints"]["watermark"] == wm2.isoformat()
    assert records["glints"]["oldest_first_scraped_in_shard"] == str(first)
    assert records["glints"]["last_export_at"]
    assert records["glints"]["last_bytes"] == (tmp_path / records["glints"]["last_path"]).stat().st_size
    assert records["reed"]["last_rows"] == 1
    assert "_watermark" in engine.conn.sql
    assert "COALESCE(j.updated_at, j.created_at)" in engine.conn.sql

    shard_rows = 0
    for record in records.values():
        table = pq.read_table(tmp_path / record["last_path"])
        assert table.num_rows == record["last_rows"]
        assert table.column_names == [*SHARD_COLUMNS, "origin"]
        shard_rows += pq.read_metadata(tmp_path / record["last_path"]).num_rows
    assert shard_rows == total_rows == sum(r["last_rows"] for r in records.values())
    assert total_bytes == sum(r["last_bytes"] for r in records.values())


def test_reconcile_state_overwrites_keeps_repairs_drops_and_adopts():
    legacy = "shards/source=legacy/dt=2026-12-21/part-0.parquet"
    stale_new = "shards/source=stale/dt=2026-12-21/part-0.parquet"
    orphan = "shards/source=orphan/dt=2026-12-07/part-20261207T000000Z.parquet"
    old_glints = "shards/source=glints/dt=2026-12-20/part-20261220T000000Z.parquet"
    missing_stale = "shards/source=stale/dt=2026-12-07/part-20261207T000000Z.parquet"
    existing = {
        "glints": {"last_path": old_glints, "last_rows": 2, "watermark": "old"},
        "legacy": {"last_path": legacy, "last_rows": 3, "watermark": "keep"},
        "stale": {"last_path": missing_stale, "last_rows": 99, "watermark": "stale-wm"},
        "dead": {"last_path": "shards/source=dead/dt=2026-12-01/part-0.parquet", "last_rows": 1},
    }
    new_glints = {"last_path": "shards/source=glints/dt=2026-12-22/part-0.parquet", "last_rows": 2}
    records = {"glints": new_glints}
    repo_files = [
        old_glints,
        "shards/source=glints/dt=2026-12-22/part-0.parquet",
        legacy,
        stale_new,
        orphan,
        "README.md",
    ]
    meta = {stale_new: (4, 400), orphan: (7, 700)}

    state = exporter.reconcile_state(
        existing,
        records,
        repo_files,
        inspect_shard=lambda path: meta.get(path, (0, None)),
    )

    assert state["glints"] == new_glints
    assert state["legacy"] == existing["legacy"]
    assert state["stale"]["last_path"] == stale_new
    assert state["stale"]["last_rows"] == 4
    assert state["stale"]["last_bytes"] == 400
    assert state["stale"]["watermark"] == "stale-wm"
    assert "dead" not in state
    assert state["orphan"]["last_path"] == orphan
    assert state["orphan"]["last_rows"] == 7
    assert all(entry["last_path"] in repo_files for entry in state.values())


def test_verify_state_reports_missing_paths_wrong_rows_and_snapshot_sum():
    good_path = "shards/source=glints/dt=2026-12-22/part-0.parquet"
    records = {"glints": {"last_path": good_path, "last_rows": 2}}
    state = {"glints": dict(records["glints"])}

    assert exporter.verify_state(state, [good_path], snapshot_records=records, inspect_shard=lambda _: (2, 10)) == []

    missing = exporter.verify_state(
        {"dead": {"last_path": "shards/source=dead/dt=2026-12-01/part-0.parquet", "last_rows": 1}},
        [good_path],
        inspect_shard=lambda _: (1, 10),
    )
    assert any("missing on HF" in problem for problem in missing)

    wrong_rows = exporter.verify_state(state, [good_path], inspect_shard=lambda _: (5, 10))
    assert any("last_rows=2" in problem and "5 rows" in problem for problem in wrong_rows)

    wrong_sum = exporter.verify_state(
        {"glints": {"last_path": good_path, "last_rows": 1}},
        [good_path],
        snapshot_records=records,
        inspect_shard=lambda _: (1, 10),
    )
    assert any("snapshot last_rows sum 1 != snapshot shard rows 2" in problem for problem in wrong_sum)

    missing_snapshot = exporter.verify_state({}, [good_path], snapshot_records=records)
    assert any("snapshot source(s) missing from state" in problem for problem in missing_snapshot)

    malformed = exporter.verify_state({"glints": "not-a-dict"}, [good_path], snapshot_records=records)
    assert any("ledger entry is not an object" in problem for problem in malformed)
    assert any("glints: state entry is not an object" in problem for problem in malformed)
    no_rows = exporter.verify_state(
        {"glints": {"last_path": good_path}},
        [good_path],
        snapshot_records=records,
        inspect_shard=lambda _: (2, 10),
    )
    assert any("glints: invalid last_rows" in problem for problem in no_rows)
    assert any("glints: state last_rows does not match snapshot shard" in problem for problem in no_rows)


class _FakeHubApi:
    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self.token = "test-token"
        self.events: list[tuple] = []
        self.fail_state_commit = False
        self.drop_upload_source: str | None = None
        self.tamper_delete_path: str | None = None

    def list_repo_files(self, repo_id: str, repo_type: str = "dataset") -> list[str]:
        self.events.append(("list", len(self.files)))
        return sorted(self.files)

    def upload_large_folder(self, **kwargs: object) -> None:
        root = Path(str(kwargs["folder_path"]))
        uploaded: list[str] = []
        for path in sorted(root.rglob("*.parquet")):
            rel = path.relative_to(root).as_posix()
            if self.drop_upload_source and f"source={self.drop_upload_source}/" in rel:
                continue
            self.files[rel] = path.read_bytes()
            uploaded.append(rel)
        self.events.append(("upload", uploaded))

    def create_commit(
        self,
        *,
        repo_id: str,
        repo_type: str,
        commit_message: str,
        operations: list[object],
    ) -> None:
        names = [op.path_in_repo for op in operations]  # type: ignore[attr-defined]
        if names == ["_export_state.json"] and self.fail_state_commit:
            self.events.append(("state_commit_failed", names))
            raise RuntimeError("simulated state commit failure")
        for op, name in zip(operations, names, strict=True):
            if hasattr(op, "path_or_fileobj"):
                self.files[name] = Path(op.path_or_fileobj).read_bytes()  # type: ignore[attr-defined]
            else:
                self.files.pop(name, None)
        kind = "state_commit" if names == ["_export_state.json"] else "delete_commit"
        if kind == "delete_commit" and self.tamper_delete_path:
            self.files.pop(self.tamper_delete_path, None)
        self.events.append((kind, names))


def _p010_fixture():
    old_glints = "shards/source=glints/dt=2026-12-20/part-20261220T000000Z.parquet"
    legacy = "shards/source=legacy/dt=2026-12-21/part-0.parquet"
    missing_stale = "shards/source=stale/dt=2026-12-07/part-20261207T000000Z.parquet"
    stale_new = "shards/source=stale/dt=2026-12-21/part-0.parquet"
    orphan = "shards/source=orphan/dt=2026-12-07/part-20261207T000000Z.parquet"
    files = {
        old_glints: _parquet_bytes("glints", 2),
        legacy: _parquet_bytes("legacy", 3),
        stale_new: _parquet_bytes("stale", 4),
        orphan: _parquet_bytes("orphan", 7),
        "dumps/full.dump": b"dump bytes",
        "_export_state.json": b"{}",
    }
    state = {
        "glints": {"last_path": old_glints, "last_rows": 2, "watermark": "old-wm"},
        "legacy": {"last_path": legacy, "last_rows": 3, "watermark": "legacy-wm"},
        "stale": {"last_path": missing_stale, "last_rows": 99, "watermark": "stale-wm"},
        "dead": {"last_path": "shards/source=dead/dt=2026-12-01/part-0.parquet", "last_rows": 1},
    }
    paths = {"old_glints": old_glints, "legacy": legacy, "stale_new": stale_new, "orphan": orphan}
    return state, files, paths


def _patch_fake_export(monkeypatch: pytest.MonkeyPatch, initial_state: dict, files: dict[str, bytes], **fake_kwargs):
    import huggingface_hub

    from job_market_intel.corpus.shard_export import to_arrow

    fake = _FakeHubApi(files)
    fake.fail_state_commit = bool(fake_kwargs.get("fail_state_commit", False))
    fake.drop_upload_source = fake_kwargs.get("drop_upload_source")
    built: dict = {}

    def fake_build(engine, work, dt_partition):
        records = {}
        total_rows = total_bytes = 0
        for code, n in (("glints", 2), ("reed", 5)):
            rel = f"shards/source={code}/dt={dt_partition}/part-0.parquet"
            out = work / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(to_arrow([_shard_tuple(code, i) for i in range(n)], "local"), out, compression="snappy")
            size = out.stat().st_size
            records[code] = {
                "watermark": "2026-12-22T00:00:00+00:00",
                "last_rows": n,
                "last_bytes": size,
                "last_path": rel,
                "last_export_at": datetime.now(UTC).isoformat(),
                "oldest_first_scraped_in_shard": None,
            }
            total_rows += n
            total_bytes += size
        built["records"] = records
        return total_rows, total_bytes, records

    def fake_inspect(token, repo_id, path):
        data = fake.files[path]
        return pq.ParquetFile(io.BytesIO(data)).metadata.num_rows, len(data)

    monkeypatch.setattr(exporter, "build", fake_build)
    monkeypatch.setattr(exporter, "local_token", lambda: "test-token")
    monkeypatch.setattr(exporter, "create_engine", lambda dsn: object())
    monkeypatch.setattr(exporter, "source_change_summary", lambda engine: {})
    monkeypatch.setattr(
        exporter,
        "merged_shard_paths",
        lambda engine: {"shards/source=glints/dt=2026-12-20/part-20261220T000000Z.parquet"},
    )
    monkeypatch.setattr(exporter, "check_against_database", lambda rows, engine: None)
    monkeypatch.setattr(exporter, "read_state_strict", lambda api, repo: copy.deepcopy(initial_state))
    monkeypatch.setattr(exporter, "_inspect_remote_shard", fake_inspect)
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda token=None: fake)
    return fake, built


def test_main_commits_state_before_deleting_and_keeps_invariants(monkeypatch: pytest.MonkeyPatch):
    initial_state, files, paths = _p010_fixture()
    fake, built = _patch_fake_export(monkeypatch, initial_state, files)

    assert exporter.main([]) == 0

    final_state = json.loads(fake.files["_export_state.json"].decode("utf-8"))
    assert set(final_state) == {"glints", "reed", "legacy", "stale", "orphan"}
    assert final_state["glints"] == built["records"]["glints"]
    assert final_state["reed"] == built["records"]["reed"]
    assert final_state["legacy"] == initial_state["legacy"]
    assert final_state["stale"]["last_path"] == paths["stale_new"]
    assert final_state["stale"]["last_rows"] == 4
    assert final_state["stale"]["watermark"] == "stale-wm"
    assert final_state["orphan"]["last_path"] == paths["orphan"]
    assert final_state["orphan"]["last_rows"] == 7
    assert "dead" not in final_state

    assert all(entry["last_path"] in fake.files for entry in final_state.values())
    shard_files = [p for p in fake.files if p.startswith("shards/") and p.endswith(".parquet")]
    assert set(shard_files) == {entry["last_path"] for entry in final_state.values()}
    total_shard_rows = sum(pq.ParquetFile(io.BytesIO(fake.files[p])).metadata.num_rows for p in shard_files)
    assert total_shard_rows == sum(entry["last_rows"] for entry in final_state.values()) == 21
    assert paths["old_glints"] not in fake.files
    assert "dumps/full.dump" in fake.files

    event_kinds = [event[0] for event in fake.events]
    state_idx = event_kinds.index("state_commit")
    delete_idx = event_kinds.index("delete_commit")
    assert state_idx < delete_idx
    assert fake.events[delete_idx][1] == [paths["old_glints"]]
    # P2.2: the repository is re-listed after deletion and the committed
    # ledger is re-verified against the surviving siblings.
    assert event_kinds[-1] == "list"
    assert event_kinds.count("list") == 2


def test_main_does_not_delete_when_state_commit_fails(monkeypatch: pytest.MonkeyPatch):
    initial_state, files, paths = _p010_fixture()
    fake, _ = _patch_fake_export(monkeypatch, initial_state, files, fail_state_commit=True)

    with pytest.raises(RuntimeError, match="simulated state commit failure"):
        exporter.main([])

    assert paths["old_glints"] in fake.files
    assert fake.files["_export_state.json"] == b"{}"
    assert not any(event[0] == "delete_commit" for event in fake.events)


def test_main_does_not_commit_or_delete_when_upload_missing(monkeypatch: pytest.MonkeyPatch):
    initial_state, files, paths = _p010_fixture()
    fake, _ = _patch_fake_export(monkeypatch, initial_state, files, drop_upload_source="reed")

    with pytest.raises(RuntimeError, match="missing on HF after upload"):
        exporter.main([])

    assert paths["old_glints"] in fake.files
    assert fake.files["_export_state.json"] == b"{}"
    assert not any(event[0] in ("state_commit", "delete_commit") for event in fake.events)


def test_read_state_strict_missing_file_is_empty_and_429_retries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import huggingface_hub
    from huggingface_hub.errors import EntryNotFoundError

    class _Api:
        token = "test-token"

    monkeypatch.setattr(
        huggingface_hub,
        "hf_hub_download",
        lambda **kwargs: (_ for _ in ()).throw(EntryNotFoundError("404 missing")),
    )
    assert exporter.read_state_strict(_Api(), "repo") == {}

    state_file = tmp_path / "_export_state.json"
    state_file.write_text(json.dumps({"glints": {"last_rows": 2}}), encoding="utf-8")
    calls = {"n": 0}

    def flaky(**kwargs: object) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("429 Too Many Requests")
        return str(state_file)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", flaky)
    monkeypatch.setattr(exporter.time, "sleep", lambda _seconds: None)
    assert exporter.read_state_strict(_Api(), "repo") == {"glints": {"last_rows": 2}}
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# P2.1 - incremental export: dirty-source tracking and row parity
# ---------------------------------------------------------------------------


def _wm(dt: datetime) -> str:
    return dt.isoformat()


T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
T1 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def _ledger_entry(code: str, watermark: str | None, rows: int = 10, path: str | None = None) -> dict:
    return {
        "watermark": watermark,
        "last_rows": rows,
        "last_bytes": 1,
        "last_path": path or f"shards/source={code}/dt=2026-12-20/part-0.parquet",
        "last_export_at": "2026-12-20T00:00:00+00:00",
    }


def _current(code: str, watermark: datetime, rows: int = 10) -> dict:
    return {code: {"watermark": watermark, "rows": rows}}


class TestIncrementalPlan:
    def test_source_without_ledger_entry_is_dirty(self):
        dirty, notes = exporter.incremental_plan(
            _current("a", T1), {}, ["shards/source=a/dt=2026-12-20/part-0.parquet"]
        )
        assert dirty == ["a"]
        assert any("no ledger entry" in n for n in notes)

    def test_advanced_watermark_is_dirty(self):
        ledger = {"a": _ledger_entry("a", _wm(T0))}
        dirty, _ = exporter.incremental_plan(_current("a", T1), ledger, [ledger["a"]["last_path"]])
        assert dirty == ["a"]

    def test_unchanged_source_is_clean(self):
        ledger = {"a": _ledger_entry("a", _wm(T1), rows=10)}
        dirty, _ = exporter.incremental_plan(_current("a", T1, rows=10), ledger, [ledger["a"]["last_path"]])
        assert dirty == []

    def test_dangling_last_path_is_dirty(self):
        ledger = {"a": _ledger_entry("a", _wm(T0))}
        dirty, notes = exporter.incremental_plan(_current("a", T0), ledger, ["other.parquet"])
        assert dirty == ["a"]
        assert any("missing on HF" in n for n in notes)

    def test_missing_ledger_watermark_is_dirty(self):
        ledger = {"a": _ledger_entry("a", None)}
        dirty, _ = exporter.incremental_plan(_current("a", T1), ledger, [ledger["a"]["last_path"]])
        assert dirty == ["a"]

    def test_local_rows_exceeding_ledger_is_dirty(self):
        ledger = {"a": _ledger_entry("a", _wm(T0), rows=5)}
        dirty, notes = exporter.incremental_plan(_current("a", T0, rows=6), ledger, [ledger["a"]["last_path"]])
        assert dirty == ["a"]
        assert any("exceed ledger" in n for n in notes)

    def test_source_with_no_local_rows_is_not_dirty(self):
        ledger = {"z": _ledger_entry("z", _wm(T1), rows=10)}
        dirty, notes = exporter.incremental_plan({}, ledger, [ledger["z"]["last_path"]])
        assert dirty == []
        assert any("no local rows" in n for n in notes)

    def test_dirty_output_is_sorted(self):
        ledger = {"b": _ledger_entry("b", _wm(T0)), "a": _ledger_entry("a", _wm(T0))}
        current = {"a": _current("a", T1)["a"], "b": _current("b", T1)["b"]}
        current = {k: {"watermark": T1, "rows": 10} for k in current}
        dirty, _ = exporter.incremental_plan(current, ledger, [ledger["a"]["last_path"], ledger["b"]["last_path"]])
        assert dirty == ["a", "b"]

    def test_parse_watermark_handles_z_offsets_and_naive(self):
        assert exporter._parse_watermark("2026-12-20T12:00:00Z") == T0
        assert exporter._parse_watermark("2026-12-20T12:00:00+00:00") == T0
        assert exporter._parse_watermark("2026-12-20T12:00:00") == T0
        assert exporter._parse_watermark(None) is None
        assert exporter._parse_watermark("not-a-date") is None

    def test_change_sql_watermark_expression_cannot_drift(self):
        from job_market_intel.corpus.shard_export import WATERMARK_EXPR

        assert "COALESCE(j.updated_at, j.created_at)" in exporter._CHANGE_SUMMARY_SQL
        assert WATERMARK_EXPR == "COALESCE(j.updated_at, j.created_at)"


class TestParityProblems:
    def test_written_sources_exact(self):
        written = {"a": {"last_rows": 10}}
        db = {"a": {"rows": 10, "watermark": T1}}
        state = {"a": {"last_rows": 10}}
        assert exporter.parity_problems(written, db, state) == ([], [])

    def test_written_row_drift_is_a_warning_not_fatal(self):
        # The corpus is live: rows can land between the change summary and the
        # build, so drift on a just-written source warns (ships next run)
        # instead of failing the export.
        written = {"a": {"last_rows": 10}}
        db = {"a": {"rows": 12, "watermark": T1}}
        state = {"a": {"last_rows": 10}}
        problems, warnings = exporter.parity_problems(written, db, state)
        assert problems == []
        assert any("grew after build" in w or "not yet shipped" in w for w in warnings)

    def test_unwritten_source_with_more_local_rows_is_fatal(self):
        db = {"a": {"rows": 12, "watermark": T1}}
        state = {"a": {"last_rows": 10}}
        problems, _ = exporter.parity_problems({}, db, state)
        assert any("exceed ledger" in p for p in problems)

    def test_unwritten_source_with_more_ledger_rows_warns_unmerged_ci(self):
        db = {"a": {"rows": 10, "watermark": T1}}
        state = {"a": {"last_rows": 12}}
        problems, warnings = exporter.parity_problems({}, db, state)
        assert problems == []
        assert any("unmerged CI shard" in w for w in warnings)

    def test_total_ledger_below_local_is_fatal(self):
        db = {"a": {"rows": 10, "watermark": T1}}
        state = {"b": {"last_rows": 8}}
        problems, _ = exporter.parity_problems({}, db, state)
        assert any("ledger sum 8 < local total 10" in p for p in problems)


# ---------------------------------------------------------------------------
# P2.1 - end-to-end: an incremental main run uploads only the dirty source
# ---------------------------------------------------------------------------


def _patch_incremental_export(monkeypatch: pytest.MonkeyPatch, initial_ledger: dict, files: dict[str, bytes]):
    """Like ``_patch_fake_export`` but honours ``build(codes=...)`` and a real
    change summary so only the dirty source is uploaded."""
    import huggingface_hub

    from job_market_intel.corpus.shard_export import to_arrow

    fake = _FakeHubApi(files)
    built: dict = {}

    def fake_build(engine, work, dt_partition, codes=None):
        rows = {"glints": 2, "reed": 5}
        records = {}
        total_rows = total_bytes = 0
        for code, n in rows.items():
            if codes is not None and code not in codes:
                continue
            rel = f"shards/source={code}/dt={dt_partition}/part-0.parquet"
            out = work / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(to_arrow([_shard_tuple(code, i) for i in range(n)], "local"), out, compression="snappy")
            size = out.stat().st_size
            records[code] = {
                "watermark": "2026-12-22T00:00:00+00:00",
                "last_rows": n,
                "last_bytes": size,
                "last_path": rel,
                "last_export_at": datetime.now(UTC).isoformat(),
                "oldest_first_scraped_in_shard": None,
            }
            total_rows += n
            total_bytes += size
        built["records"] = records
        built["codes"] = set(codes or [])
        return total_rows, total_bytes, records

    def fake_summary(engine) -> dict:
        # glints advanced past its ledger watermark; reed unchanged.
        return {"glints": {"watermark": T2, "rows": 2}, "reed": {"watermark": T1, "rows": 5}}

    monkeypatch.setattr(exporter, "build", fake_build)
    monkeypatch.setattr(exporter, "local_token", lambda: "test-token")
    monkeypatch.setattr(exporter, "create_engine", lambda dsn: object())
    monkeypatch.setattr(exporter, "source_change_summary", fake_summary)
    monkeypatch.setattr(exporter, "read_state_strict", lambda api, repo: copy.deepcopy(initial_ledger))
    monkeypatch.setattr(
        exporter,
        "merged_shard_paths",
        lambda engine: {"shards/source=glints/dt=2026-12-20/part-20261220T000000Z.parquet"},
    )
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda token=None: fake)
    return fake, built


def test_main_incremental_uploads_only_the_dirty_source(monkeypatch: pytest.MonkeyPatch):
    old_glints = "shards/source=glints/dt=2026-12-20/part-0.parquet"
    old_reed = "shards/source=reed/dt=2026-12-20/part-0.parquet"
    files = {
        old_glints: _parquet_bytes("glints", 2),
        old_reed: _parquet_bytes("reed", 5),
        "dumps/full.dump": b"dump bytes",
        "_export_state.json": b"{}",
    }
    ledger = {
        "glints": _ledger_entry("glints", _wm(T0), rows=2, path=old_glints),
        "reed": _ledger_entry("reed", _wm(T1), rows=5, path=old_reed),
    }
    fake, built = _patch_incremental_export(monkeypatch, ledger, files)

    assert exporter.main(["--incremental"]) == 0

    # only the dirty source was built/uploaded
    assert built["codes"] == {"glints"}
    final_state = json.loads(fake.files["_export_state.json"].decode("utf-8"))
    assert final_state["glints"]["last_path"] == built["records"]["glints"]["last_path"]
    assert final_state["reed"] == ledger["reed"]  # untouched
    shard_new = built["records"]["glints"]["last_path"]
    assert shard_new in fake.files
    assert old_glints not in fake.files  # superseded snapshot pruned
    assert old_reed in fake.files  # unmodified source's shard kept

    # parity: ledger rows == local rows for both sources
    problems, warnings = exporter.parity_problems(
        built["records"], {"glints": {"rows": 2}, "reed": {"rows": 5}}, final_state
    )
    assert problems == []


def test_main_incremental_nothing_dirty_does_no_writes(monkeypatch: pytest.MonkeyPatch):
    old_glints = "shards/source=glints/dt=2026-12-20/part-0.parquet"
    files = {
        old_glints: _parquet_bytes("glints", 2),
        "dumps/full.dump": b"dump bytes",
        "_export_state.json": b"{}",
    }
    ledger = {"glints": _ledger_entry("glints", _wm(T1), rows=2, path=old_glints)}
    fake, built = _patch_incremental_export(monkeypatch, ledger, files)
    # fake_summary reports reed unchanged watermark T1; to make NOTHING dirty,
    # point the summary at only the unchanged source.
    monkeypatch.setattr(exporter, "source_change_summary", lambda engine: {"glints": {"watermark": T1, "rows": 2}})

    assert exporter.main(["--incremental"]) == 0

    assert built == {}  # build never ran
    assert fake.files["_export_state.json"] == b"{}"
    assert not any(event[0] in ("upload", "state_commit", "delete_commit") for event in fake.events)


# ---------------------------------------------------------------------------
# P2.2 - atomic ledger invariants and the delete guard
# ---------------------------------------------------------------------------


def test_verify_state_rejects_duplicate_last_path():
    path = "shards/source=glints/dt=2026-12-22/part-0.parquet"
    state = {
        "glints": {"last_path": path, "last_rows": 2},
        "glints_copy": {"last_path": path, "last_rows": 2},
    }
    problems = exporter.verify_state(state, [path], inspect_shard=lambda _: (2, 10))
    assert any("glints_copy" in p and "already used by 'glints'" in p for p in problems)


def test_verify_state_rejects_cross_source_last_path():
    path = "shards/source=glints/dt=2026-12-22/part-0.parquet"
    problems = exporter.verify_state({"reed": {"last_path": path, "last_rows": 2}}, [path])
    assert any("reed" in p and "belongs to source 'glints'" in p for p in problems)


def test_verify_state_rejects_uncovered_shard_source():
    covered = "shards/source=glints/dt=2026-12-22/part-0.parquet"
    stray = "shards/source=orphan/dt=2026-12-22/part-0.parquet"
    state = {"glints": {"last_path": covered, "last_rows": 2}}
    problems = exporter.verify_state(state, [covered, stray])
    assert any("1 shard source(s) absent from ledger" in p and "orphan" in p for p in problems)


def test_verify_state_checks_sum_last_rows_equals_shard_rows():
    a = "shards/source=glints/dt=2026-12-22/part-0.parquet"
    b = "shards/source=reed/dt=2026-12-22/part-0.parquet"
    state = {
        "glints": {"last_path": a, "last_rows": 2},
        "reed": {"last_path": b, "last_rows": 3},
    }
    rows = {a: 2, b: 4}
    problems = exporter.verify_state(state, [a, b], inspect_shard=lambda p: (rows[p], 10))
    assert any("reed: last_rows=3" in p and "holds 4 rows" in p for p in problems)
    assert any("last_rows sum 5 != shard rows 6 over 2 inspected shard(s)" in p for p in problems)


def test_verify_state_inspect_codes_limits_deep_reads():
    a = "shards/source=glints/dt=2026-12-22/part-0.parquet"
    b = "shards/source=reed/dt=2026-12-22/part-0.parquet"
    state = {
        "glints": {"last_path": a, "last_rows": 2},
        "reed": {"last_path": b, "last_rows": 3},
    }
    inspected: list[str] = []

    def inspect(path: str) -> tuple[int, int | None]:
        inspected.append(path)
        return (2, 10) if path == a else (99, 10)

    problems = exporter.verify_state(state, [a, b], inspect_shard=inspect, inspect_codes={"glints"})
    assert inspected == [a]
    assert problems == []


def test_main_refuses_to_delete_a_shard_named_by_the_new_ledger(monkeypatch: pytest.MonkeyPatch):
    initial_state, files, paths = _p010_fixture()
    fake, _ = _patch_fake_export(monkeypatch, initial_state, files)
    monkeypatch.setattr(exporter, "deletable_shards", lambda *args, **kwargs: [paths["legacy"]])

    with pytest.raises(RuntimeError, match="refusing to delete 1 shard"):
        exporter.main([])

    assert paths["legacy"] in fake.files
    assert fake.files["_export_state.json"] == b"{}"
    assert not any(event[0] in ("state_commit", "delete_commit") for event in fake.events)


def test_main_post_delete_verification_catches_a_deleted_ledger_shard(monkeypatch: pytest.MonkeyPatch):
    initial_state, files, paths = _p010_fixture()
    fake, _ = _patch_fake_export(monkeypatch, initial_state, files)
    fake.tamper_delete_path = paths["legacy"]

    with pytest.raises(RuntimeError, match="post-delete state invariant failed") as excinfo:
        exporter.main([])

    assert "legacy" in str(excinfo.value)
    assert paths["legacy"] not in fake.files  # the simulated bad delete did happen
    kinds = [event[0] for event in fake.events]
    # ledger was committed before the deletion started, and state was not re-committed after it
    assert kinds.index("state_commit") < kinds.index("delete_commit")
    assert kinds.count("state_commit") == 1
    assert kinds[-1] == "list"
