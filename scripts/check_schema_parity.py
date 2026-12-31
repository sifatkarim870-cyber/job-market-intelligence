"""Check schema migration parity: every table migrations (and the base schema)
declare must exist in the actual schema CI uses (live DB or a state/schema.sql).

Why this exists (Phase 0.4)
---------------------------
CI seeds its ephemeral Postgres from ``state/schema.sql``, which is a
``pg_dump --schema-only`` of the local database of record
(scripts/export_state_snapshot.py). If a migration is written but never applied
locally, the table is absent from the local DB *and* from every state snapshot,
and the first scraper that touches it fails in CI with
``relation "ops.x" does not exist`` -- exactly the ``ops.reed_search_queue``
drift that broke the Reed job (2026-12-30).

This script closes that loop:

    uv run python scripts/check_schema_parity.py --db             # live DB of record
    uv run python scripts/check_schema_parity.py --db --dsn <dsn> # any DB (incl. test)
    uv run python scripts/check_schema_parity.py --schema-file <path>/schema.sql

The expected set is the union of tables that the base schema
(``../SQL_Code/job_market_intelligence_schema.sql``) and every file in
``migrations/*.sql`` declare with ``CREATE TABLE``. Any expected table that the
target lacks is reported and exits 1. Uses only ``CREATE TABLE`` statements
(not indexes/constraints) so false positives from partial DDL fragments are
avoided; run the migration files to fix drift.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]
BASE_SCHEMA = REPO.parent / "SQL_Code" / "job_market_intelligence_schema.sql"
MIGRATIONS_DIR = REPO / "migrations"

#: Full target names the base schema and migrations must jointly provide. Table
#: name only (schema-qualified) -- enough to catch "relation does not exist".
_CREATE_TABLE_RE = re.compile(
    r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*)",
    re.IGNORECASE | re.MULTILINE,
)


def create_table_names(sql_text: str) -> set[str]:
    """Distinct ``schema.table`` targets declared by ``CREATE TABLE``."""
    found: set[str] = set()
    for match in _CREATE_TABLE_RE.finditer(sql_text):
        found.add(match.group(1).lower())
    return found


def expected_tables(base_schema: pathlib.Path | None, migrations_dir: pathlib.Path) -> set[str]:
    """Union of CREATE TABLE targets across the base schema and migrations."""
    expected: set[str] = set()
    if base_schema is not None and base_schema.exists():
        expected |= create_table_names(base_schema.read_text(encoding="utf-8", errors="ignore"))
    for path in sorted(migrations_dir.glob("*.sql")):
        expected |= create_table_names(path.read_text(encoding="utf-8", errors="ignore"))
    return expected


def actual_tables_from_schema_file(path: pathlib.Path) -> set[str]:
    return create_table_names(path.read_text(encoding="utf-8", errors="ignore"))


def actual_tables_from_db(dsn: str) -> set[str]:
    from sqlalchemy import create_engine, text

    engine = create_engine(dsn)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT n.nspname || '.' || c.relname "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relkind IN ('r','p','v','m') "
                    "AND n.nspname NOT IN ('pg_catalog','information_schema') "
                    "AND n.nspname NOT LIKE 'pg_toast%'"
                )
            ).all()
            return {str(r[0]) for r in rows}
    finally:
        engine.dispose()


def check(expected: set[str], actual: set[str]) -> tuple[list[str], list[str]]:
    """Return (missing, extra) schemas.tables vs the expected migration set."""
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    return missing, extra


def _default_dsn() -> str:
    return os.environ.get(
        "LOCAL_DATABASE_URL",
        os.environ.get("DATABASE_URL", "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", action="store_true", help="check a live database")
    src.add_argument("--schema-file", help="check a pg_dump-style schema.sql instead")
    ap.add_argument("--dsn", default=None, help="target DSN for --db (default: $LOCAL_DATABASE_URL/$DATABASE_URL)")
    ap.add_argument("--json", action="store_true", help="emit machine-readable JSON summary")
    args = ap.parse_args(argv)

    base = BASE_SCHEMA if BASE_SCHEMA.exists() else None
    expected = expected_tables(base, MIGRATIONS_DIR)

    if args.schema_file:
        actual = actual_tables_from_schema_file(pathlib.Path(args.schema_file))
        source = f"schema-file:{args.schema_file}"
    else:
        dsn = args.dsn or _default_dsn()
        actual = actual_tables_from_db(dsn)
        source = dsn.split("@")[-1]

    missing, extra = check(expected, actual)

    if args.json:
        print(
            json.dumps(
                {
                    "source": source,
                    "expected_count": len(expected),
                    "actual_count": len(actual),
                    "missing": missing,
                    "extra_in_actual_not_in_migrations": extra[:50],
                    "ok": not missing,
                },
                indent=2,
                default=str,
            )
        )
    else:
        print(f"source: {source}")
        print(f"expected tables (base+migrations): {len(expected)}; actual: {len(actual)}")
        if missing:
            print(f"FAIL: {len(missing)} migrated tables missing from the target:")
            for name in missing:
                print(f"  - {name}")
        else:
            print("OK: every table declared by the base schema and migrations exists.")
        if extra:
            print(f"note: {len(extra)} tables in the target are not declared by migrations (legacy/base?)")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
