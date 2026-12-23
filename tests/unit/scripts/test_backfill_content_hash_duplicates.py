"""Unit tests for the pure planning logic of P1.4 content-hash dedup backfill."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import date

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "backfill_content_hash_duplicates.py"


@pytest.fixture
def mod():
    sys.modules.pop("backfill_content_hash_duplicates_under_test", None)
    spec = importlib.util.spec_from_file_location("backfill_content_hash_duplicates_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["backfill_content_hash_duplicates_under_test"] = module
    spec.loader.exec_module(module)
    return module


def _row(job_id, hash_value="h", source_id=1, trust=0.7, posting=date(2026, 1, 1), flagged=None, status="active"):
    return {
        "job_id": job_id,
        "posting_date": posting,
        "content_hash": hash_value,
        "source_id": source_id,
        "trust_score": trust,
        "is_duplicate_of": flagged,
        "job_status": status,
    }


def _plan(mod, **kwargs):
    rows = [mod.JobRow(**row) for row in kwargs["rows"]]
    return mod.build_plan(rows)


class TestContentHashCanonicalRules:
    def test_cross_source_prefers_highest_trust_then_earliest_date_then_lowest_id(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(1, hash_value="hA", source_id=10, trust=0.5, posting=date(2026, 1, 1)),
                _row(2, hash_value="hA", source_id=20, trust=0.9, posting=date(2026, 1, 5)),
                _row(3, hash_value="hA", source_id=20, trust=0.9, posting=date(2026, 1, 3)),
            ],
        )
        changes = {c.job_id: c.new_target for c in plan.changes}
        assert changes == {1: 3, 2: 3}
        assert plan.summary["hash_groups"] == 1
        assert plan.summary["hash_extras"] == 2
        assert plan.summary["hash_extras_flagged"] == 2
        assert plan.summary["cross_source_hash_groups"] == 1

    def test_null_trust_sorts_last(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(1, hash_value="h", source_id=10, trust=None, posting=date(2026, 1, 1)),
                _row(2, hash_value="h", source_id=20, trust=0.1, posting=date(2026, 1, 9)),
            ],
        )
        assert {c.job_id: c.new_target for c in plan.changes} == {1: 2}

    def test_blank_or_whitespace_hashes_are_not_grouped(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(50, hash_value=""),
                _row(51, hash_value="   "),
                _row(52, hash_value="h"),
            ],
        )
        assert plan.changes == []
        assert plan.summary["hash_groups"] == 0
        assert plan.summary["multi_components"] == 0

    def test_same_source_content_duplicates_are_flagged_with_earliest_lowest_id(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(1, hash_value="hB", source_id=7, trust=0.7, posting=date(2026, 2, 3)),
                _row(2, hash_value="hB", source_id=7, trust=0.7, posting=date(2026, 2, 1)),
                _row(3, hash_value="hB", source_id=7, trust=0.7, posting=date(2026, 2, 1)),
            ],
        )
        assert {c.job_id: c.new_target for c in plan.changes} == {1: 2, 3: 2}
        assert plan.summary["same_source_hash_groups"] == 1


class TestGraphRepair:
    def test_chain_flattened_to_single_canonical_no_chain(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(1, hash_value="hc1", flagged=2),
                _row(2, hash_value="hc2", flagged=3),
                _row(3, hash_value="hc3", flagged=None),
            ],
        )
        final = {1: None, 2: 1, 3: 1}
        assert {c.job_id: c.new_target for c in plan.changes} == final
        assert plan.summary["repointed"] == 1
        assert plan.summary["cleared"] == 1
        assert plan.summary["newly_flagged"] == 1

    def test_dangling_and_self_references_cleared(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(10, hash_value="hd", flagged=999999),
                _row(11, hash_value="hs", flagged=11),
            ],
        )
        assert {c.job_id: c.new_target for c in plan.changes} == {10: None, 11: None}
        assert plan.summary["existing_dangling_refs"] == 1
        assert plan.summary["existing_self_refs"] == 1
        assert plan.summary["cleared_dangling_refs"] == 1

    def test_cycle_broken_into_single_canonical(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(20, hash_value="hy1", flagged=21),
                _row(21, hash_value="hy2", flagged=20),
            ],
        )
        # Canonical lowest id wins; 20 is cleared and 21 already points to 20.
        assert {c.job_id: c.new_target for c in plan.changes} == {20: None}
        assert plan.summary["after_flagged"] == 1

    def test_existing_cross_hash_edge_merges_components_and_one_hop(self, mod):
        plan = _plan(
            mod,
            rows=[
                _row(30, hash_value="hx", source_id=1, trust=0.5, flagged=31),
                _row(31, hash_value="hy", source_id=2, trust=0.9),
                _row(32, hash_value="hx", source_id=1, trust=0.5),
            ],
        )
        # 30 and 32 share a hash, 30->31 links both components; trust picks 31.
        # 30 already points to 31, so only 32 is newly flagged.
        assert {c.job_id: c.new_target for c in plan.changes} == {32: 31}
        assert plan.summary["components_spanning_multiple_hashes"] == 1
        assert plan.summary["multi_unflagged_hash_groups"] == 0

    def test_idempotent_plan_has_no_changes(self, mod):
        rows = [
            _row(40, hash_value="hz", posting=date(2026, 1, 2)),
            _row(41, hash_value="hz", posting=date(2026, 1, 1)),
        ]
        first = _plan(mod, rows=rows)
        assert {c.job_id: c.new_target for c in first.changes} == {40: 41}
        rows[0]["is_duplicate_of"] = 41
        second = _plan(mod, rows=rows)
        assert second.changes == []
