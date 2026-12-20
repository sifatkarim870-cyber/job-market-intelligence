"""CLI to populate analytics.skill_demand_daily from deduplicated core.jobs + bridge.job_skills."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.analytics import refresh_skill_demand_daily
from job_market_intel.db.session import get_session


def main() -> int:
    with get_session() as session:
        count = refresh_skill_demand_daily(session)
    print(f"analytics.skill_demand_daily upserted: {count:,} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
