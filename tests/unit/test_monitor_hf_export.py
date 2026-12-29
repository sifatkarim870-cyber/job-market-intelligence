"""P5.3: unit tests for scripts/monitor_hf_export.py (pure parts)."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("monitor_hf_export_ut", ROOT / "scripts" / "monitor_hf_export.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MON = _load()


@dataclass(frozen=True)
class FakeCommit:
    created_at: datetime
    title: str


def now() -> datetime:
    return datetime.now(UTC)


def test_analyze_log_flags_real_errors_and_not_retries():
    lines = [
        "2026-12-30 04:00:00.000 | INFO | main:1 - export started",
        "2026-12-30 04:00:05.123 | INFO | exporter:99 - "
        "HF 429 on read _export_state.json (attempt 1/5); sleeping 60s...",
        "2026-12-30 04:01:00.000 | INFO | exporter:99 - "
        "HF 429 on read _export_state.json (attempt 2/5); sleeping 60s...",
        "2026-12-30 04:05:00.000 | ERROR | exporter:120 - Unauthorized: Bad credentials",
        "2026-12-30 04:06:00.000 | INFO | exporter:99 - Upload shards/source=reed/dt=2026-12-30/part-0.parquet ...",
        "2026-12-30 04:06:01.000 | INFO | exporter:99 - Upload shards/source=reed/dt=2026-12-30/part-0.parquet ...",
        "2026-12-30 04:07:00.000 | INFO | exporter:99 - incremental plan: 3 of 11074 sources",
    ]
    report = MON.analyze_log("\n".join(lines), days=7)
    assert report["has_hf_errors"] is True
    # 429 retries are NOT errors; Unauthorized is.
    assert "UNAUTHORIZED" in report["error_markers"]
    assert report["hf_429_retries_in_window"] == 2
    assert report["shard_uploads_in_window"] == 2
    assert report["last_incremental_plan"] == {"changed": 3, "of_sources": 11074}


def test_analyze_log_clean_log_is_clean():
    lines = [
        "2026-12-30 04:00:00.000 | INFO | main:1 - pull done",
        "2026-12-30 04:05:00.000 | INFO | exporter:99 - no source changed since its last export; nothing to upload",
    ]
    report = MON.analyze_log("\n".join(lines), days=7)
    assert report["has_hf_errors"] is False
    assert report["error_markers"] == {}
    assert report["hf_429_retries_in_window"] == 0


def test_analyze_log_does_not_false_positive_on_timestamp_millis():
    # Loguru timestamps end in .403/.401/.429 and shard filenames embed
    # ...T055403Z-style millis - the bare-number markers must never match
    # those tokens, only real HTTP status lines.
    lines = [
        "2026-12-30 04:00:00.403 | INFO | main:1 - pull done",
        "2026-12-30 04:00:01.429 | INFO | main:1 - merge ok",
        "2026-12-30 04:05:00.000 | INFO | main:1 - 12 rows in "
        "shards/source=51job/dt=2026-12-24/part-20261224T055403Z.parquet",
        "2026-12-30 04:06:00.000 | ERROR | main:1 - HTTP Error 403 while requesting commit",
    ]
    report = MON.analyze_log("\n".join(lines), days=7)
    assert report["has_hf_errors"] is True
    assert report["error_markers"] == {"403": 1}
    assert report["hf_429_retries_in_window"] == 0


def test_analyze_log_respects_window_days():
    old = (
        f"{(now() - timedelta(days=20)).date().isoformat()} 04:00:00.000 "
        "| ERROR | main:1 - Unauthorized: Bad credentials"
    )
    fresh = f"{now().date().isoformat()} 04:00:00.000 | INFO | main:1 - ok"
    # days=7 window: stale error excluded
    report = MON.analyze_log(f"{old}\n{fresh}", days=7)
    assert report["has_hf_errors"] is False
    # no window bound (days=0): everything scanned
    report_all = MON.analyze_log(f"{old}\n{fresh}", days=0)
    assert report_all["has_hf_errors"] is True


class _FakeApi:
    def __init__(self, commits):
        self._commits = commits

    def list_repo_commits(self, repo, repo_type="dataset", token=None):
        return self._commits


def test_commit_churn_recent_counts():
    api = _FakeApi(
        [
            FakeCommit(now() - timedelta(days=1), "Upload shards/source=a/dt=.../part-0.parquet with huggingface_hub"),
            FakeCommit(now() - timedelta(days=2), "Upload _export_state.json with huggingface_hub"),
            FakeCommit(now() - timedelta(days=30), "Upload shards/source=old/... old"),
        ]
    )
    churn = MON.commit_churn(api, "org/repo", days=7)
    assert churn["commits_in_window"] == 2
    assert churn["shard_commits"] == 1
    assert churn["state_commits"] == 1


def test_commit_churn_marks_old_shards_outside_window():
    api = _FakeApi([FakeCommit(now() - timedelta(days=30), "Upload shards/source=old/...")])
    churn = MON.commit_churn(api, "org/repo", days=7)
    assert churn["commits_in_window"] == 0
    assert churn["shard_commits"] == 0
