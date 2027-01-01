"""Phase 1.2: generate the per-source DQ scorecard report.

Reads ``analytics.v_dq_scorecard`` (read-only) and writes a Markdown report to
``reports/dq_scorecard_<date>.md`` plus a JSON snapshot for trend tracking:

    uv run python scripts/publish_dq_scorecard.py

Covers the master plan scorecard dimensions (title match, category, industry,
country, posting-date source, description, skills, salary disclosure + the P1.1
validity kernel, duplicates). Rows are canonical jobs only
(``is_duplicate_of IS NULL``), per source, sorted by job volume.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib

from sqlalchemy import text

from job_market_intel.db import get_engine

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / "reports"

_SQL = """
SELECT
    source_code,
    source_name,
    jobs_total,
    title_matched,
    category_set,
    industry_set,
    country_set,
    dates_source,
    skills_set,
    has_description,
    salary_rows,
    salary_disclosed,
    salary_valid,
    dup_flagged
FROM analytics.v_dq_scorecard
ORDER BY jobs_total DESC
"""


def _pct(numerator: int, denominator: int) -> float:
    return round(100.0 * numerator / denominator, 1) if denominator else 0.0


def fetch_rows() -> list[dict]:
    with get_engine().connect() as conn:
        rows = conn.execute(text(_SQL)).mappings().all()
    return [dict(r) for r in rows]


def render(rows: list[dict], generated_at: str) -> tuple[str, dict]:
    totals = {
        "jobs_total": sum(r["jobs_total"] for r in rows),
        "title_matched": sum(r["title_matched"] for r in rows),
        "category_set": sum(r["category_set"] for r in rows),
        "industry_set": sum(r["industry_set"] for r in rows),
        "country_set": sum(r["country_set"] for r in rows),
        "dates_source": sum(r["dates_source"] for r in rows),
        "skills_set": sum(r["skills_set"] for r in rows),
        "has_description": sum(r["has_description"] for r in rows),
        "salary_disclosed": sum(r["salary_disclosed"] for r in rows),
        "salary_valid": sum(r["salary_valid"] for r in rows),
        "dup_flagged": sum(r["dup_flagged"] for r in rows),
    }
    lines = [
        "# Data Quality Scorecard",
        "",
        f"Generated: {generated_at} (canonical jobs only, `is_duplicate_of IS NULL`).",
        "",
        "## Corpus-wide rates",
        "",
        "| Dimension | Rate |",
        "|---|---:|",
        f"| Title matched | {_pct(totals['title_matched'], totals['jobs_total'])}% |",
        f"| Category set | {_pct(totals['category_set'], totals['jobs_total'])}% |",
        f"| Industry set | {_pct(totals['industry_set'], totals['jobs_total'])}% |",
        f"| Country resolved | {_pct(totals['country_set'], totals['jobs_total'])}% |",
        f"| Publisher-supplied posting date | {_pct(totals['dates_source'], totals['jobs_total'])}% |",
        f"| Description present | {_pct(totals['has_description'], totals['jobs_total'])}% |",
        f"| Skills extracted | {_pct(totals['skills_set'], totals['jobs_total'])}% |",
        f"| Salary disclosed | {_pct(totals['salary_disclosed'], totals['jobs_total'])}% |",
        f"| Salary valid (P1.1 kernel, of disclosed) | {_pct(totals['salary_valid'], totals['salary_disclosed'])}% |",
        f"| Duplicate-flagged | {_pct(totals['dup_flagged'], totals['jobs_total'])}% |",
        "",
        f"Sources with rows: **{len(rows)}** · total canonical jobs: **{totals['jobs_total']:,}**.",
        "",
        "## Per-source scorecard",
        "",
        "| source_code | jobs | title% | cat% | ind% | country% | date-src% | "
        "desc% | skills% | sal.discl.% | sal.valid%(of discl.) | dup",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            "| {} | {:,} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {:,}".format(
                r["source_code"],
                r["jobs_total"],
                _pct(r["title_matched"], r["jobs_total"]),
                _pct(r["category_set"], r["jobs_total"]),
                _pct(r["industry_set"], r["jobs_total"]),
                _pct(r["country_set"], r["jobs_total"]),
                _pct(r["dates_source"], r["jobs_total"]),
                _pct(r["has_description"], r["jobs_total"]),
                _pct(r["skills_set"], r["jobs_total"]),
                _pct(r["salary_disclosed"], r["jobs_total"]),
                _pct(r["salary_valid"], r["salary_disclosed"]),
                r["dup_flagged"],
            )
        )
    md = "\n".join(lines) + "\n"
    snapshot = {"generated_at": generated_at, "totals": totals, "sources": rows}
    return md, snapshot


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default=str(REPORT_DIR), help="where to write the report (default reports/)")
    args = ap.parse_args(argv)
    generated_at = _dt.datetime.now(_dt.UTC).isoformat()
    md, snapshot = render(fetch_rows(), generated_at)
    out = pathlib.Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    date_str = generated_at[:10]
    md_path = out / f"dq_scorecard_{date_str}.md"
    json_path = out / f"dq_scorecard_{date_str}.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
    print(f"wrote {md_path} and {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
