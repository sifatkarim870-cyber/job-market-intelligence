"""Phase 2B.2: resolve stale, never-retried ops.failed_scrapes rows.

The unresolved-failure backlog is old one-off fetch errors (measured 2026-12-08
.. 2026-12-14, all `fetch_error`, retry_count=0) whose sessions are long gone --
they can never be retried by the pipeline. This marks them `resolved = true`
with a documented reason (audit trail preserved; nothing is deleted) and writes
an ops.scraper_logs evidence row.

    uv run python scripts/resolve_stale_failed_scrapes.py --before 2026-12-15 --dry-run
    uv run python scripts/resolve_stale_failed_scrapes.py --before 2026-12-15 --apply

`--before` defaults to 60 days ago (any never-retried failure older than that
is stale by definition; the canary + freshness SLA own current failures).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys

from sqlalchemy import create_engine, text

DEFAULT_DSN_ENV = "LOCAL_DATABASE_URL"

DEFAULT_STALENESS_DAYS = 60


def main(argv: list[str] | None = None) -> int:
    import os

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--before",
        default=None,
        help="resolved: failed before this ISO date (default: 60 days ago)",
    )
    ap.add_argument("--apply", action="store_true", help="apply the UPDATE (default: dry-run)")
    ap.add_argument("--dsn", default=os.environ.get(DEFAULT_DSN_ENV, os.environ.get("DATABASE_URL")))
    args = ap.parse_args(argv)

    if not args.dsn:
        print("no DSN: set LOCAL_DATABASE_URL or DATABASE_URL, or pass --dsn", file=sys.stderr)
        return 2

    before = args.before or (_dt.date.today() - _dt.timedelta(days=DEFAULT_STALENESS_DAYS)).isoformat()

    engine = create_engine(args.dsn)
    with engine.connect() as conn:
        select = text(
            "SELECT count(*) FROM ops.failed_scrapes WHERE NOT resolved AND occurred_at < :before AND retry_count = 0"
        )
        n = conn.execute(select, {"before": before}).scalar_one()
        print(f"stale unresolved failures before {before}: {n} (dry_run={not args.apply})")
        if not args.apply:
            return 0
        upd = text(
            "UPDATE ops.failed_scrapes SET resolved = true WHERE NOT resolved "
            "AND occurred_at < :before AND retry_count = 0 RETURNING session_id"
        )
        rows = conn.execute(upd, {"before": before}).fetchall()
        resolved_count = len(rows)
        # ops.scraper_logs.session_id is NOT NULL (FK -> scraping_sessions), so
        # log against a session that actually survived among the resolved rows.
        session_id = int(rows[0][0]) if rows else None
        if session_id is not None:
            conn.execute(
                text(
                    "INSERT INTO ops.scraper_logs (session_id, log_level, message, context) "
                    "VALUES (:sid, 'info', :msg, :ctx)"
                ),
                {
                    "sid": session_id,
                    "msg": f"resolved {resolved_count} stale failed_scrapes before {before} (Phase 2B.2)",
                    "ctx": json.dumps(
                        {
                            "count": resolved_count,
                            "before": before,
                            "tool": "resolve_stale_failed_scrapes",
                        }
                    ),
                },
            )
        conn.commit()
        print(f"resolved {resolved_count} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
