"""Unit tests for scripts/run_html_shard.py."""

from __future__ import annotations

import pytest
from scripts.run_html_shard import select_shard_sources


def test_select_shard_sources_partitions_evenly() -> None:
    sources = [{"code": f"site_{i}", "group": "html", "enabled": True} for i in range(10)] + [
        {"code": "api_1", "group": "api", "enabled": True},
        {"code": "disabled_html", "group": "html", "enabled": False},
    ]

    shards = [select_shard_sources(sources, shard=i, total_shards=3) for i in range(3)]
    flattened = [s["code"] for shard_list in shards for s in shard_list]
    assert len(flattened) == 10
    assert set(flattened) == {f"site_{i}" for i in range(10)}


def test_select_shard_sources_only_filter() -> None:
    sources = [
        {"code": "alpha", "group": "html", "enabled": True},
        {"code": "beta", "group": "html", "enabled": True},
    ]
    selected = select_shard_sources(sources, shard=0, total_shards=1, only="beta")
    assert [s["code"] for s in selected] == ["beta"]


def test_select_shard_sources_invalid_bounds() -> None:
    with pytest.raises(ValueError):
        select_shard_sources([], shard=0, total_shards=0)
    with pytest.raises(ValueError):
        select_shard_sources([], shard=2, total_shards=2)


def test_run_selected_runs_all_sources_with_workers(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    ran: list[str] = []
    monkeypatch.setattr(mod, "_run_source", lambda source, **kw: ran.append(source["code"]) or True)

    selected = [{"code": f"s{i}", "script": "x.py", "timeout": 1} for i in range(6)]
    skipped = mod.run_selected(selected, workers=3, max_minutes=0.0)

    assert skipped == 0
    assert sorted(ran) == [f"s{i}" for i in range(6)]


def test_run_selected_time_budget_skips_unstarted_sources(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    ran: list[str] = []
    clock = iter([0.0, 0.0, 1000.0, 1000.0, 1000.0])
    monkeypatch.setattr(mod, "_run_source", lambda source, **kw: ran.append(source["code"]) or True)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock))

    selected = [{"code": f"s{i}", "script": "x.py", "timeout": 1} for i in range(4)]
    skipped = mod.run_selected(selected, workers=1, max_minutes=1.0)

    assert ran == ["s0"]
    assert skipped == 3
