"""Phase 2A.5: auto-quarantine controller for persistently failing scrapers.

Reads canary results and/or a persisted consecutive-failure ledger, and after
``N`` consecutive non-OK verdicts disables a source in ``config/sources.json``
(with a recorded reason). One transient failure must never quarantine a
source -- the consecutive counter resets on any OK verdict.

Safety:
  * ``--dry-run`` (default) prints what would change, writes nothing.
  * The ledger lives in ``reports/quarantine_state.json`` (per code:
    consecutive non-OK count, last verdict, last change).
  * Only registry entries that exist and are currently *enabled* are
    candidates; disabling is reversible (set ``enabled: true`` by hand or
    ``--reset``).
  * The source's note field records the quarantine reason + date for audit.

Ledger is purely a count of consecutive non-OK verdicts observed by the
canary/CI pipeline; this script does not run probes itself (that is 2A.3's
job) -- feed it the verdict stream (default: reports/canary_<date>.json).

Usage (typical nightly cadence, after the canary sweep):
    uv run python scripts/run_scraper_canary.py --limit-per-tier 0
    uv run python scripts/auto_quarantine.py --dry-run
    uv run python scripts/auto_quarantine.py           # apply after review
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "config" / "sources.json"
REPORTS_DIR = ROOT / "reports"
LEDGER = REPORTS_DIR / "quarantine_state.json"

#: Verdicts that count as a failure for quarantine purposes. OK and DNS_FAIL
#: are not quarantinable: DNS_FAIL is transient infra, not a scraper defect.
FAIL_VERDICTS = {"BLOCKED", "PARSE_FAIL", "EMPTY", "TIMEOUT", "ERROR"}
#: Consecutive failures required before auto-disabling.
DEFAULT_THRESHOLD = 3


def _load_ledger(path: pathlib.Path | None = None) -> dict:
    p = path or LEDGER
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def _save_ledger(ledger: dict, path: pathlib.Path | None = None) -> None:
    p = path or LEDGER
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(ledger, indent=2), encoding="utf-8")


def _load_registry(path: pathlib.Path | None = None) -> tuple[dict | list, list[dict]]:
    """Load the registry, returning (container, sources list).

    The committed file is a dict with ``_comment``/``sources`` keys; we keep
    that shape so writes never restructure the file (a top-level bare list
    would break the workflow matrix and the test suite).
    """
    p = path or REGISTRY
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return data, list(data.get("sources", []))
    return data, list(data)


def _save_registry(container: dict | list, sources: list[dict], path: pathlib.Path | None = None) -> None:
    p = path or REGISTRY
    payload: dict | list
    if isinstance(container, dict):
        payload = dict(container)
        payload["sources"] = sources
    else:
        payload = sources
    p.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _verdicts_from_canary(blob: dict) -> dict[str, str]:
    """Map canary report results -> {code: status} (1 entry per code)."""
    out: dict[str, str] = {}
    for r in blob.get("results", []):
        out[str(r.get("code"))] = str(r.get("status"))
    return out


def auto_quarantine(
    verdicts: dict[str, str],
    *,
    threshold: int = DEFAULT_THRESHOLD,
    dry_run: bool = True,
    registry_path: pathlib.Path | None = None,
    ledger_path: pathlib.Path | None = None,
) -> dict:
    """Apply the consecutive-failure rule. Returns a change report."""
    ledger = _load_ledger(ledger_path)
    container, entries = _load_registry(registry_path)
    now = _dt.datetime.now(_dt.UTC).isoformat()
    by_code = {e.get("code"): e for e in entries}
    changed: list[dict] = []
    ledger_changed: list[str] = []

    for code, verdict in verdicts.items():
        entry = by_code.get(code)
        if entry is None or not entry.get("enabled", True):
            # Unknown or already disabled -> leave it alone.
            continue
        if verdict not in FAIL_VERDICTS:
            ledger.pop(code, None)  # fresh OK resets the streak
            ledger_changed.append(code)
            continue
        state = ledger.get(code, {})
        n = int(state.get("consecutive", 0))
        n += 1
        ledger[code] = {
            "consecutive": n,
            "last_verdict": verdict,
            "last_failed_at": now,
            "quarantined": bool(state.get("quarantined")),
        }
        if n >= threshold:
            note = (str(entry.get("notes") or "")).strip()
            if not note:
                note = f"[AUTO-QUARANTINED {now[:10]}]: {n} consecutive {verdict} canary verdicts"
            elif "AUTO-QUARANTINED" not in note:
                note = f"{note} [AUTO-QUARANTINED {now[:10]}]: {n} consecutive {verdict}"
            entry["enabled"] = False
            entry["notes"] = note
            ledger[code]["quarantined"] = True
            ledger[code]["quarantined_at"] = now
            changed.append({"code": code, "threshold": n, "verdict": verdict})

    if not dry_run:
        _save_ledger(ledger, ledger_path)
        _save_registry(container, entries, registry_path)
    else:
        _save_ledger(ledger, ledger_path)  # ledger always advances; registry only on apply

    return {"changed": changed, "dry_run": dry_run, "threshold": threshold, "streak_reset": ledger_changed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--canary-json", type=pathlib.Path, default=None, help="canary report to read verdicts from")
    ap.add_argument(
        "--verdict", action="append", default=[], help="code=STATUS (repeatable; alternative to --canary-json)"
    )
    ap.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    ap.add_argument("--apply", action="store_true", help="actually disable sources (default: dry-run)")
    ap.add_argument("--reset", action="store_true", help="clear the ledger")
    args = ap.parse_args(argv)

    if args.reset:
        _save_ledger({})
        print("ledger cleared")
        return 0

    verdicts: dict[str, str] = {}
    if args.verdict:
        for item in args.verdict:
            if "=" not in item:
                ap.error(f"--verdict expects code=STATUS, got {item!r}")
            code, status = item.split("=", 1)
            verdicts[code.strip()] = status.strip()
    if args.canary_json:
        blob = json.loads(args.canary_json.read_text(encoding="utf-8"))
        verdicts.update(_verdicts_from_canary(blob))

    if not verdicts:
        print("no verdicts to evaluate (use --canary-json or --verdict)")
        return 0

    report = auto_quarantine(verdicts, threshold=args.threshold, dry_run=not args.apply)
    mode = "DRY-RUN (no registry changes)" if report["dry_run"] else "APPLIED"
    print(
        f"[auto_quarantine] {mode}; threshold={report['threshold']}; "
        f"{len(report['changed'])} source(s) to disable; {len(report['streak_reset'])} streak reset(s)"
    )
    for c in report["changed"]:
        print(f"  - {c['code']}: {c['threshold']}x {c['verdict']}")
    return 1 if report["changed"] and not args.apply else 0


if __name__ == "__main__":
    raise SystemExit(main())
