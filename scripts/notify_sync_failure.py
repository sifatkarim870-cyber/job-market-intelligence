"""Minimal sync-failure alert seed (Phase 0.6).

The nightly corpus sync folds every stage's exit code into FINAL_RC
(scripts/run_corpus_sync.cmd); with no alerting, a non-zero result only shows
up in Task Scheduler's LastTaskResult and in sync.log. That is how the
2026-12-31 runs ended 1067/267009 without anyone noticing until the re-audit.

This script turns a failed sync into a visible artifact:

    uv run python scripts/notify_sync_failure.py --rc <code> --stage <name>

- Always writes reports/SYNC_ALERT_<date>.json + .md (the dashboard and
  docs/health files can surface it), rotated per day.
- If SYNC_ALERT_WEBHOOK_URL is set, posts a short JSON message to it (generic
  webhook sink -- Slack/Teams/Discord/Gotify all accept a JSON body; hook
  formatting lives in config, not here). Without that env var this step is a
  local-only no-op write, so CI and setups with no webhook stay green.
- Returns 0 always: alerting must never make the sync "more failed".

Phase 6 will replace this seed with the central notifier (per-source alerts,
failure-rate thresholds, dashboard health board). Until then, every non-zero
sync leaves a dated alert file that is impossible to miss.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
from typing import Any

#: Repo-relative alert output directory (created on demand).
REPO = pathlib.Path(__file__).resolve().parents[1]
ALERT_DIR = REPO / "reports"


def _stages(rc_by_stage: str) -> dict[str, int]:
    """Parse ``pull=1 parity=0 merge=0 ...`` into a mapping."""
    out: dict[str, int] = {}
    for token in rc_by_stage.split():
        if "=" in token:
            key, _, value = token.partition("=")
            try:
                out[key] = int(value)
            except ValueError:
                continue
    return out


def build_payload(*, rc: int, stage: str, details: str, stages: dict[str, int]) -> dict[str, Any]:
    now = _dt.datetime.now(_dt.UTC)
    return {
        "source": "run_corpus_sync",
        "level": "ERROR",
        "title": f"Corpus sync FAILED (rc={rc})",
        "rc": rc,
        "stage": stage,
        "stages": stages,
        "details": details[:2000],
        "timestamp": now.isoformat(),
    }


def write_alert_file(payload: dict[str, Any]) -> pathlib.Path:
    day = _dt.datetime.now(_dt.UTC).date().isoformat()
    ALERT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = ALERT_DIR / f"SYNC_ALERT_{day}.json"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    md_path = ALERT_DIR / f"SYNC_ALERT_{day}.md"
    failed = ", ".join(f"{k}={v}" for k, v in (payload.get("stages") or {}).items() if v)
    md_path.write_text(
        "## SYNC ALERT\n\n"
        f"**{payload['title']}**\n\n"
        f"- timestamp: {payload['timestamp']}\n"
        f"- rc: {payload['rc']}\n"
        f"- stage: {payload['stage']}\n"
        f"- failing stages: {failed or '(whole run)'}\n"
        f"- details: {payload['details']}\n",
        encoding="utf-8",
    )
    return json_path


def _post_webhook(url: str, payload: dict[str, Any]) -> bool:
    """Best-effort generic webhook POST; never raises (alerting is fire-and-forget)."""
    try:
        import urllib.request

        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - caller-provided hook
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 - alerting must never fail the sync
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rc", type=int, required=True, help="final sync exit code")
    ap.add_argument("--stage", default="final", help="stage that failed (e.g. export)")
    ap.add_argument("--details", default="", help="extra context (e.g. sync.log tail)")
    ap.add_argument("--rc-by-stage", default="", help="'pull=1 parity=0 ...' per-stage codes")
    args = ap.parse_args(argv)

    if args.rc == 0:
        # Nothing to alert on; leave any stale alert file (operator sees it).
        return 0

    payload = build_payload(
        rc=args.rc,
        stage=args.stage,
        details=args.details,
        stages=_stages(args.rc_by_stage),
    )
    path = write_alert_file(payload)
    print(f"[notify_sync_failure] alert written: {path}")

    webhook = os.environ.get("SYNC_ALERT_WEBHOOK_URL", "").strip()
    if webhook:
        ok = _post_webhook(webhook, payload)
        print(f"[notify_sync_failure] webhook delivered={ok}")
    else:
        print("[notify_sync_failure] SYNC_ALERT_WEBHOOK_URL unset; local alert file only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
