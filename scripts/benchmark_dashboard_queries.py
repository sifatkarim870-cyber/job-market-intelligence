"""Phase 4.3: dashboard query latency benchmark + budget check (read-only).

Runs every dashboard query cold (forces past the cache) against the live DB
and records durations to `reports/dashboard_latency_<date>.json`. The budget
is evidence-based, not aspirational: this host's planner seq-scans ~970k rows
because 69% of postings fall inside the default 30-day window (measured
2027-01-01), so the cold time is set by scan cost until a summary table is
built (documented Phase-6 follow-up; the index added in 4.3 helps deeper
filters but not the default window).

    uv run python scripts/benchmark_dashboard_queries.py
    uv run python scripts/benchmark_dashboard_queries.py --check   # exit 1 if over budget

Budget (cold, this workload, 2027-01-02): 90s total for the 8 queries, 45s
for the worst single query -- a guard against regressions, not a <5s claim.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.dashboard import queries as q  # noqa: E402

REPORTS_DIR = pathlib.Path(__file__).resolve().parents[1] / "reports"

#: (name, callable) list -- force=True bypasses the TTL cache for a cold read.
_CALLS = [
    ("filter_options", lambda: q.get_filter_options(force=True)),
    ("overview", lambda: q.get_overview_metrics(q.DashboardFilters(), force=True)),
    ("skills_and_roles", lambda: q.get_skills_and_roles(q.DashboardFilters(), force=True)),
    ("salary_insights", lambda: q.get_salary_insights(q.DashboardFilters(), force=True)),
    ("pipeline_health", lambda: q.get_pipeline_health(force=True)),
    ("daily_skill_demand", lambda: q.get_daily_skill_demand(force=True)),
    ("scraper_health", lambda: q.get_scraper_health(force=True)),
    ("ml_benchmark", lambda: q.get_ml_benchmark_summary()),
]

#: Evidence-based budget on this laptop (2027-01-02, 983k rows, 69% in the
#: 30-day default window). Not a <5s guarantee; see module docstring.
TOTAL_BUDGET_SECONDS = 90.0
WORST_BUDGET_SECONDS = 45.0


def run() -> dict:
    q.cache_clear()
    results: list[dict] = []
    for name, fn in _CALLS:
        t0 = time.perf_counter()
        try:
            fn()
            status = "ok"
        except Exception as exc:  # noqa: BLE001
            status = f"error: {type(exc).__name__}"
        elapsed = round(time.perf_counter() - t0, 2)
        results.append({"query": name, "seconds": elapsed, "status": status})
        print(f"{name:<20} {elapsed:>8.2f}s {status}")
    total = round(sum(r["seconds"] for r in results), 2)
    worst = round(max((r["seconds"] for r in results), default=0.0), 2)
    return {
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "rows_db_note": "983097 (core.jobs, 2027-01-01)",
        "budget": {"total_seconds": TOTAL_BUDGET_SECONDS, "worst_seconds": WORST_BUDGET_SECONDS},
        "total_seconds": total,
        "worst_seconds": worst,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="exit 1 when over budget")
    args = ap.parse_args(argv)

    data = run()
    path = REPORTS_DIR / f"dashboard_latency_{_dt.datetime.now(_dt.UTC).date().isoformat()}.json"
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(
        f"\ntotal {data['total_seconds']:.2f}s, worst {data['worst_seconds']:.2f}s "
        f"(budget total {data['budget']['total_seconds']}s / worst {data['budget']['worst_seconds']}s)"
    )
    print(f"wrote {path}")

    over = sum(1 for r in data["results"] if r["seconds"] > WORST_BUDGET_SECONDS or r["status"] != "ok")
    if args.check:
        over_total = data["total_seconds"] > TOTAL_BUDGET_SECONDS
        print("BUDGET", "PASS" if not over and not over_total else "FAIL")
        return 1 if (over or over_total) else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
