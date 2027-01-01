"""Phase 2A.1: per-source scraper inventory sign-off.

Read-only. Joins the five sources of truth about a scraper into one dated
report (``reports/scraper_status_<date>.{md,json}``):

  1. config/sources.json registry entry (code, group, script, enabled, timeout)
  2. the runner script's existence (run_<code>_scraper.py for bespoke; the
     shared engines for group html/browser use their own runners)
  3. a direct test reference (test_<code>.py or test_<code>_*.py anywhere
     under tests/)
  4. live DB rows + last_scraped_at per source (read-only, canonical count)
  5. CI-matrix eligibility == registry ``enabled``

The report is the single place a reviewer checks "which source is verified,
fresh, and on the cron" -- the input to the Phase 2A.3 canary and the
freshness SLA (2A.4). Exit code 0 always (the report is informational; CI
breakage is signalled by check_sources_registry.py and the canaries).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib

from sqlalchemy import create_engine, text

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / "reports"
REGISTRY = ROOT / "config" / "sources.json"
TESTS_DIR = ROOT / "tests"
DEFAULT_DSN = os.environ.get(
    "LOCAL_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"),
)
STALE_DAYS = 30
#: Phase 2A.4 freshness SLA: an enabled source must have been scraped within
#: this many days to count as "fresh".
SLA_DAYS = 7


def _registry_entries() -> list[dict]:
    import json as _json

    reg = _json.loads(REGISTRY.read_text(encoding="utf-8"))
    return reg if isinstance(reg, list) else reg.get("sources", [])


def _test_refs(codes: set[str]) -> set[str]:
    """source_code values with a directly named test reference.

    A source counts as directly tested when any test file matches
    ``test_<code>.py`` or ``test_<code>_*.py`` (the audit's "directly named
    test" definition), or when a test lives under
    ``tests/unit/scrapers/<code>/`` (the per-source test-dir convention).
    Prefix matching (rather than token splitting) is required because source
    codes contain underscores themselves (e.g. ``acbar_jobs``).
    """
    test_files = [t.name for t in TESTS_DIR.rglob("test_*.py")]
    direct: set[str] = set()
    for code in codes:
        if any(f"{name}" == f"test_{code}.py" or f"{name}".startswith(f"test_{code}_") for name in test_files):
            direct.add(code)
            continue
        if (TESTS_DIR / "unit" / "scrapers" / code).is_dir():
            direct.add(code)
    return direct


def _db_rows(dsn: str) -> dict[str, dict]:
    engine = create_engine(dsn)
    rows: dict[str, dict] = {}
    try:
        with engine.connect() as conn:
            for code, count, last_scraped, is_dup in conn.execute(
                text(
                    "SELECT s.source_code, count(j.job_id) AS row_count, "
                    "max(j.last_scraped_at) AS last_scraped, "
                    "count(*) FILTER (WHERE j.is_duplicate_of IS NOT NULL) AS dup_flag "
                    "FROM core.jobs j JOIN ref.sources s USING (source_id) "
                    "GROUP BY s.source_code"
                )
            ).all():
                rows[str(code)] = {"rows": int(count), "last_scraped": str(last_scraped), "dup_flag": int(is_dup)}
    finally:
        engine.dispose()
    return rows


def build_report(dsn: str) -> tuple[list[dict], dict]:
    entries = _registry_entries()
    direct = _test_refs({e.get("code") or "?" for e in entries})
    db = _db_rows(dsn)
    now = _dt.datetime.now(_dt.UTC)

    sources = []
    for entry in sorted(entries, key=lambda e: (e.get("group") or "", e.get("code") or "")):
        code = entry.get("code") or "?"
        group = entry.get("group") or "?"
        enabled = bool(entry.get("enabled", True))
        script = ROOT / (entry.get("script") or "")
        runner_ok = script.exists()
        has_test = code in direct
        dbrow = db.get(code, {})
        last = dbrow.get("last_scraped")
        stale = False
        sla_breached = False
        if last and last != "None":
            try:
                age_days = (
                    _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                ).days
                stale = age_days > STALE_DAYS
                sla_breached = age_days > SLA_DAYS
            except ValueError:
                stale = False
        if enabled and not last and dbrow.get("rows", 0) == 0:
            # Enabled but never produced a row: the freshness SLA is breached
            # by definition (nothing to show).
            sla_breached = True
        sources.append(
            {
                "code": code,
                "group": group,
                "enabled": enabled,
                "script": entry.get("script") or "",
                "runner_ok": runner_ok,
                "timeout_min": entry.get("timeout"),
                "max_env": entry.get("max_env") or ("" if group in ("html", "browser") else None),
                "has_direct_test": has_test,
                "db_rows": dbrow.get("rows", 0),
                "dup_flag_rows": dbrow.get("dup_flag", 0),
                "last_scraped": last if last and last != "None" else None,
                "stale_gt_30d": stale,
                f"sla_breached_gt_{SLA_DAYS}_d": sla_breached,
                "bespoke_package": bool(
                    (ROOT / "src" / "job_market_intel" / "scrapers" / code).is_dir()
                    and (ROOT / f"scripts/run_{code}_scraper.py").exists()
                ),
            }
        )

    summary = {
        "generated_at": now.isoformat(),
        "registry_total": len(sources),
        "enabled": sum(1 for s in sources if s["enabled"]),
        "disabled": sum(1 for s in sources if not s["enabled"]),
        "bespoke_count": sum(1 for s in sources if s["bespoke_package"]),
        "runner_missing": [s["code"] for s in sources if not s["runner_ok"]],
        "bespoke_without_direct_test": [
            s["code"] for s in sources if s["bespoke_package"] and not s["has_direct_test"]
        ],
        "sla_breached_enabled": [s["code"] for s in sources if s["enabled"] and s[f"sla_breached_gt_{SLA_DAYS}_d"]],
        "stale_gt_30d_enabled": [s["code"] for s in sources if s["enabled"] and s["stale_gt_30d"]],
        "zero_db_rows_enabled": [s["code"] for s in sources if s["enabled"] and s["db_rows"] == 0],
        "db_only_no_registry": sorted(set(db.keys()) - {s["code"] for s in sources}),
        "registry_only_no_rows": sorted({s["code"] for s in sources if s["db_rows"] == 0 if s["code"] not in db}),
    }
    return sources, summary


def render(sources: list[dict], summary: dict) -> str:
    lines = [
        "# Scraper Inventory (Phase 2A.1)",
        "",
        f"Generated: {summary['generated_at']} · registry **{summary['registry_total']}** "
        f"({summary['enabled']} enabled / {summary['disabled']} disabled).",
        "",
        "## Sign-off flags",
        "",
        "| Flag | Count | Codes |",
        "|---|---:|---|",
        f"| Missing runner script | {len(summary['runner_missing'])} | {', '.join(summary['runner_missing']) or '-'} |",
        f"| Bespoke package without direct test | {len(summary['bespoke_without_direct_test'])} | "
        f"{', '.join(summary['bespoke_without_direct_test']) or '-'} |",
        f"| Enabled but stale >{STALE_DAYS}d | {len(summary['stale_gt_30d_enabled'])} | "
        f"{', '.join(summary['stale_gt_30d_enabled']) or '-'} |",
        f"| Enabled SLA breached (> {SLA_DAYS}d since scrape) | {len(summary['sla_breached_enabled'])} | "
        f"{', '.join(summary['sla_breached_enabled'][:60]) or '-'} |",
        f"| Enabled with zero DB rows | {len(summary['zero_db_rows_enabled'])} | "
        f"{', '.join(summary['zero_db_rows_enabled']) or '-'} |",
        f"| DB-only (no registry entry) | {len(summary['db_only_no_registry'])} | "
        f"{', '.join(summary['db_only_no_registry'][:40]) or '-'} |",
        "",
        "> Generic-engine sources (groups html/browser) are not flagged for "
        "per-source tests: they are covered by engine-level tests and the "
        "Phase 2A.7 config sweep instead.",
        "",
        "## Per-source status",
        "",
        "| code | group | en | rows | dup | last_scraped | stale>30d | SLA>7d | runner | test | bespoke |",
        "|---|---|---|---:|---:|---|:---:|:---:|:---:|:---:|:---:|",
    ]
    for s in sources:
        lines.append(
            f"| {s['code']} | {s['group']} | {'Y' if s['enabled'] else 'N'} | {s['db_rows']:,} | "
            f"{s['dup_flag_rows']:,} | {s['last_scraped'] or '-'} | {'Y' if s['stale_gt_30d'] else '-'} | "
            f"{'Y' if s[f'sla_breached_gt_{SLA_DAYS}_d'] else '-'} | "
            f"{'Y' if s['runner_ok'] else 'MISS'} | {'Y' if s['has_direct_test'] else '-'} | "
            f"{'Y' if s['bespoke_package'] else '-'} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    ap.add_argument("--out-dir", default=str(REPORT_DIR))
    args = ap.parse_args(argv)

    sources, summary = build_report(args.dsn)
    md = render(sources, summary)
    out = pathlib.Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now(_dt.UTC).date().isoformat()
    md_path = out / f"scraper_status_{stamp}.md"
    json_path = out / f"scraper_status_{stamp}.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(json.dumps({"summary": summary, "sources": sources}, indent=2, default=str), encoding="utf-8")
    print(f"wrote {md_path} and {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
