"""P2.6 round-trip smoke: export -> verify -> restore, offline.

Chains the three pure verifiers that CI and the laptop rely on against one
synthetic repository built from real Parquet bytes, so a regression that
breaks any single leg of the CI scrape -> HF -> local round trip turns the
quality gate red:

  * export  : the exporter's publish-time ``verify_state``
              (``scripts/export_corpus_to_hf.py``);
  * verify  : the watchdog's ``check_export_state`` and
              ``check_sources_have_shards`` (``scripts/verify_hf_corpus.py``);
  * restore : the watchdog's ``check_state_snapshot`` -- the ``state/`` seed
              snapshot that ``restore_state_snapshot.py`` applies to a fresh
              database (its full restore path is exercised live by
              ``tests/integration/test_seed.py``).

Runs in ``quality.yml``'s ``export_state_invariant`` job alongside
``test_export_state_invariants.py``.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[3]


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_roundtrip_test", path)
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


def _ref_parquet() -> bytes:
    buf = io.BytesIO()
    pq.write_table(pa.table({"iso_code_2": ["BD"], "name": ["Bangladesh"]}), buf)
    return buf.getvalue()


GLINTS = "shards/source=glints/dt=2026-12-27/part-0.parquet"
REED = "shards/source=reed/dt=2026-12-27/part-0.parquet"
STATE_SCHEMA = "state/schema.sql"


def _round_trip_repo() -> tuple[dict[str, bytes], dict[str, dict]]:
    files = {
        GLINTS: _shard_bytes("glints", 3),
        REED: _shard_bytes("reed", 2),
        STATE_SCHEMA: b"-- minimal schema for the seed snapshot --\n",
        "state/ref.countries.parquet": _ref_parquet(),
        "dumps/full.dump": b"not a shard",
    }
    state = {
        "glints": {"last_path": GLINTS, "last_rows": 3, "watermark": "2026-12-27T00:00:00+00:00"},
        "reed": {"last_path": REED, "last_rows": 2, "watermark": "2026-12-27T00:00:00+00:00"},
    }
    return files, state


def _row_counts(files: dict[str, bytes]) -> dict[str, int]:
    return {
        path: pq.ParquetFile(io.BytesIO(data)).metadata.num_rows
        for path, data in files.items()
        if path.endswith(".parquet")
    }


def _export_leg(files: dict[str, bytes], state: dict[str, dict]) -> list[str]:
    rows = _row_counts(files)
    return exporter.verify_state(
        state,
        sorted(files),
        inspect_shard=lambda path: (rows[path], len(files[path])),
    )


def _verify_leg(files: dict[str, bytes], state: dict[str, dict]) -> _Report:
    report = _Report()
    watchdog.check_export_state(sorted(files), report, None, state=state, rows_by_path=_row_counts(files))
    watchdog.check_sources_have_shards([f for f in files if f.startswith("shards/")], report)
    return report


def _restore_leg(files: dict[str, bytes]) -> _Report:
    report = _Report()
    watchdog.check_state_snapshot(sorted(files), report)
    return report


def test_full_round_trip_passes():
    files, state = _round_trip_repo()
    assert _export_leg(files, state) == []
    verify = _verify_leg(files, state)
    assert not verify.failed, verify.checks
    restore = _restore_leg(files)
    assert not restore.failed, restore.checks
    names = {name for name, _, _ in verify.checks + restore.checks}
    assert {
        "export state last_rows matches shards",
        "enabled sources have shards",
        "state/ seed snapshot complete",
    } <= names


def test_restore_leg_fails_when_seed_snapshot_is_incomplete():
    files, _ = _round_trip_repo()
    del files[STATE_SCHEMA]
    report = _restore_leg(files)
    assert report.failed
    assert any("state/ seed snapshot complete" in name for name, ok, _ in report.checks if not ok)


def test_export_and_verify_legs_reject_a_row_count_lie():
    files, state = _round_trip_repo()
    state["reed"]["last_rows"] = 5  # the shard really holds 2 rows
    problems = _export_leg(files, state)
    assert any("reed: last_rows=5" in problem for problem in problems)
    verify = _verify_leg(files, state)
    assert any(name == "export state last_rows matches shards" and not ok for name, ok, _ in verify.checks)
