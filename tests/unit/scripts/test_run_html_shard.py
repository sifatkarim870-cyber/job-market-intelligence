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
