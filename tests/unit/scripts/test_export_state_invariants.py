"""P2.2 export-state invariant contract, tested offline for the CI gate.

The export ledger (``_export_state.json``) is only trustworthy when it and the
shard siblings on Hugging Face agree. The contract asserted here:

  * every ledger ``last_path`` exists, is unique, and sits under its own
    ``source=<code>/`` partition;
  * every ``last_rows`` equals the Parquet row count of the shard it names;
  * ``sum(last_rows)`` equals the sum of those shard rows;
  * every source that has a shard file is represented in the ledger.

Both checkers -- the exporter's publish-time ``verify_state`` and the
watchdog's read-only ``check_export_state`` -- are run against the same
synthetic repository built from real Parquet bytes, so the two cannot drift
apart silently. Runs in the quality gate's ``export_state_invariant`` job.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[3]


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_p22_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


exporter = _load_script("export_corpus_to_hf")
watchdog = _load_script("verify_hf_corpus")


@dataclass
class _Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok, detail))

    @property
    def failed(self) -> list[tuple[str, bool, str]]:
        return [check for check in self.checks if not check[1]]

    def status(self, name: str) -> bool:
        return next(ok for check_name, ok, _ in self.checks if check_name == name)


def _shard_bytes(code: str, rows: int) -> bytes:
    from job_market_intel.corpus.shard_export import SHARD_COLUMNS, to_arrow

    tuples = []
    for index in range(rows):
        row: list[object] = [None] * len(SHARD_COLUMNS)
        row[SHARD_COLUMNS.index("source_job_id")] = str(index)
        row[SHARD_COLUMNS.index("source_code")] = code
        row[SHARD_COLUMNS.index("posting_date")] = "2026-12-27"
        tuples.append(tuple(row))
    buf = io.BytesIO()
    pq.write_table(to_arrow(tuples, "local"), buf, compression="snappy")
    return buf.getvalue()


def _row_count(data: bytes) -> int:
    return pq.ParquetFile(io.BytesIO(data)).metadata.num_rows


GLINTS = "shards/source=glints/dt=2026-12-27/part-0.parquet"
REED = "shards/source=reed/dt=2026-12-27/part-0.parquet"
REED_CI = "shards/source=reed/dt=2026-12-27/part-20261227T010000Z.parquet"


def _repo() -> tuple[dict[str, bytes], dict[str, dict]]:
    """Two snapshot shards + one extra CI shard beside an exact ledger."""
    files = {
        GLINTS: _shard_bytes("glints", 3),
        REED: _shard_bytes("reed", 2),
        REED_CI: _shard_bytes("reed", 1),
        "dumps/full.dump": b"not a shard",
    }
    state = {
        "glints": {"last_path": GLINTS, "last_rows": 3, "watermark": "2026-12-27T00:00:00+00:00"},
        "reed": {"last_path": REED, "last_rows": 2, "watermark": "2026-12-27T00:00:00+00:00"},
    }
    return files, state


def _exporter_check(files: dict[str, bytes], state: dict[str, dict]) -> list[str]:
    rows = {path: _row_count(data) for path, data in files.items() if path.endswith(".parquet")}
    return exporter.verify_state(
        state,
        sorted(files),
        inspect_shard=lambda path: (rows[path], len(files[path])),
    )


def _watchdog_check(files: dict[str, bytes], state: dict[str, dict]) -> _Report:
    rows = {path: _row_count(data) for path, data in files.items() if path.endswith(".parquet")}
    report = _Report()
    watchdog.check_export_state(sorted(files), report, None, state=state, rows_by_path=rows)
    return report


def test_valid_repo_satisfies_both_checkers():
    files, state = _repo()
    assert _exporter_check(files, state) == []
    report = _watchdog_check(files, state)
    assert not report.failed, report.checks
    assert len(report.checks) == 3
    assert "5 ledger rows" in next(
        detail for name, _, detail in report.checks if name == "export state last_rows matches shards"
    )


def test_missing_last_path_fails_both_checkers():
    files, state = _repo()
    del files[GLINTS]
    assert any("glints" in problem and "missing on HF" in problem for problem in _exporter_check(files, state))
    report = _watchdog_check(files, state)
    assert report.status("export state last_path exists") is False


def test_wrong_last_rows_fails_both_checkers():
    files, state = _repo()
    state["reed"]["last_rows"] = 5
    problems = _exporter_check(files, state)
    assert any("reed: last_rows=5" in problem and "holds 2 rows" in problem for problem in problems)
    assert any("last_rows sum 8 != shard rows 5" in problem for problem in problems)
    report = _watchdog_check(files, state)
    assert report.status("export state last_rows matches shards") is False
    assert report.status("export state last_path exists") is True


def test_duplicate_last_path_fails_both_checkers():
    files, state = _repo()
    state["reed"] = {"last_path": GLINTS, "last_rows": 3}
    assert any("reed" in problem and "already used by 'glints'" in problem for problem in _exporter_check(files, state))
    report = _watchdog_check(files, state)
    assert report.status("export state last_path exists") is False
    detail = next(detail for name, _, detail in report.checks if name == "export state last_path exists")
    assert "duplicate of glints" in detail


def test_cross_source_last_path_fails_both_checkers():
    files, state = _repo()
    borrowed = "shards/source=glints/dt=2026-12-27/part-20261227T020000Z.parquet"
    files[borrowed] = _shard_bytes("glints", 1)
    state["reed"] = {"last_path": borrowed, "last_rows": 1}
    assert any(
        "reed" in problem and "belongs to source 'glints'" in problem for problem in _exporter_check(files, state)
    )
    report = _watchdog_check(files, state)
    assert report.status("export state last_path exists") is False
    detail = next(detail for name, _, detail in report.checks if name == "export state last_path exists")
    assert "path under source=glints" in detail


def test_uncovered_shard_source_fails_both_checkers():
    files, state = _repo()
    files["shards/source=orphan/dt=2026-12-27/part-0.parquet"] = _shard_bytes("orphan", 1)
    assert any(
        "shard source(s) absent from ledger" in problem and "orphan" in problem
        for problem in _exporter_check(files, state)
    )
    report = _watchdog_check(files, state)
    assert report.status("export state covers every shard source") is False
    assert report.status("export state last_path exists") is True


def test_snapshot_records_must_match_the_ledger():
    files, state = _repo()
    records = {"glints": {"last_path": GLINTS, "last_rows": 3}}
    rows = {path: _row_count(data) for path, data in files.items() if path.endswith(".parquet")}
    inspect = lambda path: (rows[path], len(files[path]))  # noqa: E731
    assert exporter.verify_state(state, sorted(files), snapshot_records=records, inspect_shard=inspect) == []

    tampered = {**state, "glints": {"last_path": GLINTS, "last_rows": 2}}
    problems = exporter.verify_state(
        tampered, sorted(files), snapshot_records=records, inspect_shard=inspect, inspect_codes={"glints"}
    )
    assert any("glints: last_rows=2" in problem and "holds 3 rows" in problem for problem in problems)
    assert any("state last_rows does not match snapshot shard" in problem for problem in problems)
