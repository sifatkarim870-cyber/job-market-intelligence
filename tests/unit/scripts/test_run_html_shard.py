"""Unit tests for scripts/run_html_shard.py."""

from __future__ import annotations

import pytest
from scripts.run_html_shard import select_shard_sources


def test_select_shard_sources_partitions_evenly() -> None:
    sources = [{"code": f"site_{i}", "group": "html", "enabled": True} for i in range(10)] + [
        {"code": "api_1", "group": "api", "enabled": True},
        {"code": "disabled_html", "group": "html", "enabled": False},
    ]

    shards = [select_shard_sources(sources, shard=i, total_shards=3) for i in range(3)]
    flattened = [s["code"] for shard_list in shards for s in shard_list]
    assert len(flattened) == 10
    assert set(flattened) == {f"site_{i}" for i in range(10)}


def test_select_shard_sources_only_filter() -> None:
    sources = [
        {"code": "alpha", "group": "html", "enabled": True},
        {"code": "beta", "group": "html", "enabled": True},
    ]
    selected = select_shard_sources(sources, shard=0, total_shards=1, only="beta")
    assert [s["code"] for s in selected] == ["beta"]


def test_select_shard_sources_invalid_bounds() -> None:
    with pytest.raises(ValueError):
        select_shard_sources([], shard=0, total_shards=0)
    with pytest.raises(ValueError):
        select_shard_sources([], shard=2, total_shards=2)


def test_run_selected_runs_all_sources_with_workers(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    ran: list[str] = []
    monkeypatch.setattr(mod, "_run_source", lambda source, **kw: ran.append(source["code"]) or True)

    selected = [{"code": f"s{i}", "script": "x.py", "timeout": 1} for i in range(6)]
    skipped = mod.run_selected(selected, workers=3, max_minutes=0.0)

    assert skipped == 0
    assert sorted(ran) == [f"s{i}" for i in range(6)]


def test_run_selected_time_budget_skips_unstarted_sources(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    ran: list[str] = []
    clock = iter([0.0, 0.0, 1000.0, 1000.0, 1000.0])
    monkeypatch.setattr(mod, "_run_source", lambda source, **kw: ran.append(source["code"]) or True)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock))

    selected = [{"code": f"s{i}", "script": "x.py", "timeout": 1} for i in range(4)]
    skipped = mod.run_selected(selected, workers=1, max_minutes=1.0)

    assert ran == ["s0"]
    assert skipped == 3


def test_rotate_sources_shifts_order_and_wraps() -> None:
    from scripts.run_html_shard import rotate_sources

    sources = [{"code": f"s{i}"} for i in range(5)]
    assert [s["code"] for s in rotate_sources(sources, 0)] == ["s0", "s1", "s2", "s3", "s4"]
    assert [s["code"] for s in rotate_sources(sources, 2)] == ["s2", "s3", "s4", "s0", "s1"]
    assert [s["code"] for s in rotate_sources(sources, 7)] == ["s2", "s3", "s4", "s0", "s1"]
    assert rotate_sources([], 3) == []


def test_run_selected_hard_deadline_caps_timeout_and_skips(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    ran: list[str] = []
    caps: list[float | None] = []
    clock = iter([0.0, 0.0, 1000.0, 1000.0, 1000.0])

    def fake_run(source, **kw):
        ran.append(source["code"])
        caps.append(kw.get("timeout_cap"))
        return True

    monkeypatch.setattr(mod, "_run_source", fake_run)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock))

    selected = [{"code": f"s{i}", "script": "x.py", "timeout": 1} for i in range(3)]
    skipped = mod.run_selected(selected, workers=1, max_minutes=0.0, hard_max_minutes=1.0)

    assert ran == ["s0"]
    assert caps == [60.0]
    assert skipped == 2


