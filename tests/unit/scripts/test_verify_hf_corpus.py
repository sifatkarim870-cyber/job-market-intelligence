"""Tests for scripts/verify_hf_corpus.py.

Deliberately offline. The checks themselves need the network, but the decision
logic -- especially the duplicate-ratio threshold, which is the alarm for "the
nightly merge stopped running" -- must be testable without it, and must be
tested on its failure path. A guard that has only ever been exercised in the
passing direction is not known to work.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "verify_hf_corpus.py"


@pytest.fixture
def mod():
    sys.modules.pop("verify_hf_corpus_under_test", None)
    spec = importlib.util.spec_from_file_location("verify_hf_corpus_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_hf_corpus_under_test"] = module
    spec.loader.exec_module(module)
    return module


class FakeReport:
    """Stand-in for the real Report, so assertions can inspect one check."""

    def __init__(self):
        self.checks = []

    def add(self, name, ok, detail=""):
        self.checks.append((name, ok, detail))


class TestReport:
    def test_all_pass_is_zero_failures(self, mod):
        r = mod.Report()
        r.add("a", True, "fine")
        r.add("b", True, "fine")
        assert r.failed == []

    def test_any_failure_is_surfaced(self, mod):
        r = mod.Report()
        r.add("a", True)
        r.add("b", False, "broken")
        assert len(r.failed) == 1
        assert r.failed[0][0] == "b"

    def test_render_contains_ok_and_fail_markers(self, mod):
        r = mod.Report()
        r.add("good", True)
        r.add("bad", False)
        out = r.render()
        assert "[OK] good" in out
        assert "[FAIL] bad" in out
        assert "1/2 checks passed" in out

    def test_render_of_empty_report_does_not_crash(self, mod):
        # width= defaults to 10 when there are no checks; a crash here would
        # take down the whole verifier on an empty repo listing.
        assert "0/0 checks passed" in mod.Report().render()


class TestDuplicateThreshold:
    """The alarm that detects the laptop's nightly sync having stopped."""

    @staticmethod
    def _ratio_case(mod, total, distinct):
        ratio = (total - distinct) / total if total else 0.0
        return ratio <= mod.DUPLICATE_RATIO_LIMIT, ratio

    def test_limit_is_a_sane_fifteen_percent(self, mod):
        # Too low and the normal merge window fails the build every day; too
        # high and a dead merge goes unnoticed for a week.
        assert mod.DUPLICATE_RATIO_LIMIT == 0.15

    def test_no_duplication_passes(self, mod):
        ok, ratio = self._ratio_case(mod, 119_343, 119_343)
        assert ok
        assert ratio == 0.0

    def test_observed_2026_10_13_window_passes(self, mod):
        """2,062 duplicates out of 119,343 is the real, expected steady state."""
        ok, ratio = self._ratio_case(mod, 119_343, 117_281)
        assert ok, "the normal merge window must not fail the build"
        assert 0.015 < ratio < 0.02

    def test_merge_stalled_fails(self, mod):
        """If CI keeps appending and nothing merges, the ratio must fail."""
        ok, ratio = self._ratio_case(mod, 200_000, 100_000)
        assert not ok
        assert ratio == 0.5

    def test_boundary_is_inclusive(self, mod):
        # Exactly at the limit passes; a hair over fails.
        total = 1000
        at_limit = total - int(mod.DUPLICATE_RATIO_LIMIT * total)
        ok, _ = self._ratio_case(mod, total, at_limit)
        assert ok
        ok_over, _ = self._ratio_case(mod, total, at_limit - 1)
        assert not ok_over

    def test_zero_rows_does_not_divide_by_zero(self, mod):
        ok, ratio = self._ratio_case(mod, 0, 0)
        assert ok
        assert ratio == 0.0


class TestExpectedColumns:
    def test_reads_from_the_exporter_not_a_copy(self, mod):
        """A duplicated column list here would silently verify the wrong thing."""
        from job_market_intel.corpus.shard_export import SHARD_COLUMNS

        assert mod.expected_columns() == list(SHARD_COLUMNS) + ["origin"]

    def test_origin_is_last(self, mod):
        assert mod.expected_columns()[-1] == "origin"


