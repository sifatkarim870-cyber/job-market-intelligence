"""Multi-tier live canary smoke runner across API, HTML, and Browser scrapers.

Usage:
    uv run --no-sync python scripts/run_scraper_canary.py --dry-run
    uv run --no-sync python scripts/run_scraper_canary.py --tier api --limit-per-tier 2
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from job_market_intel.scrapers.canary import (
    TIERS,
    load_sources,
    run_canary_probe,
    select_canary_sources,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sources-file", type=Path, default=Path("config/sources.json"))
    ap.add_argument("--tier", choices=[*TIERS, "all"], default="all")
    ap.add_argument("--limit-per-tier", type=int, default=2)
    ap.add_argument("--only", action="append", default=[])
    ap.add_argument("--timeout", type=int, default=45)
    ap.add_argument("--min-ok-ratio", type=float, default=0.5)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    sources = load_sources(args.sources_file)
    selected = select_canary_sources(
        sources,
        tier=args.tier,
        limit_per_tier=args.limit_per_tier,
        only=args.only,
    )

    print(f"Selected {len(selected)} canary source(s) (tier={args.tier}, dry_run={args.dry_run}):")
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

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps({"counts": dict(counts), "results": [r.to_dict() for r in results]}, indent=2),
            encoding="utf-8",
        )

    ok_ratio = counts["OK"] / len(results) if results else 1.0
    print(f"\nSummary: {dict(counts)} | ok_ratio={ok_ratio:.2%}")
    return 0 if ok_ratio >= args.min_ok_ratio else 1


if __name__ == "__main__":
    sys.exit(main())
