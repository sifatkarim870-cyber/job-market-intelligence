"""Unit tests for scripts/export_state_snapshot.py's table selection (P1.11).

The CI state snapshot seeds an ephemeral Postgres with reference data only.
``bridge.*`` is job-derived and FK-bound to ``core.jobs`` (not shipped), so
P1.11 excludes every bridge table from the shipped state and keeps the
``ref.*`` vocabulary plus the FX table.
"""

from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "export_state_snapshot.py"


def _load():
    spec = importlib.util.spec_from_file_location("export_state_snapshot_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResult:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _FakeConnection:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows
        self.sql = ""

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def execute(self, stmt: object, params: object = None) -> _FakeResult:
        self.sql = str(stmt)
        return _FakeResult(self._rows)


class _FakeEngine:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.conn = _FakeConnection(rows)

    def connect(self) -> _FakeConnection:
        return self.conn


def test_reference_tables_ships_ref_plus_fx_but_no_bridge_tables() -> None:
    mod = _load()
    # The query only returns tables that exist after the P1.11 migration: the
    # three remaining job-derived bridge tables are excluded, ref.* and the FX
    # table are shipped.
    rows = [
        ("bridge", "job_benefits"),
        ("bridge", "job_categories_map"),
        ("bridge", "job_skills"),
        ("ref", "benefits"),
        ("ref", "industries"),
        ("ref", "languages"),
        ("ref", "sources"),
        ("salary", "currency_exchange_rates"),
    ]
    engine = _FakeEngine(rows)

    tables = mod._reference_tables(engine)

    assert tables == [
        ("ref", "benefits"),
        ("ref", "industries"),
        ("ref", "languages"),
        ("ref", "sources"),
        ("salary", "currency_exchange_rates"),
    ]