def test_run_source_caps_timeout_to_remaining_hard_budget(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    captured: dict = {}

    class _Proc:
        returncode = 0

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    mod._run_source({"code": "slow", "script": "scripts/x.py", "timeout": 45}, timeout_cap=12.7)

    assert captured["timeout"] == 12


def test_step_summary_reports_started_and_skipped(tmp_path, monkeypatch) -> None:
    import scripts.run_html_shard as mod

    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    mod._write_step_summary(shard=0, total_shards=20, selected=540, skipped=12)
    text = summary.read_text(encoding="utf-8")
    assert "HTML shard 1/20" in text
    assert "| 540 | 528 | 12 |" in text


def _write_site(sites_dir, code: str, *, listing_json_url: str = "", base_url: str = "") -> None:
    import json

    payload = {
        "source_code": code,
        "source_name": code,
        "base_url": base_url or listing_json_url,
        "listing_json_url": listing_json_url,
    }
    (sites_dir / f"{code}.json").write_text(json.dumps(payload), encoding="utf-8")


def _html_source(code: str) -> dict:
    return {"code": code, "group": "html", "enabled": True, "script": "x.py", "timeout": 1}


def test_select_shard_sources_is_host_affine_for_vendor_groups(tmp_path) -> None:
    from scripts.run_html_shard import select_shard_sources

    sites = tmp_path / "sites"
    sites.mkdir()
    sources = []
    for index in range(6):
        code = f"workable_test_{index}_careers"
        _write_site(
            sites,
            code,
            listing_json_url=f"https://apply.workable.com/api/v1/widget/accounts/slug{index}?details=true",
        )
        sources.append(_html_source(code))
    for index in range(3):
        code = f"greenhouse_test_{index}_careers"
        _write_site(sites, code, listing_json_url=f"https://boards-api.greenhouse.io/v1/boards/{index}/jobs")
        sources.append(_html_source(code))
    for index in range(5):
        code = f"custom_test_{index}"
        _write_site(sites, code, base_url=f"https://board{index}.example.org")
        sources.append(_html_source(code))
    # Two boards on the same custom host share an affinity and stay together.
    for index in range(2):
        code = f"sharedhost_test_{index}"
        _write_site(sites, code, base_url="https://shared.example.org")
        sources.append(_html_source(code))

    shards = [select_shard_sources(sources, shard=s, total_shards=5, sites_dir=sites) for s in range(5)]
    placement = {source["code"]: shard for shard, bucket in enumerate(shards) for source in bucket}
    assert len(placement) == len(sources)
    assert {placement[source["code"]] for source in sources} == set(range(5))
    assert len({placement[f"workable_test_{index}_careers"] for index in range(6)}) == 1
    assert len({placement[f"greenhouse_test_{index}_careers"] for index in range(3)}) == 1
    assert len({placement[f"sharedhost_test_{index}"] for index in range(2)}) == 1
    # Determinism: identical assignment on a second call.
    again = [select_shard_sources(sources, shard=s, total_shards=5, sites_dir=sites) for s in range(5)]
    assert [source["code"] for bucket in shards for source in bucket] == [
        source["code"] for bucket in again for source in bucket
    ]


def test_select_shard_sources_spreads_tenant_vendor_hosts(tmp_path) -> None:
    """Workday/Breezy/BambooHR tenants have distinct hosts; do not serialize them.

    Run 50890708004 packed all 189 Workday boards (as vendor:workday, cap 2)
    into shards 18-19 and skipped 60 sources at the 70-minute soft budget.
    """
    from scripts.run_html_shard import select_shard_sources

    sites = tmp_path / "sites"
    sites.mkdir()
    sources = []
    for index in range(8):
        code = f"workday_tenant_{index}"
        _write_site(
            sites,
            code,
            listing_json_url=f"https://tenant{index}.wd1.myworkdayjobs.com/wday/cxs/tenant{index}/jobs",
        )
        sources.append(_html_source(code))
    for index in range(2):
        code = f"workday_shared_{index}"
        _write_site(sites, code, listing_json_url="https://shared.wd1.myworkdayjobs.com/wday/cxs/shared/jobs")
        sources.append(_html_source(code))

    shards = [select_shard_sources(sources, shard=s, total_shards=4, sites_dir=sites) for s in range(4)]
    placement = {source["code"]: shard for shard, bucket in enumerate(shards) for source in bucket}
    assert len(placement) == 10
    # Distinct tenant hosts spread across shards instead of one vendor pile.
    tenant_shards = {placement[f"workday_tenant_{index}"] for index in range(8)}
    assert len(tenant_shards) == 4
    assert len({placement[f"workday_shared_{index}"] for index in range(2)}) == 1


def test_select_shard_sources_splits_oversized_vendor_group_into_chunks(tmp_path) -> None:
    from scripts.run_html_shard import select_shard_sources

    sites = tmp_path / "sites"
    sites.mkdir()
    count = 660  # 660 * 16s = 10,560s > 3,400s * 3 worker cap -> 2 balanced chunks
    sources = []
    for index in range(count):
        code = f"workable_big_{index}_careers"
        _write_site(
            sites,
            code,
            listing_json_url=f"https://apply.workable.com/api/v1/widget/accounts/big-{index}?details=true",
        )
        sources.append(_html_source(code))

    shards = [select_shard_sources(sources, shard=s, total_shards=4, sites_dir=sites) for s in range(4)]
    counts = sorted(len(bucket) for bucket in shards)
    assert counts == [0, 0, count // 2, count // 2]
    flattened = [source["code"] for bucket in shards for source in bucket]
    assert len(flattened) == count and len(set(flattened)) == count


def test_run_selected_caps_concurrency_per_host_affinity(monkeypatch) -> None:
    import threading
    import time

    import scripts.run_html_shard as mod

    lock = threading.Lock()
    active: dict[str, int] = {}
    peak: dict[str, int] = {}

    def fake_run(source, **kw):
        affinity = "vendor:workable" if source["code"].startswith("w") else "host:other.example"
        with lock:
            active[affinity] = active.get(affinity, 0) + 1
            peak[affinity] = max(peak.get(affinity, 0), active[affinity])
        time.sleep(0.03)
        with lock:
            active[affinity] -= 1
        return True

    monkeypatch.setattr(mod, "_run_source", fake_run)
    selected = [_html_source(f"w{i}") for i in range(6)] + [_html_source(f"o{i}") for i in range(3)]
    affinities = {**{f"w{i}": "vendor:workable" for i in range(6)}, **{f"o{i}": "host:other.example" for i in range(3)}}
    outcomes: list[dict] = []
    skipped = mod.run_selected(selected, workers=6, affinities=affinities, outcomes=outcomes)

    assert skipped == 0
    assert len(outcomes) == 9
    assert 0 < peak["vendor:workable"] <= 3
    assert 0 < peak["host:other.example"] <= 2


def test_rate_limit_footer_is_parsed_from_last_matching_line() -> None:
    from scripts.run_html_shard import parse_rate_limit_footer

    output = (
        'HTML_SCRAPER_RATE_LIMIT {"429_by_host": {"old.example": 1}}\n'
        "more logs\n"
        'HTML_SCRAPER_RATE_LIMIT {"429_by_host": {"apply.workable.com": 4, "z.example": 0}, '
        '"retry_after_honored": 2, "retries": 6}\n'
    )
    footer = parse_rate_limit_footer(output)
    assert footer["found"] is True
    assert footer["429_by_host"] == {"apply.workable.com": 4}
    assert footer["retry_after_honored"] == 2
    assert footer["retries"] == 6


def test_parse_run_summary_reads_runner_lines() -> None:
    from scripts.run_html_shard import parse_run_summary

    output = (
        "\x1b[32mINFO\x1b[0m noise\n"
        "================================================================\n"
        "Postings fetched:        0\n"
        "Fetch failures:          1\n"
        "Parsed:                  0\n"
        "Cleaned:                 0\n"
        "Batch validation:        FAILED\n"
        "Inserted:                0\n"
        "Updated:                 0\n"
        "Unchanged:               0\n"
        "Failed to persist:       0\n"
    )
    summary = parse_run_summary(output)
    assert summary == {
        "fetched": 0,
        "fetch_failures": 1,
        "parsed": 0,
        "cleaned": 0,
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "failed_to_persist": 0,
        "validation": "FAILED",
    }


def test_classify_zero_row_categories() -> None:
    from scripts.run_html_shard import classify_zero_row

    zero = {
        "fetched": 0,
        "fetch_failures": 0,
        "parsed": 0,
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "validation": "FAILED",
    }
    assert classify_zero_row("", zero, {"429_by_host": {"apply.workable.com": 3}}, is_feed=False) == (
        "THROTTLED",
        "3 x HTTP 429 (top apply.workable.com x3)",
    )
    assert classify_zero_row("HTTP 429 Client Error", zero, {}, is_feed=False)[0] == "THROTTLED"
    assert classify_zero_row("HTTP Error 404: Not Found", zero, {}, is_feed=False) == ("DEAD", "HTTP 404")
    assert (
        classify_zero_row(
            "requests.exceptions.ConnectionError: Failed to establish a new connection: Connection refused",
            zero,
            {},
            is_feed=False,
        )[0]
        == "DEAD"
    )
    assert classify_zero_row(
        "HtmlScraperResponseError: no postings found. The listing markup may have changed.",
        zero,
        {},
        is_feed=True,
    ) == ("DEAD", "valid-but-empty feed")
    assert (
        classify_zero_row(
            "HtmlScraperResponseError: no postings found. The listing markup may have changed.",
            zero,
            {},
            is_feed=False,
        )[0]
        == "MARKUP_CHANGED"
    )
    assert classify_zero_row("", zero, {}, is_feed=False, timed_out=True, timeout_sec=2700) == (
        "TIMEOUT",
        "killed after 2700s",
    )
    assert classify_zero_row("", zero, {}, is_feed=False)[0] == "MARKUP_CHANGED"
    non_json = (
        "Traceback (most recent call last):\n"
        "job_market_intel.scrapers.html_scraper.exceptions.HtmlScraperResponseError: "
        "listing JSON endpoint returned non-JSON for page 1: Expecting value\n"
    )
    classification, evidence = classify_zero_row(non_json, zero, {}, is_feed=True)
    assert classification == "MARKUP_CHANGED"
    assert "error=HtmlScraperResponseError: listing JSON endpoint returned non-JSON" in evidence
    persisted = dict(zero, updated=2)
    assert classify_zero_row("", persisted, {"429_by_host": {"x": 1}}, is_feed=False) is None


def test_run_source_captures_output_footer_and_classifies(monkeypatch, capsys) -> None:
    import scripts.run_html_shard as mod

    class _Proc:
        returncode = 1
        stdout = (
            "captured source log line\n"
            "Postings fetched:        0\n"
            "Fetch failures:          1\n"
            "Parsed:                  0\n"
            "Cleaned:                 0\n"
            "Batch validation:        FAILED\n"
            "Inserted:                0\n"
            "Updated:                 0\n"
            "Unchanged:               0\n"
            "Failed to persist:       0\n"
            'HTML_SCRAPER_RATE_LIMIT {"429_by_host": {"apply.workable.com": 2}, '
            '"retries": 2, "retry_after_honored": 0}\n'
        )
        stderr = ""

    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    outcome = mod._run_source(
        {"code": "some_code", "script": "scripts/x.py", "timeout": 15},
        timeout_cap=600,
        host_budget_dir="budget-dir",
    )

    assert captured["capture_output"] is True and captured["text"] is True
    assert captured["env"]["HTML_SCRAPER_HOST_BUDGET_DIR"] == "budget-dir"
    assert "captured source log line" in capsys.readouterr().out
    assert outcome.exit_code == 1
    assert outcome.zero_row is True
    assert outcome.classification == "THROTTLED"
    assert outcome.rate_limits == {"apply.workable.com": 2}
    assert outcome.retries == 2


def test_run_source_timeout_is_classified(monkeypatch) -> None:
    import scripts.run_html_shard as mod

    def fake_run(cmd, **kwargs):
        raise mod.subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1), output="partial log\n", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    outcome = mod._run_source({"code": "slow_timeout_code", "script": "x.py", "timeout": 15}, timeout_cap=12)

    assert outcome.timed_out is True
    assert outcome.zero_row is True
    assert outcome.classification == "TIMEOUT"
    assert outcome.evidence == "killed after 12s"


def test_step_summary_reports_zero_row_classification_and_429_hosts(tmp_path, monkeypatch) -> None:
    import scripts.run_html_shard as mod

    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    outcomes = [
        {"code": "ok_source", "zero_row": False},
        {"code": "wk_source", "zero_row": True, "classification": "THROTTLED", "evidence": "3 x HTTP 429"},
        {"code": "dead_source", "zero_row": True, "classification": "DEAD", "evidence": "HTTP 404"},
        {"code": "html_source", "zero_row": True, "classification": "MARKUP_CHANGED", "evidence": "fetched=0"},
    ]
    markdown = mod._write_step_summary(
        shard=0,
        total_shards=20,
        selected=4,
        skipped=0,
        outcomes=outcomes,
        rate_limits={"apply.workable.com": {"count": 3, "sources": 1}},
    )
    text = summary.read_text(encoding="utf-8")
    assert text == markdown
    assert "| 4 | 4 | 0 |" in text
    assert "THROTTLED 1, DEAD 1, MARKUP_CHANGED 1" in text
    assert "| `wk_source` | THROTTLED | 3 x HTTP 429 |" in text
    assert "| `dead_source` | DEAD | HTTP 404 |" in text
    assert "| `apply.workable.com` | 3 | 1 |" in text


def test_aggregate_rate_limits_sums_hosts_across_sources() -> None:
    from scripts.run_html_shard import aggregate_rate_limits

    outcomes = [
        {"rate_limits": {"apply.workable.com": 2, "boards-api.greenhouse.io": 1}},
        {"rate_limits": {"apply.workable.com": 3}},
        {"rate_limits": {}},
    ]
    assert aggregate_rate_limits(outcomes) == {
        "apply.workable.com": {"count": 5, "sources": 2},
        "boards-api.greenhouse.io": {"count": 1, "sources": 1},
    }
