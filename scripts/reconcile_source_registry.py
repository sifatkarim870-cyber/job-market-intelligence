"""P5.1: reconcile the source registry (config/sources.json vs PostgreSQL vs
per-site HTML JSON configs). Read-only: it writes only reports and an archive
candidate list; it never deletes or disables anything."""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session
from job_market_intel.registry.source_reconcile import SourceRow, build_report

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "sources.json"
SITES_DIR = ROOT / "src" / "job_market_intel" / "scrapers" / "html_scraper" / "sites"
OUT = ROOT / "reports"
TAG = "2026-12-30"


def _config_entries() -> dict[str, dict]:
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    sources = data["sources"] if isinstance(data, dict) and "sources" in data else data
    return {str(e.get("code")): e for e in sources if e.get("code")}


def _site_codes() -> set[str]:
    return {p.stem for p in SITES_DIR.glob("*.json")}


def main() -> int:
    entries = _config_entries()
    site_codes = _site_codes()
    enabled = {code for code, e in entries.items() if e.get("enabled")}
    groups = {code: str(e.get("group", "")) for code, e in entries.items()}

    db_rows: dict[str, dict] = {}
    with get_session() as session:
        rows = session.execute(
            text(
                """
                SELECT s.source_code, s.is_active,
                       (SELECT count(*) FROM core.jobs j WHERE j.source_id = s.source_id) AS rows,
                       (SELECT max(j.last_scraped_at::date) FROM core.jobs j
                          WHERE j.source_id = s.source_id) AS last_date
                FROM ref.sources s
                """
            )
        ).all()
        db_rows = {str(r[0]): {"active": bool(r[1]), "rows": int(r[2] or 0), "last_date": r[3]} for r in rows}

    all_codes = sorted(set(entries) | set(db_rows))
    source_rows: list[SourceRow] = []
    for code in all_codes:
        entry = entries.get(code)
        db = db_rows.get(code)
        source_rows.append(
            SourceRow(
                code=code,
                enabled=bool(entry.get("enabled")) if entry else False,
                group=groups.get(code, ""),
                db_rows=int(db["rows"]) if db else 0,
                db_active=bool(db["active"]) if db else False,
                last_row_date=db["last_date"] if db else None,
                site_json=code in site_codes,
                in_config=code in entries,
            )
        )

    report = build_report(source_rows, as_of=date(2026, 12, 30))
    html_missing = sorted(c for c, g in groups.items() if g == "html" and c not in site_codes)
    report["discrepancies"] = {
        "html_config_count": sum(1 for c in groups.values() if c == "html"),
        "html_site_json_count": len(site_codes),
        "html_missing_site_json": html_missing,
        "disabled_but_active_count": report["counts"].get("disabled_but_active", 0),
        "db_only_count": report["counts"].get("db_only", 0),
    }
    report["generated_at"] = datetime.now(UTC).isoformat()

    OUT.mkdir(exist_ok=True)
    (OUT / f"source_registry_reconciliation_{TAG}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# Source registry reconciliation (P5.1)",
        "",
        f"- As of: {TAG}",
        f"- thresholds: dormant days {report['thresholds']['DORMANT_DAYS_THRESHOLD']}, "
        f"config-only max days {report['thresholds']['CONFIG_ONLY_MAX_DAYS']}",
        "",
        "## Counts by bucket",
        "| bucket | count |",
        "|---|---:|",
    ]
    lines += [f"| {k} | {v} |" for k, v in sorted(report["counts"].items())]
    lines += [
        "",
        "## Discrepancies",
        "| item | value |",
        "|---|---:|",
        f"| html config entries | {report['discrepancies']['html_config_count']} |",
        f"| html site JSON files | {report['discrepancies']['html_site_json_count']} |",
        f"| html missing site JSON | {len(html_missing)} (`{', '.join(html_missing[:8])}`...) |",
        f"| disabled but active | {report['discrepancies']['disabled_but_active_count']} |",
        f"| db-only codes | {report['discrepancies']['db_only_count']} |",
    ]
    lines += [
        "",
        "## Archive candidates (review only; nothing was deleted)",
    ]
    cands = report["archive_candidates"]
    for bucket in ("dormant_enabled", "config_only", "db_only", "disabled_but_active"):
        codes = cands.get(bucket, [])
        lines.append(f"- **{bucket}** ({len(codes)}): {', '.join(codes[:12])}{' …' if len(codes) > 12 else ''}")
    (OUT / f"source_registry_reconciliation_{TAG}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    with (OUT / f"source_registry_archive_candidates_{TAG}.jsonl").open("w", encoding="utf-8") as fh:
        for bucket in ("dormant_enabled", "config_only", "db_only", "disabled_but_active"):
            for code in cands.get(bucket, []):
                fh.write(json.dumps({"code": code, "bucket": bucket, "as_of": TAG}) + "\n")

    print(f"registry: {len(all_codes)} codes; enabled={len(enabled)}")
    print("counts:", report["counts"])
    print("html discrepancy:", len(html_missing), "missing site json")
    print(f"wrote {OUT / f'source_registry_reconciliation_{TAG}.{{json,md}}'} + archive candidates")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
