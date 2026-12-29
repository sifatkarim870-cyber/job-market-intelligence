"""Refresh the materialized analytics.job_facts (P3.5 nightly maintenance).

``REFRESH MATERIALIZED VIEW CONCURRENTLY`` needs a unique index on the view
(``uq_job_facts_job_id``, created by migrations) and can only run as the view's
owner -- ``migrations/analytics_job_facts_owner.sql`` transfers ownership to
``app_user``, the account this process connects with.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session


def main() -> int:
    with get_session() as session:
        populated = session.execute(
            text("SELECT ispopulated FROM pg_matviews WHERE schemaname = 'analytics' AND matviewname = 'job_facts'")
        ).scalar()
        if populated:
            session.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY analytics.job_facts"))
        else:
            # First-ever population cannot use CONCURRENTLY; plain REFRESH is
            # fine here and every nightly run after this one is concurrent.
            session.execute(text("REFRESH MATERIALIZED VIEW analytics.job_facts"))
        rows = session.execute(text("SELECT count(*) FROM analytics.job_facts")).scalar_one()
    print(f"analytics.job_facts refreshed: {rows:,} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
