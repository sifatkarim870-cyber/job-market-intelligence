"""Unit tests for the multi-tier scraper canary runner."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from job_market_intel.scrapers.canary import (
    build_canary_command,
    classify_canary_output,
    classify_tier,
    run_canary_probe,
    select_canary_sources,
)

SAMPLE_SOURCES = [
    {
        "code": "remoteok",
        "group": "api",
        "script": "scripts/run_remoteok_scraper.py",
        "enabled": True,
        "max_env": "REMOTEOK_MAX",
    },
    {"code": "indeed", "group": "browser", "script": "scripts/run_indeed_scraper.py", "enabled": False},
    {"code": "glints", "group": "html", "script": "scripts/run_glints_scraper.py", "enabled": True},
    {"code": "site_a", "group": "html", "script": "scripts/run_html_scraper.py", "enabled": True},
    {"code": "site_b", "group": "browser", "script": "scripts/run_browser_scraper.py", "enabled": True},
]


def test_classify_tier_and_select_canary_sources() -> None:
    assert classify_tier(SAMPLE_SOURCES[0]) == "api"
    assert classify_tier(SAMPLE_SOURCES[2]) == "html_dedicated"
    assert classify_tier(SAMPLE_SOURCES[3]) == "html_generic"
    assert classify_tier(SAMPLE_SOURCES[4]) == "browser"

    picked = select_canary_sources(SAMPLE_SOURCES, tier="all", limit_per_tier=1)
    assert [(t, s["code"]) for t, s in picked] == [
        ("api", "remoteok"),
        ("html_dedicated", "glints"),
        ("html_generic", "site_a"),
        ("browser", "site_b"),
    ]


def test_select_canary_sources_full_sweep_skips_disabled() -> None:
    # limit_per_tier=None = every enabled source; disabled (indeed) excluded.
    picked = select_canary_sources(SAMPLE_SOURCES, tier="all", limit_per_tier=None)
    codes = {s["code"] for _, s in picked}
    assert codes == {"remoteok", "glints", "site_a", "site_b"}
    assert len(picked) == 4


def test_select_canary_only_list_is_not_truncated_by_limit() -> None:
    """Three --only api sources must all be selected even with limit_per_tier=2."""
    extra = [
        {"code": "api_a", "group": "api", "script": "scripts/run_api_a_scraper.py", "enabled": True},
        {"code": "api_b", "group": "api", "script": "scripts/run_api_b_scraper.py", "enabled": True},
        {"code": "api_c", "group": "api", "script": "scripts/run_api_c_scraper.py", "enabled": True},
    ]
    picked = select_canary_sources(
        SAMPLE_SOURCES + extra,
        tier="all",
        limit_per_tier=2,
        only=["api_a", "api_b", "api_c"],
    )
    assert [s["code"] for _, s in picked] == ["api_a", "api_b", "api_c"]


def test_select_canary_include_disabled_revive_path() -> None:
    """--only + --include-disabled lets a quarantined source be probed."""
    disabled_only = select_canary_sources(SAMPLE_SOURCES, tier="all", only=["indeed"])
    assert disabled_only == []  # ignored without include_disabled
    revived = select_canary_sources(SAMPLE_SOURCES, tier="all", only=["indeed"], include_disabled=True)
    assert [(t, s["code"]) for t, s in revived] == [("browser", "indeed")]


def test_round_robin_shards_cover_all_without_overlap() -> None:
    """Phase 2A.7: N shards each take every N-th source; union = all, disjoint."""
    extra = [
        {"code": f"g{i}", "group": "html", "script": "scripts/run_html_scraper.py", "enabled": True}
        for i in range(9)  # 9 generic sources + site_a/site_b from SAMPLE
    ]
    sources = SAMPLE_SOURCES + extra
    shards = [
        {
            s["code"]
            for _, s in select_canary_sources(sources, tier="all", limit_per_tier=None, shard_total=3, shard_idx=i)
        }
        for i in range(3)
    ]
    union = set().union(*shards)
    all_enabled = {s["code"] for s in sources if s.get("enabled")}
    assert union == all_enabled  # every enabled source covered
    for i, a in enumerate(shards):  # disjoint shards (no double-probe per cycle)
        for b in shards[i + 1 :]:
            assert not (a & b)
    assert len(shards[0]) > 0


def test_build_canary_command_caps_jobs() -> None:
    cmd_api, env_api = build_canary_command(SAMPLE_SOURCES[0], python_exe="py")
    # script path resolved to the repo root, not the caller's CWD
    assert cmd_api == [
        "py",
        str(Path(__file__).resolve().parents[3] / "scripts" / "run_remoteok_scraper.py"),
        "--no-db",
    ]
    assert Path(cmd_api[1]).is_absolute()
    assert env_api["REMOTEOK_MAX"] == "3"

    cmd_html, _ = build_canary_command(SAMPLE_SOURCES[3], python_exe="py")
    assert cmd_html == [
        "py",
        str(Path(__file__).resolve().parents[3] / "scripts" / "run_html_scraper.py"),
        "--source",
        "site_a",
        "--max-jobs",
        "3",
        "--no-db",
    ]
    assert "site_a" in cmd_html


def test_classify_canary_output_variants() -> None:
    assert classify_canary_output("Postings fetched: 3\nParsed: 3", 0) == ("OK", 3)
    assert classify_canary_output("403 Forbidden Cloudflare", 1) == ("BLOCKED", 0)
    assert classify_canary_output("getaddrinfo failed", 1) == ("DNS_FAIL", 0)
    assert classify_canary_output("nothing", 0) == ("EMPTY", 0)


def test_a_non_fatal_bot_challenge_is_classified_blocked_not_empty() -> None:
    """A challenge_non_fatal site exits 0; the canary must still say BLOCKED."""
    output = (
        "BROWSER SCRAPER - 104_TW - BLOCKED BY BOT CHALLENGE (non-fatal)\n"
        "https://www.104.com.tw/jobs/search/ returned a bot challenge (matched 'challenge-platform')"
    )
    assert classify_canary_output(output, 0) == ("BLOCKED", 0)


def test_run_canary_probe_handles_timeout() -> None:
    with patch("job_market_intel.scrapers.canary.subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 5)):
        res = run_canary_probe("api", SAMPLE_SOURCES[0], timeout_s=5, python_exe="py")
    assert res.status == "TIMEOUT"
    assert res.returncode == -1
