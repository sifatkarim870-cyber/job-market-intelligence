"""Phase 6.1: daily health summary (per-step rc + overall) for run_all.cmd.

Writes ``reports/daily_health_<date>.json`` (and prints a table) from the
exit codes of each pipeline stage. Called by ``scripts/run_all.cmd`` with
``--<stage>=<rc>`` pairs; unknown stages warn but don't fail. Overall is the
worst rc (0 = all green).

Usage:
    python scripts/daily_health_summary.py --sync 0 --dq 0 --metrics 1 --backup 0
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    known = ("sync", "parity", "dq", "metrics", "docs", "backup", "health", "alert")
    for stage in known:
        ap.add_argument(f"--{stage}", type=int, default=None)
    args = ap.parse_args(argv)

    rcs = {s: getattr(args, s) for s in known}
    present = {s: rc for s, rc in rcs.items() if rc is not None}
    overall = max(present.values(), default=0)
    payload = {
        "date": _dt.date.today().isoformat(),
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "stages": present,
        "overall_rc": overall,
        "verdict": "ok" if overall == 0 else "failing",
    }
    REPORTS.mkdir(parents=True, exist_ok=True)
    out = REPORTS / f"daily_health_{payload['date']}.json"
    out.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    print(f"daily health {payload['date']}:")
    for s in known:
        if s in present:
            print(f"  {s:<9} {'PASS' if present[s] == 0 else 'FAIL'} rc={present[s]}")
    print(f"  overall   {'PASS' if overall == 0 else 'FAIL'} rc={overall}")
    print(f"wrote {out.relative_to(ROOT)}")
    return 0 if overall == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
