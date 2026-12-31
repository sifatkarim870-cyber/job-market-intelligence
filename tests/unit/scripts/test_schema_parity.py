"""Phase 0.4: schema migration parity tests.

Verifies that scripts/check_schema_parity.py detects the exact drift class that
broke the Reed CI job -- a migration declaring a table that the actual schema
(live DB or state/schema.sql) lacks -- and that export_state_snapshot.py refuses
to publish a dump missing such a table.

These are pure-function tests: no database or network is touched.
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest
from scripts.check_schema_parity import (
    check,
    create_table_names,
    expected_tables,
)


def _load_module(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts"
PARITY = SCRIPT / "check_schema_parity.py"
EXPORT = SCRIPT / "export_state_snapshot.py"


def test_create_table_names_extracts_qualified_targets():
    sql = (
        "-- CREATE TABLE ops.old_table (in comment, must be ignored)\n"
        "CREATE TABLE IF NOT EXISTS ops.reed_search_queue (\n"
        "CREATE TABLE ref.skills (id int);\n"
        "CREATE INDEX idx ON ops.x (y);\n"
        "create table core.jobs_default (id int);\n"
    )
    assert create_table_names(sql) == {"ops.reed_search_queue", "ref.skills", "core.jobs_default"}


def test_expected_tables_unions_base_and_migrations(tmp_path):
    base = tmp_path / "base.sql"
    base.write_text("CREATE TABLE ref.countries (c TEXT);\nCREATE TABLE core.jobs (j TEXT);\n", encoding="utf-8")
    mig = tmp_path / "migrations"
    mig.mkdir()
    (mig / "a.sql").write_text("CREATE TABLE IF NOT EXISTS ops.scrape_query_queue (q TEXT);\n", encoding="utf-8")
    (mig / "b.sql").write_text("CREATE TABLE IF NOT EXISTS ops.scrape_query_queue (q TEXT);\n", encoding="utf-8")
    (mig / "c.sql").write_text("CREATE TABLE IF NOT EXISTS ops.reed_search_queue (r TEXT);\n", encoding="utf-8")
    assert expected_tables(base, mig) == {
        "ref.countries",
        "core.jobs",
        "ops.scrape_query_queue",
        "ops.reed_search_queue",
    }


def test_check_flags_missing_migration_table():
    expected = {"ref.countries", "ops.reed_search_queue"}
    actual = {"ref.countries"}
    missing, extra = check(expected, actual)
    assert missing == ["ops.reed_search_queue"]
    assert extra == []


def test_check_ok_when_all_present():
    expected = {"ref.countries", "ops.reed_search_queue"}
    assert check(expected, set(expected)) == ([], [])


def test_parity_reports_missing_ops_table(tmp_path):
    """The exact Reed failure: schema.sql without ops.reed_search_queue fails."""
    mod = _load_module(PARITY)
    base = pathlib.Path(mod.BASE_SCHEMA)
    if not base.exists():  # pragma: no cover - repo layout guard
        return
    expected = mod.expected_tables(base, mod.MIGRATIONS_DIR)
    assert "ops.reed_search_queue" in expected, "migration must still declare the Reed queue table"

    dump = tmp_path / "schema.sql"
    dump.write_text(
        "CREATE TABLE ref.countries (c TEXT);\nCREATE TABLE ref.skills (s TEXT);\n",
        encoding="utf-8",
    )
    actual = mod.actual_tables_from_schema_file(dump)
    missing, _extra = mod.check(expected, actual)
    assert "ops.reed_search_queue" in missing


def test_export_state_snapshot_main_refuses_missing_table(monkeypatch, tmp_path):
    """publish path: a dump missing a migrated table must abort before upload."""
    mod = _load_module(EXPORT)
    calls: list[str] = []

    fake_dump = tmp_path / "schema.sql"
    fake_dump.write_text(
        "CREATE TABLE ref.countries (c TEXT);\nCREATE TABLE ref.skills (s TEXT);\n",
        encoding="utf-8",
    )

    def fake_dump_schema(work_cb):
        return fake_dump

    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)

    class _FakeTempfile:
        @staticmethod
        def mkdtemp(prefix):  # noqa: D102
            return str(workdir)

        @staticmethod
        def rmtree(*a, **kw):  # noqa: D102
            pass

    def fake_upload(**kwargs):  # pragma: no cover - must not be reached
        calls.append("upload")
        raise AssertionError("upload must not run when parity fails")

    monkeypatch.setattr(mod, "_dump_schema", fake_dump_schema)
    monkeypatch.setattr(mod, "tempfile", _FakeTempfile)
    monkeypatch.setattr(mod.HfApi, "upload_file", fake_upload)
    monkeypatch.setattr(mod.sys, "argv", ["export_state_snapshot.py", "--dry-run"])

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert "ops.reed_search_queue" in str(exc.value)
    assert "refusing to publish state snapshot" in str(exc.value)
    assert calls == []