class TestEnabledSources:
    def test_reads_the_real_registry(self, mod):
        sources = mod.enabled_sources()
        assert "remoteok" in sources
        # Indeed is present in the registry but disabled.
        assert "indeed" not in sources

    def test_missing_registry_returns_empty_rather_than_raising(self, mod, monkeypatch):
        monkeypatch.setattr(mod, "SOURCES_JSON", Path("/nonexistent/sources.json"))
        assert mod.enabled_sources() == []


class TestFooterParsing:
    """P0.11 rework: schema/row checks must not read every shard's columns."""

    @staticmethod
    def _parquet_bytes() -> bytes:
        import io

        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.table({"source_job_id": ["a", "b"], "posting_date": [1, 2], "title": ["x", "y"]})
        buffer = io.BytesIO()
        pq.write_table(table, buffer)
        return buffer.getvalue()

    def test_parses_metadata_from_footer_only(self, mod):
        metadata = mod.parse_footer(self._parquet_bytes())
        assert metadata.num_rows == 2
        assert metadata.schema.names == ["source_job_id", "posting_date", "title"]

    def test_truncated_footer_is_rejected(self, mod):
        data = self._parquet_bytes()
        # Keep the trailing length + PAR1 magic but drop the footer itself:
        # silently accepting this would report an unreadable shard as valid.
        with pytest.raises(ValueError, match="truncated"):
            mod.parse_footer(data[-8:])

    def test_non_parquet_bytes_are_rejected(self, mod):
        with pytest.raises(ValueError, match="PAR1"):
            mod.parse_footer(b"not parquet at all")

    def test_content_range_total(self, mod):
        assert mod._content_range_total("bytes 5027-70562/70563") == 70563
        assert mod._content_range_total("bytes 0-1/*") is None
        assert mod._content_range_total(None) is None


class TestShardSampling:
    def test_sample_is_deterministic_and_bounded(self, mod):
        shards = [f"shards/source=s{index}/dt=2026-12-22/part-0.parquet" for index in range(10_000)]
        first = mod.sample_shards(shards, 512)
        second = mod.sample_shards(list(reversed(shards)), 512)
        assert first == second
        assert len(first) == 512
        assert len(set(first)) == 512

    def test_small_tree_is_checked_in_full(self, mod):
        shards = ["a.parquet", "b.parquet"]
        assert mod.sample_shards(shards, 512) == shards

    def test_sample_covers_both_ends_and_zero_limit(self, mod):
        shards = [f"{index}.parquet" for index in range(10)]
        sample = mod.sample_shards(shards, 4)
        assert sample[0] == shards[0]
        assert sample[-1] == shards[-1]
        assert mod.sample_shards(shards, 0) == []


