"""Per-host shared request budget used by a shard's parallel source processes."""

from __future__ import annotations

import pytest

from job_market_intel.scrapers.html_scraper import host_budget


def test_affinity_keys_group_shared_vendor_hosts_and_exact_hosts() -> None:
    # Shared API hosts: all tenant boards answer on one host -> vendor family.
    assert host_budget.affinity_key_for_url("https://apply.workable.com/api/v1/widget/accounts/x?details=true") == (
        "vendor:workable"
    )
    assert host_budget.affinity_key_for_url("https://boards-api.greenhouse.io/v1/boards/x/jobs") == "vendor:greenhouse"
    assert host_budget.affinity_key_for_url("https://api.ashbyhq.com/posting-api/job-board/x") == "vendor:ashby"
    assert host_budget.affinity_key_for_url("https://api.lever.co/v0/postings/x") == "vendor:lever"
    assert (
        host_budget.affinity_key_for_url("https://api.smartrecruiters.com/v1/companies/x") == "vendor:smartrecruiters"
    )
    assert host_budget.affinity_key_for_url("https://api.rippling.com/platform/api/v1/ats/jobs") == "vendor:rippling"
    assert host_budget.affinity_key_for_url("https://www.jobscore.com/api/jobs") == "vendor:jobscore"
    # Tenant-subdomain ATS: each tenant has its own host -> exact-host affinity
    # so independent tenants are not serialized behind one vendor worker cap.
    assert (
        host_budget.affinity_key_for_url("https://telenorsweden.teamtailor.com/jobs.json")
        == "host:telenorsweden.teamtailor.com"
    )
    assert host_budget.affinity_key_for_url("https://centumts.recruitee.com/api/offers/") == (
        "host:centumts.recruitee.com"
    )
    assert host_budget.affinity_key_for_url("https://acme.applytojob.com/apply") == "host:acme.applytojob.com"
    assert host_budget.affinity_key_for_url("https://acme.breezy.hr/json") == "host:acme.breezy.hr"
    assert host_budget.affinity_key_for_url("https://acme.bamboohr.com/careers/list") == "host:acme.bamboohr.com"
    assert host_budget.affinity_key_for_url("https://acme.jobs.personio.de/xml") == "host:acme.jobs.personio.de"
    assert host_budget.affinity_key_for_url("https://www.acme.myworkdayjobs.com/wday/cxs/acme") == (
        "host:acme.myworkdayjobs.com"
    )
    assert host_budget.affinity_key_for_url("https://careers.example.org/jobs") == "host:careers.example.org"
    assert host_budget.affinity_key_for_url("") == ""


def test_display_weights_and_caps_are_defined_for_known_vendors() -> None:
    assert host_budget.affinity_display("vendor:workable") == "workable.com"
    assert host_budget.affinity_display("host:careers.example.org") == "careers.example.org"
    assert host_budget.worker_cap_for_affinity("vendor:workable") == host_budget.VENDOR_WORKER_CAPS["workable"]
    assert host_budget.worker_cap_for_affinity("host:careers.example.org") == host_budget.DEFAULT_HOST_WORKER_CAP
    assert (
        host_budget.source_weight_for_affinity("vendor:greenhouse") == host_budget.VENDOR_SOURCE_WEIGHTS["greenhouse"]
    )
    # Tenant-host boards still get their vendor's measured weight.
    assert (
        host_budget.source_weight_for_affinity("host:ghr.wd1.myworkdayjobs.com")
        == host_budget.VENDOR_SOURCE_WEIGHTS["workday"]
    )
    assert (
        host_budget.source_weight_for_affinity("host:telenorsweden.teamtailor.com")
        == host_budget.VENDOR_SOURCE_WEIGHTS["teamtailor"]
    )
    assert host_budget.source_weight_for_affinity("host:careers.example.org") == host_budget.DEFAULT_SOURCE_WEIGHT
    assert host_budget.budget_key_for_url("https://apply.workable.com/api/x") == (
        "vendor:workable",
        host_budget.HOST_REQUEST_INTERVALS["workable"],
    )
    assert host_budget.budget_key_for_url("https://careers.example.org/jobs") == ("host:careers.example.org", 0.05)
    assert host_budget.budget_key_for_url("https://ghr.wd1.myworkdayjobs.com/wday/cxs/ghr/jobs") == (
        "host:ghr.wd1.myworkdayjobs.com",
        0.05,
    )


def test_reserve_slot_spaces_requests_within_a_vendor_family(tmp_path) -> None:
    workable = "https://apply.workable.com/api/v1/widget/accounts/a?details=true"
    workable_other = "https://apply.workable.com/api/v1/widget/accounts/b?details=true"
    greenhouse = "https://boards-api.greenhouse.io/v1/boards/a/jobs"

    assert host_budget.reserve_slot(None, workable, now=100.0) == 0.0
    assert host_budget.reserve_slot(tmp_path, workable, now=100.0) == pytest.approx(0.0)
    # 1.2s spacing is shared by sibling boards on the same vendor host family.
    assert host_budget.reserve_slot(tmp_path, workable_other, now=100.1) == pytest.approx(1.1)
    assert host_budget.reserve_slot(tmp_path, workable, now=101.2) == pytest.approx(1.2)
    # Another vendor host family has its own slot.
    assert host_budget.reserve_slot(tmp_path, greenhouse, now=100.0) == pytest.approx(0.0)


def test_penalize_host_pushes_shared_slot_forward(tmp_path) -> None:
    url = "https://apply.workable.com/api/v1/widget/accounts/a?details=true"
    host_budget.reserve_slot(tmp_path, url, now=100.0)  # next allowed 101.2
    host_budget.penalize_host(tmp_path, url, 30.0, now=100.2)  # next allowed 130.2
    assert host_budget.reserve_slot(tmp_path, url, now=100.2) == pytest.approx(30.0)
    # No-op cases.
    host_budget.penalize_host(None, url, 30.0)
    host_budget.penalize_host(tmp_path, url, 0.0, now=500.0)


def test_exact_host_budget_is_isolated_from_other_custom_hosts(tmp_path) -> None:
    first = "https://board-a.example.org/jobs"
    second = "https://board-b.example.org/jobs"
    assert host_budget.reserve_slot(tmp_path, first, now=10.0) == pytest.approx(0.0)
    assert host_budget.reserve_slot(tmp_path, second, now=10.0) == pytest.approx(0.0)
    assert host_budget.reserve_slot(tmp_path, first, now=10.01) == pytest.approx(0.04)
