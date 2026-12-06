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

import importlib.util
from pathlib import Path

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
        assert (
            exporter.deletable_shards(
                [self.OLD_GLINTS], ["glints"], set(), rows=0
            )
            == []
        )

    def test_only_written_sources_are_pruned(self):
        existing = [self.OLD_GLINTS, self.OLD_REED, self.OLD_GLINTS_LOCAL, "dumps/full.dump"]
        assert exporter.deletable_shards(
            existing, ["glints"], set(), rows=100
        ) == [self.OLD_GLINTS, self.OLD_GLINTS_LOCAL]

    def test_the_path_just_uploaded_is_never_deleted(self):
        uploaded = {"shards/source=glints/dt=2026-11-08/part-0.parquet"}
        existing = [*uploaded, self.OLD_GLINTS]
        assert exporter.deletable_shards(
            existing, ["glints"], uploaded, rows=100
        ) == [self.OLD_GLINTS]

    def test_unknown_tree_is_ignored(self):
        existing = ["dumps/full.dump", "shards/source=glints/dt=2026-11-07/part-0.parquet"]
        assert exporter.deletable_shards(
            existing, ["glints"], set(), rows=100
        ) == [self.OLD_GLINTS]

    def test_all_shards_for_a_written_source_are_candidates(self):
        existing = [
            "shards/source=glints/dt=2026-11-06/part-0.parquet",
            "shards/source=glints/dt=2026-11-07/part-0.parquet",
        ]
        assert exporter.deletable_shards(
            existing, ["glints"], set(), rows=10
        ) == existing


def test_export_source_defaults_to_ci_provenance():
    from job_market_intel.corpus.shard_export import SHARD_COLUMNS, to_arrow

    row = tuple([None] * len(SHARD_COLUMNS))
    table = to_arrow([row], "ci")
    assert table.column("origin").to_pylist() == ["ci"]