class TestExportStateCheck:
    """P0.10: the ledger must not point at deleted shards or lie about rows."""

    @staticmethod
    def _single(report, name):
        matches = [c for c in report.checks if c[0] == name]
        assert matches, f"missing check {name!r}"
        return matches[0]

    def test_matching_state_and_shards_pass(self, mod):
        path = "shards/source=glints/dt=2026-12-22/part-0.parquet"
        state = {"glints": {"last_path": path, "last_rows": 3}}
        report = FakeReport()
        mod.check_export_state(
            [path, "dumps/full.dump"],
            report,
            None,
            state=state,
            rows_by_path={path: 3},
        )
        assert len(report.checks) == 3
        assert all(ok for _, ok, _ in report.checks), report.checks
        assert self._single(report, "export state last_rows matches shards")[0]  # type: ignore[index]

    def test_missing_last_path_fails(self, mod):
        live = "shards/source=glints/dt=2026-12-22/part-0.parquet"
        gone = "shards/source=glints/dt=2026-12-07/part-0.parquet"
        report = FakeReport()
        mod.check_export_state(
            [live],
            report,
            None,
            state={"glints": {"last_path": gone, "last_rows": 3}},
            rows_by_path={live: 3},
        )
        name, ok, detail = self._single(report, "export state last_path exists")
        assert not ok
        assert "glints" in detail

    def test_row_count_mismatch_fails(self, mod):
        path = "shards/source=glints/dt=2026-12-22/part-0.parquet"
        report = FakeReport()
        mod.check_export_state(
            [path],
            report,
            None,
            state={"glints": {"last_path": path, "last_rows": 99}},
            rows_by_path={path: 3},
        )
        name, ok, detail = self._single(report, "export state last_rows matches shards")
        assert not ok
        assert "last_rows=99" in detail
        assert "shard has 3" in detail

    def test_shard_source_absent_from_ledger_fails(self, mod):
        path = "shards/source=orphan/dt=2026-12-07/part-0.parquet"
        report = FakeReport()
        mod.check_export_state(
            [path],
            report,
            None,
            state={"glints": {"last_path": path, "last_rows": 1}},
            rows_by_path={path: 1},
        )
        name, ok, detail = self._single(report, "export state covers every shard source")
        assert not ok
        assert "orphan" in detail

    def test_empty_state_fails(self, mod):
        report = FakeReport()
        mod.check_export_state(["shards/source=glints/dt=2026-12-22/part-0.parquet"], report, None, state={})
        assert report.checks and not report.checks[0][1]

    def test_unreadable_state_is_reported_as_failure(self, mod, monkeypatch):
        monkeypatch.setattr(mod, "_load_export_state", lambda token: (_ for _ in ()).throw(RuntimeError("429")))
        report = FakeReport()
        mod.check_export_state(["shards/source=glints/dt=2026-12-22/part-0.parquet"], report, None)
        assert report.checks and report.checks[0][1] is False
        assert "cannot read" in report.checks[0][2]

    def test_duplicate_last_path_fails(self, mod):
        path = "shards/source=glints/dt=2026-12-22/part-0.parquet"
        state = {
            "glints": {"last_path": path, "last_rows": 3},
            "glints_alias": {"last_path": path, "last_rows": 3},
        }
        report = FakeReport()
        mod.check_export_state([path], report, None, state=state, rows_by_path={path: 3})
        name, ok, detail = self._single(report, "export state last_path exists")
        assert not ok
        assert "duplicate of glints" in detail

    def test_path_under_another_source_fails(self, mod):
        other = "shards/source=reed/dt=2026-12-22/part-0.parquet"
        state = {"glints": {"last_path": other, "last_rows": 3}}
        report = FakeReport()
        mod.check_export_state([other], report, None, state=state, rows_by_path={other: 3})
        name, ok, detail = self._single(report, "export state last_path exists")
        assert not ok
        assert "path under source=reed" in detail


class TestWatchdogRuntimePolicy:
    """P0.11: no 429 storm, and the schedule must not race the laptop export."""

    def test_read_concurrency_is_lowered(self, mod):
        assert mod.READ_CONCURRENCY <= 2
        # Footer reads are one lightweight Range request per file, so they get
        # their own concurrency rather than the full-column readers' limit.
        # Bounded so a 429 storm does not come back; every read still retries
        # 429s with Retry-After backoff.
        assert mod.FOOTER_CONCURRENCY <= 16
        # Burst throttling produced 640x429 on the first scoped run; footer
        # requests are now rate-capped globally so pacing, not backoff, is the
        # normal path.
        assert mod.FOOTER_REQUEST_RATE <= 40
        source = SCRIPT.read_text(encoding="utf-8")
        assert "max_workers=4" not in source
        assert "max_workers=READ_CONCURRENCY" in source
        assert "max_workers=FOOTER_CONCURRENCY" in source
        assert "_pace_request()" in source

    def test_workflow_runs_once_after_export_window(self):
        workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "corpus_watchdog.yml").read_text(encoding="utf-8")
        assert 'cron: "17 10 * * *"' in workflow
        assert "timeout-minutes: 90" in workflow
        # The Summary step must reuse captured output rather than re-running the
        # full network verifier.
        assert workflow.count("uv run python scripts/verify_hf_corpus.py > watchdog_output.txt") == 1
        assert "verify_hf_corpus.py || true" not in workflow
        assert "watchdog_output.txt" in workflow
