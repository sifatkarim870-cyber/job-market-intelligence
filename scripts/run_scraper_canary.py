"""Multi-tier live canary smoke runner across API, HTML, and Browser scrapers.

Usage:
    uv run --no-sync python scripts/run_scraper_canary.py --dry-run
    uv run --no-sync python scripts/run_scraper_canary.py --tier api --limit-per-tier 2
    uv run --no-sync python scripts/run_scraper_canary.py --limit-per-tier 0   # FULL sweep: every enabled source

Writes reports/canary_<date>.{md,json} by default (persistent, per-run
results) unless --json-out/--no-report is given. A full sweep
(--limit-per-tier 0) is the Phase 2A.3 round that annotates the scraper
inventory and feeds the freshness SLA + auto-quarantine lists.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from collections import Counter
from pathlib import Path

from job_market_intel.scrapers.canary import (
    TIERS,
    CanaryResult,
    load_sources,
    run_canary_probe,
    select_canary_sources,
)

REPORT_DIR = Path(__file__).resolve().parents[1] / "reports"


def _render_md(results: list[CanaryResult], generated_at: str) -> str:
    counts = Counter(r.status for r in results)
    lines = [
        "# Scraper Canary Results (Phase 2A.3)",
        "",
        f"Generated: {generated_at} · {len(results)} probes.",
        "",
        "| Status | Count |",
        "|---|---:|",
    ]
    for status in sorted(counts):
        lines.append(f"| {status} | {counts[status]} |")
    lines.append("")
    lines.append("| code | tier | status | rows | dur(s) | detail |")
    lines.append("|---|---|---|---:|---:|---|")
    for r in sorted(results, key=lambda r: (r.tier, r.code)):
        detail = (r.detail or "").replace("|", "/")[:100]
        lines.append(f"| {r.code} | {r.tier} | {r.status} | {r.postings_count} | {r.duration_s:.1f} | {detail} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sources-file", type=Path, default=Path("config/sources.json"))
    ap.add_argument("--tier", choices=[*TIERS, "all"], default="all")
    #: 0 = every enabled source in the tier (full sweep); >0 = that many.
    ap.add_argument("--limit-per-tier", type=int, default=2, metavar="N|0")
    ap.add_argument("--only", action="append", default=[])
    ap.add_argument(
        "--include-disabled",
        action="store_true",
        help="allow --only to probe disabled (quarantined) sources; revive path",
    )
    ap.add_argument(
        "--shard-total",
        type=int,
        default=0,
        metavar="N",
        help="Phase 2A.7 rotating sweep: split each tier into N round-robin shards",
    )
    ap.add_argument("--shard-idx", type=int, default=0, metavar="i", help="run shard i (0..N-1) of the sweep")
    ap.add_argument("--timeout", type=int, default=45)
    ap.add_argument("--min-ok-ratio", type=float, default=0.5)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--json-out", type=Path, default=None, help="override report JSON path (default reports/canary_<date>.json)"
    )
    ap.add_argument("--no-report", action="store_true", help="do not write reports/canary_<date>.{md,json}")
    args = ap.parse_args(argv)

    sources = load_sources(args.sources_file)
    limit = None if args.limit_per_tier <= 0 else args.limit_per_tier
    selected = select_canary_sources(
        sources,
        tier=args.tier,
        limit_per_tier=limit,
        only=args.only,
        include_disabled=args.include_disabled,
        shard_total=args.shard_total,
        shard_idx=args.shard_idx,
    )

    shard_note = f", shard {args.shard_idx}/{args.shard_total}" if args.shard_total else ""
    full = "" if limit is None else f" (limit {limit}/tier)"
    print(f"Selected {len(selected)} canary source(s) (tier={args.tier}, dry_run={args.dry_run}){full}{shard_note}:")
    for tier, src in selected:
        print(f"  - [{tier}] {src['code']} -> {src['script']}")

    if args.dry_run:
        return 0

    results = [run_canary_probe(tier, src, timeout_s=args.timeout) for tier, src in selected]
    counts = Counter(r.status for r in results)
    print("\nCanary Results:")
    for r in results:
        print(
            f"  [{r.status:<8}] [{r.tier:<14}] {r.code:<28} "
            f"({r.duration_s:>5.1f}s, n={r.postings_count}) {r.detail[:90]}"
        )

    if not args.no_report:
        generated_at = _dt.datetime.now(_dt.UTC).isoformat()
        date_str = generated_at[:10]
        json_path = args.json_out or REPORT_DIR / f"canary_{date_str}.json"
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(
                {"generated_at": generated_at, "counts": dict(counts), "results": [r.to_dict() for r in results]},
                indent=2,
            ),
            encoding="utf-8",
        )
        md_path = json_path.with_name(json_path.name.replace(".json", ".md"))
        md_path.write_text(_render_md(results, generated_at), encoding="utf-8")
        print(f"report written: {json_path} and {md_path}")

    ok_ratio = counts["OK"] / len(results) if results else 1.0
    print(f"\nSummary: {dict(counts)} | ok_ratio={ok_ratio:.2%}")
    return 0 if ok_ratio >= args.min_ok_ratio else 1


if __name__ == "__main__":
    sys.exit(main())
