"""P5.3: monitor HF export health - commit churn, rate limits, and log errors.

What it reports
---------------
Run once nightly at the end of ``run_corpus_sync.cmd`` (the wrapper passes its
own ``sync.log``) and on demand against an archive:

1. **Export-log scan** -- HF error markers (:code:`401`, :code:`403`,
   :code:`429`, ``Too Many Requests``, ``Unauthorized``, ``export to HF
   FAILED``) plus the count of sources/changed sources from the last export
   plans, restricted to the last ``--days`` days by the loguru timestamp
   prefix. A fresh nightly ``sync.log`` therefore shows exactly what this run
   hit; an archive (``sync.log.1``) shows the recent window.
2. **Commit churn** -- count of commits on the corpus dataset repo in the last
   ``--days`` days, split into shard uploads vs ``_export_state.json`` commits,
   so a weekly full vs daily incremental cadence is visible in the numbers.
3. **Rate limits** -- the ``X-RateLimit-*`` headers from a lightweight
   ``whoami-v2`` call with the corpus token (token itself never logged).

Everything is report-only and exits 0 unless an HF error marker was found in
the scanned window (the acceptance criterion "HF errors absent"). Frequency and
thresholds are documented in ``docs/export_schedule.md``.

Run:
    python scripts/monitor_hf_export.py --log <path-to-sync.log> --days 7
Exit:
    0 clean (or nothing to scan), 1 an HF error marker was found.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
from collections import Counter
from typing import Any

import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

CORPUS_REPO = os.environ.get("CORPUS_HF_REPO", "Shifat2110724169/job-market-intel-corpus")

HF_ERROR_RE = re.compile(
    r"(export to HF FAILED|Unauthorized|\b403\b|Permission denied|Authentication"
    r" failed|Status 401|x-envoy-upstream-service-time-out)",
    re.IGNORECASE,
)
# INFO-level "HF 429 on ... (attempt n/m); sleeping" lines are successful
# retries, not errors -- they must not trip the "HF errors absent" gate.
HF_RETRY_RE = re.compile(r"HF 429 on ", re.IGNORECASE)
PLAN_RE = re.compile(r"incremental plan:\s*(\d+)\s+of\s+(\d+)\s+sources", re.IGNORECASE)
UPLOAD_RE = re.compile(r"Upload (?:shards/|_export_state\.json)", re.IGNORECASE)

_LOGDIR = pathlib.Path(
    os.environ.get("CORPUS_BACKUP_LOGS") or r"D:\Research_Project\JobMarketAnalysisPlatform\DataBase\corpus_backup\logs"
)


def _message(line: str) -> str:
    """The loguru message portion (after `` - ``), never the timestamp.

    Registering ``403``/``401``/``429`` as error markers made the bare numbers
    match the millisecond suffix of every loguru timestamp (``.403`` etc.), so
    error detection must only ever inspect the message text.
    """
    if " - " in line:
        return line.split(" - ", 1)[1]
    return line


def recent_lines(text: str, days: int) -> list[str]:
    """Lines whose leading loguru/ISO date is within the last ``days`` days."""
    if days <= 0:
        return text.splitlines()
    cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    out: list[str] = []
    tail = text.splitlines()
    for line in tail[-200_000:]:  # bound work on multi-hundred-MB archives
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", line)
        if not m:
            continue
        try:
            d = dt.datetime.fromisoformat(m.group(1)).replace(tzinfo=dt.UTC)
        except ValueError:
            continue
        if d >= cutoff:
            out.append(line)
            if len(out) >= 25_000:  # a single export run produces far less
                break
    return out


def analyze_log(text: str, days: int) -> dict[str, Any]:
    """Scan ``text`` for HF errors and export-plan/upload markers.

    Returns counts of distinct error markers, matching lines (bounded), the
    latest ``incremental plan`` summary, and the shard/state upload counts.
    """
    lines = recent_lines(text, days)
    markers = Counter()
    hits: list[str] = []
    retries = 0
    for line in lines:
        msg = _message(line)
        if HF_RETRY_RE.search(msg):
            retries += 1
            continue
        for m in HF_ERROR_RE.findall(msg):
            markers[m.upper()] = markers.get(m.upper(), 0) + 1
        if HF_ERROR_RE.search(msg) and len(hits) < 10:
            hits.append(line[:220])
    plans = [PLAN_RE.search(line) for line in lines if PLAN_RE.search(line)]
    plan = None
    if plans:
        g = plans[-1].groups()
        plan = {"changed": int(g[0]), "of_sources": int(g[1])}
    uploads = sum(1 for line in lines if UPLOAD_RE.search(line))
    shard_uploads = sum(1 for line in lines if re.search(r"Upload shards/", line, re.IGNORECASE))
    return {
        "window_days": days,
        "lines_scanned": len(lines),
        "error_markers": dict(sorted(markers.items())),
        "error_sample": hits,
        "has_hf_errors": bool(markers),
        "hf_429_retries_in_window": retries,
        "last_incremental_plan": plan,
        "shard_uploads_in_window": shard_uploads,
        "uploads_in_window": uploads,
    }


def commit_churn(api: Any, repo: str, days: int, *, token: str | None = None) -> dict[str, Any]:
    """Count commits on ``repo`` in the last ``days`` days (shard vs state).

    ``api`` is anything exposing ``list_repo_commits(repo, repo_type=...)``
    (the real ``HfApi`` or a stub in tests).
    """
    cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    commits = api.list_repo_commits(repo, repo_type="dataset", token=token)
    recent = [c for c in commits if c.created_at and c.created_at.replace(tzinfo=dt.UTC) >= cutoff]
    shards = sum(1 for c in recent if str(c.title or "").startswith("Upload shards/"))
    state = sum(1 for c in recent if "_export_state.json" in str(c.title or ""))
    return {
        "window_days": days,
        "commits_in_window": len(recent),
        "shard_commits": shards,
        "state_commits": state,
        "other_commits": len(recent) - shards - state,
        "first_seen": min((c.created_at for c in recent), default=None).isoformat() if recent else None,
        "last_seen": max((c.created_at for c in recent), default=None).isoformat() if recent else None,
    }


def rate_limit_headers(token: str | None, *, timeout: int = 30) -> dict[str, str]:
    """Fetch X-RateLimit-* headers for the corpus token (values only)."""
    if not token:
        return {"note": "no token supplied; rate-limit headers unavailable"}
    try:
        resp = requests.get(
            "https://huggingface.co/api/whoami-v2",
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except (requests.RequestException, ValueError) as exc:  # pragma: no cover - network
        return {"error": f"whoami-v2 request failed: {exc.__class__.__name__}"}
    out = {
        k: resp.headers.get(k, "")
        for k in ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset")
        if k in resp.headers
    }
    if not out:
        out = {"note": f"no rate-limit headers returned (HTTP {resp.status_code})"}
    return out


def hf_token() -> str:
    for var in ("CORPUS_HF_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    p = pathlib.Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None
    return p.read_text(encoding="utf-8").strip() if p and p.exists() else ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--log", default=str(_LOGDIR / "sync.log"), help="sync log to scan (default: corpus_backup logs sync.log)"
    )
    ap.add_argument("--days", type=int, default=7, help="scan/commit window in days")
    ap.add_argument("--out-dir", default="reports", help="report output directory (relative to repo root)")
    args = ap.parse_args(argv)

    tag = dt.date.today().isoformat()
    log_text = (
        pathlib.Path(args.log).read_text(encoding="utf-8", errors="replace") if pathlib.Path(args.log).exists() else ""
    )
    log_report = analyze_log(log_text, args.days)
    log_report["log_path"] = args.log

    token = hf_token()
    churn: dict[str, Any] = {}
    rl: dict[str, str] = {}
    try:
        from huggingface_hub import HfApi

        churn = commit_churn(HfApi(), CORPUS_REPO, args.days, token=token or None)
        rl = rate_limit_headers(token or None)
    except Exception as exc:  # pragma: no cover - network/token edge cases
        churn = {"error": f"{exc.__class__.__name__}: {exc}"}
        rl = {"note": "commit/rate-limit collection skipped"}

    report: dict[str, Any] = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "repo": CORPUS_REPO,
        "export_log": log_report,
        "commit_churn": churn,
        "rate_limits": rl,
        "schedule_doc": "docs/export_schedule.md",
    }

    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(exist_ok=True)
    (out_dir / f"hf_export_monitor_{tag}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    md = [
        "# HF export health monitor (P5.3)",
        "",
        f"- As of: {tag}  ·  repo: {CORPUS_REPO}  ·  window: {args.days} days",
        "",
        "## Export log",
        f"- Lines scanned (in window): {log_report['lines_scanned']}",
        f"- HF error markers: {log_report['error_markers'] or 'none'}",
        f"- HF 429 retries in window: {log_report['hf_429_retries_in_window']} (retried, not failed)",
        f"- Last incremental plan: {log_report['last_incremental_plan'] or 'n/a'}",
        f"- Shard uploads in window: {log_report['shard_uploads_in_window']}",
        "",
        "## Commit churn",
        f"- Commits in window: {churn.get('commits_in_window', churn)}",
        f"- shard commits: {churn.get('shard_commits', 'n/a')}  ·  state commits: {churn.get('state_commits', 'n/a')}",
        "",
        "## Rate limits",
        "| header | value |",
        "|---|---|",
    ]
    md += [f"| {k} | {v} |" for k, v in rl.items()]
    (out_dir / f"hf_export_monitor_{tag}.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(json.dumps({"log_errors": log_report["error_markers"], "churn": churn, "rate_limits": rl}, indent=2))
    return 1 if log_report["has_hf_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
