"""Phase 3.3: guarded-pruning safety tests (no network; pure function)."""

from __future__ import annotations

import scripts.prune_unreferenced_hf_shards as m


def _manifest(rows=100, sources=None, unreferenced=None):
    sources = sources or {
        "a": {"last_path": "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet"},
        "b": {"last_path": "shards/source=b/dt=2027-01-01/part-3.parquet"},
    }
    return {
        "rows": rows,
        "sources": sources,
        "unreferenced_files": unreferenced
        or [
            "shards/source=a/dt=2026-12-31/part-0.parquet",  # superseded full
            "shards/source=a/dt=2026-12-30/part-20261230T000000Z.parquet",  # old increment
            "shards/source=b/dt=2026-12-31/part-0.parquet",
        ],
    }


def test_prune_deletes_superseded_referenced_source_files():
    d, refused = m.build_delete_set(_manifest())
    assert len(d) == 3
    assert all(p not in refused for p in d)
    assert "shards/source=a/dt=2026-12-31/part-0.parquet" in d


def test_prune_never_touches_current_last_path():
    manifest = _manifest()
    # currently-referenced path must not be deleted even if listed as unreferenced
    manifest["unreferenced_files"].append("shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet")
    d, refused = m.build_delete_set(manifest)
    assert "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet" in refused
    assert "shards/source=a/dt=2027-01-01/part-20270101T000000Z.parquet" not in d


def test_prune_refuses_source_not_in_release():
    manifest = _manifest()
    manifest["unreferenced_files"].append("shards/source=ghost/dt=2026-12-31/part-0.parquet")
    d, refused = m.build_delete_set(manifest)
    assert "shards/source=ghost/dt=2026-12-31/part-0.parquet" in refused


def test_prune_empty_corpus_deletes_nothing():
    manifest = _manifest(rows=0)
    d, refused = m.build_delete_set(manifest)
    assert d == []
    assert len(refused) == 3  # everything refused when corpus is empty


def test_prune_ignores_non_shard_trees():
    manifest = _manifest()
    manifest["unreferenced_files"].append("dumps/corpus_full.dump")
    d, refused = m.build_delete_set(manifest)
    assert "dumps/corpus_full.dump" in refused
    assert len(d) == 3  # the three real shard candidates still safe
