"""Phase 6.4: DB maintenance - VACUUM/ANALYZE + table/index health report.

``--vacuum`` runs ``VACUUM (ANALYZE)`` (whole database; autocommit, like
psql) and reports elapsed time. Always emits
``reports/db_health_<date>.json`` with per-table dead-tuple counts, the
largest tables/bloat indicators, and index counts, from
``pg_stat_user_tables``/``pg_stat_user_indexes`` (no extra extensions
required).

Designed for a weekly scheduled run (VACUUM on ~1GB of live tables is a few
seconds; daily is unnecessary overhead). Connection via the app engine.

Usage:
    python scripts/db_maintenance.py                      # report only
    python scripts/db_maintenance.py --vacuum             # VACUUM ANALYZE + report
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import time

from sqlalchemy import text

from job_market_intel.db.engine import get_engine

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
MIN_DEAD_TUP = 1000  # flag tables with more than this many dead tuples


def vacuum(engine, verbose: bool = True) -> float:
    # VACUUM can't run inside a transaction block; autocommit like psql.
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        t0 = time.perf_counter()
        cur.execute("VACUUM (ANALYZE)")
        elapsed = time.perf_counter() - t0
        cur.close()
    finally:
        raw.close()
    if verbose:
        print(f"VACUUM (ANALYZE) done in {elapsed:.1f}s")
    return elapsed


def health_report(engine) -> dict:
    with engine.connect() as conn:
        tables = (
            conn.execute(
                text(
                    """
                SELECT c.relname AS relname,
                       s.n_live_tup, s.n_dead_tup,
                       pg_total_relation_size(c.oid)::bigint AS bytes,
                       (SELECT count(*) FROM pg_indexes pi WHERE pi.tablename = c.relname) AS n_indexes,
                       s.last_vacuum, s.last_analyze
                FROM pg_class c
                JOIN pg_stat_user_tables s ON s.relid = c.oid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname IN ('core','ref','bridge','analytics','ops','scheduler','meta')
                  AND c.relkind = 'r'
                ORDER BY pg_total_relation_size(c.oid) DESC
                """
                )
            )
            .mappings()
            .all()
        )
    rows = []
    for r in tables:
        d = dict(r)
        for k, v in d.items():
            if hasattr(v, "isoformat"):
                d[k] = v.isoformat()
        rows.append(d)
    return {
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "n_tables": len(rows),
        "largest_tables": rows[:10],
        "high_dead_tuple_tables": [r for r in rows if r["n_dead_tup"] and r["n_dead_tup"] > MIN_DEAD_TUP],
        "values_hidden": "sizes in bytes, dead tuples are row counts",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vacuum", action="store_true", help="run VACUUM (ANALYZE) first")
    ap.add_argument("--min-dead-tup", type=int, default=MIN_DEAD_TUP)
    args = ap.parse_args(argv)

    engine = get_engine()
    ran_vacuum = False
    if args.vacuum:
        vacuum(engine)
        ran_vacuum = True
    report = health_report(engine)
    report["vacuum_run"] = ran_vacuum
    report["min_dead_tup_flag"] = args.min_dead_tup

    REPORTS.mkdir(parents=True, exist_ok=True)
    out = REPORTS / f"db_health_{_dt.date.today().isoformat()}.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        f"{report['n_tables']} tables; largest: {report['largest_tables'][0]['relname']} "
        f"({report['largest_tables'][0]['bytes'] / 1e6:.0f} MB)"
    ) if report["largest_tables"] else None
    flagged = report["high_dead_tuple_tables"]
    print(
        f"high-dead-tuple flags (> {args.min_dead_tup}): {len(flagged)}"
        + (f" ({flagged[0]['relname']}: {flagged[0]['n_dead_tup']})" if flagged else "")
    )
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
