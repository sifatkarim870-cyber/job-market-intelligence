"""Per-host shared request budget used by a shard's parallel source processes."""

from __future__ import annotations

import pytest

from job_market_intel.scrapers.html_scraper import host_budget


def test_affinity_keys_group_vendor_hosts_and_exact_custom_hosts() -> None:
    assert host_budget.affinity_key_for_url("https://apply.workable.com/api/v1/widget/accounts/x?details=true") == (
        "vendor:workable"
    )
    assert host_budget.affinity_key_for_url("https://boards-api.greenhouse.io/v1/boards/x/jobs") == "vendor:greenhouse"
    assert host_budget.affinity_key_for_url("https://telenorsweden.teamtailor.com/jobs.json") == "vendor:teamtailor"
    assert host_budget.affinity_key_for_url("https://centumts.recruitee.com/api/offers/") == "vendor:recruitee"
    assert host_budget.affinity_key_for_url("https://acme.applytojob.com/apply") == "vendor:jazzhr"
    assert host_budget.affinity_key_for_url("https://www.acme.myworkdayjobs.com/wday/cxs/acme") == "vendor:workday"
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
    assert host_budget.source_weight_for_affinity("host:careers.example.org") == host_budget.DEFAULT_SOURCE_WEIGHT
    assert host_budget.budget_key_for_url("https://apply.workable.com/api/x") == ("vendor:workable", 0.5)
    assert host_budget.budget_key_for_url("https://careers.example.org/jobs") == ("host:careers.example.org", 0.05)


def test_reserve_slot_spaces_requests_within_a_vendor_family(tmp_path) -> None:
    workable = "https://apply.workable.com/api/v1/widget/accounts/a?details=true"
    workable_other = "https://apply.workable.com/api/v1/widget/accounts/b?details=true"
    greenhouse = "https://boards-api.greenhouse.io/v1/boards/a/jobs"

    assert host_budget.reserve_slot(None, workable, now=100.0) == 0.0
    assert host_budget.reserve_slot(tmp_path, workable, now=100.0) == pytest.approx(0.0)
    # 0.5s spacing is shared by sibling boards on the same vendor host family.
    assert host_budget.reserve_slot(tmp_path, workable_other, now=100.1) == pytest.approx(0.4)
    assert host_budget.reserve_slot(tmp_path, workable, now=100.6) == pytest.approx(0.4)
    # Another vendor host family has its own slot.
    assert host_budget.reserve_slot(tmp_path, greenhouse, now=100.0) == pytest.approx(0.0)


def test_penalize_host_pushes_shared_slot_forward(tmp_path) -> None:
    url = "https://apply.workable.com/api/v1/widget/accounts/a?details=true"
    host_budget.reserve_slot(tmp_path, url, now=100.0)  # next allowed 100.5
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
