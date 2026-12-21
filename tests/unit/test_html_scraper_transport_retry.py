"""A dropped connection or a transient 5xx is retried; a 4xx is not.

minajobs.net intermittently closes the TLS connection (``Connection closed
abruptly``) or times out while answering the same URL with 200 on the next
attempt. The listing page does not get a second chance elsewhere in the
pipeline, so one dropped request used to turn into a whole empty run (CI
run 40867693287, 2026-10-29). ``_get`` now retries transport failures a
bounded number of times.

educarriere.ci does the same thing with a *status*: it intermittently answers
the listing with 500 from a runner IP while serving 200 from a residential IP
and passing whole scheduled runs (CI run 41112360639, 2026-10-30). RFC 9110
names 500/502/503/504 retryable, so the same bounded retry also covers the
transient statuses (429 and 5xx) -- a definitive 4xx is still returned
unchanged, because repeating it only triples the load.

These tests pin both halves of that rule.
"""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import format_datetime

import pytest
import requests

from job_market_intel.scrapers.html_scraper import client as client_module
from job_market_intel.scrapers.html_scraper.client import HtmlScraperClient
from job_market_intel.scrapers.html_scraper.config import SiteConfig
from job_market_intel.scrapers.html_scraper.exceptions import HtmlScraperFetchError


def _client() -> HtmlScraperClient:
    return HtmlScraperClient(
        source_code="unit_test",
        site_config=SiteConfig(
            source_code="unit_test",
            source_name="Unit test board",
            country="Nowhere",
            base_url="https://example.invalid",
        ),
    )


def _response(body: bytes = b"ok", status: int = 200) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = body
    resp.headers["content-type"] = "text/html; charset=utf-8"
    resp.encoding = "utf-8"
    resp.url = "https://example.invalid/jobs"
    return resp


def test_get_retries_a_dropped_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def flaky(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.ConnectionError("Connection closed abruptly")
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", flaky)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert calls["n"] == 3


def test_get_gives_up_after_the_attempt_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def always_times_out(method, url, headers=None, data=None):
        calls["n"] += 1
        raise requests.Timeout("timed out")

    monkeypatch.setattr(client, "_transport", always_times_out)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(HtmlScraperFetchError):
        client._get("https://example.invalid/jobs")

    assert calls["n"] == client_module._TRANSPORT_ATTEMPTS


def test_http_4xx_status_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def not_found(method, url, headers=None, data=None):
        calls["n"] += 1
        return _response(b"nope", status=404)

    monkeypatch.setattr(client, "_transport", not_found)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(HtmlScraperFetchError):
        client._get("https://example.invalid/jobs")

    assert calls["n"] == 1


def test_get_retries_a_transient_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def flaky(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return _response(b"boom", status=500)
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", flaky)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert calls["n"] == 3


def test_get_retries_a_429(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 2:
            return _response(b"slow down", status=429)
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert calls["n"] == 2


def test_get_gives_up_after_the_5xx_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def always_500(method, url, headers=None, data=None):
        calls["n"] += 1
        return _response(b"boom", status=500)

    monkeypatch.setattr(client, "_transport", always_500)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(HtmlScraperFetchError):
        client._get("https://example.invalid/jobs")

    assert calls["n"] == client_module._TRANSPORT_ATTEMPTS


def test_parse_retry_after_seconds_http_date_and_cap() -> None:
    parse = client_module._parse_retry_after
    assert parse("") is None
    assert parse(None) is None
    assert parse("garbage") is None
    assert parse("nan") is None
    assert parse("7") == 7.0
    assert parse("1.5") == 1.5
    assert parse("-3") == 0.0
    assert parse("9999") == client_module._RETRY_AFTER_MAX_SECONDS
    fixed = 1_800_000_000.0
    future = format_datetime(datetime.fromtimestamp(fixed + 45, tz=UTC), usegmt=True)
    past = format_datetime(datetime.fromtimestamp(fixed - 45, tz=UTC), usegmt=True)
    assert parse(future, now=fixed) == 45.0
    assert parse(past, now=fixed) == 0.0


def test_get_honors_retry_after_seconds_and_counts_429s_per_host(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}
    sleeps: list[float] = []

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 3:
            resp = _response(b"slow down", status=429)
            resp.headers["Retry-After"] = "7"
            return resp
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert calls["n"] == 3
    assert sleeps == [pytest.approx(7.0), pytest.approx(7.0)]
    assert client.rate_limit_summary() == {
        "429_by_host": {"example.invalid": 2},
        "retry_after_honored": 2,
        "retries": 2,
    }


def test_get_honors_retry_after_http_date(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}
    sleeps: list[float] = []
    fixed = 1_800_000_000.0
    retry_at = format_datetime(datetime.fromtimestamp(fixed + 45, tz=UTC), usegmt=True)

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 2:
            resp = _response(b"slow down", status=429)
            resp.headers["Retry-After"] = retry_at
            return resp
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.time, "time", lambda: fixed)
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert sleeps == [pytest.approx(45.0)]
    assert client.rate_limit_summary()["retry_after_honored"] == 1


def test_retry_after_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}
    sleeps: list[float] = []

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 2:
            resp = _response(b"slow down", status=429)
            resp.headers["Retry-After"] = "9999"
            return resp
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert sleeps == [pytest.approx(client_module._RETRY_AFTER_MAX_SECONDS)]


def test_retryable_5xx_backoff_is_exponential_with_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}
    sleeps: list[float] = []

    def always_500(method, url, headers=None, data=None):
        calls["n"] += 1
        return _response(b"boom", status=500)

    monkeypatch.setattr(client, "_transport", always_500)
    monkeypatch.setattr(client_module.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    with pytest.raises(HtmlScraperFetchError):
        client._get("https://example.invalid/jobs")

    assert calls["n"] == client_module._TRANSPORT_ATTEMPTS == 6
    assert sleeps == [2.0, 4.0, 8.0, 16.0, 30.0]

    client = _client()
    calls["n"] = 0
    sleeps.clear()
    monkeypatch.setattr(client, "_transport", always_500)
    monkeypatch.setattr(client_module.random, "uniform", lambda low, high: high)
    with pytest.raises(HtmlScraperFetchError):
        client._get("https://example.invalid/jobs")
    assert sleeps == [2.5, 5.0, 10.0, 20.0, 37.5]


def test_429_with_zero_retry_after_falls_back_to_cooldown_and_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Workable sends ``Retry-After: 0``; retrying instantly burned all attempts.

    Run 50890708004 lost 326 Workable boards because the client honored 0s
    literally and retried every 0.5s host slot until attempts ran out.
    """
    client = _client()
    calls = {"n": 0}
    sleeps: list[float] = []

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 2:
            resp = _response(b"slow down", status=429)
            resp.headers["Retry-After"] = "0"
            return resp
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert sleeps == [pytest.approx(client_module._RATE_LIMIT_COOLDOWN_SECONDS)]
    assert client.rate_limit_summary() == {
        "429_by_host": {"example.invalid": 1},
        "retry_after_honored": 0,
        "retries": 1,
    }


def test_persistent_429_without_positive_retry_after_uses_cooldown_then_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls = {"n": 0}
    sleeps: list[float] = []

    def always_429(method, url, headers=None, data=None):
        calls["n"] += 1
        return _response(b"slow down", status=429)

    monkeypatch.setattr(client, "_transport", always_429)
    monkeypatch.setattr(client_module.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    with pytest.raises(HtmlScraperFetchError):
        client._get("https://example.invalid/jobs")

    assert calls["n"] == client_module._TRANSPORT_ATTEMPTS == 6
    assert sleeps == [15.0, 15.0, 15.0, 16.0, 30.0]
    assert client.rate_limit_summary()["retry_after_honored"] == 0
    assert client.rate_limit_summary()["429_by_host"] == {"example.invalid": 6}


def test_429_retry_after_zero_penalizes_shared_host_budget_with_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls = {"n": 0}
    penalized: list[float] = []

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 2:
            resp = _response(b"slow down", status=429)
            resp.headers["Retry-After"] = "0"
            return resp
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.random, "uniform", lambda low, high: low)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(client_module.host_budget, "reserve_slot", lambda *_args, **_kwargs: 0.0)
    monkeypatch.setattr(
        client_module.host_budget,
        "penalize_host",
        lambda _dir, _url, seconds, **kwargs: penalized.append(float(seconds)),
    )
    client._host_budget_dir = "budget-dir"

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert penalized == [15.0]


def test_transport_reserves_host_budget_and_penalizes_after_429(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}
    reserved: list[tuple[str, str]] = []
    penalized: list[tuple[str, str, float]] = []

    def fake_reserve(budget_dir, url, **kwargs):
        reserved.append((str(budget_dir), url))
        return 0.0

    def fake_penalize(budget_dir, url, seconds, **kwargs):
        penalized.append((str(budget_dir), url, float(seconds)))

    def throttled(method, url, headers=None, data=None):
        calls["n"] += 1
        if calls["n"] < 2:
            resp = _response(b"slow down", status=429)
            resp.headers["Retry-After"] = "3"
            return resp
        return _response(b"<html>ok</html>")

    monkeypatch.setattr(client, "_transport", throttled)
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(client_module.host_budget, "reserve_slot", fake_reserve)
    monkeypatch.setattr(client_module.host_budget, "penalize_host", fake_penalize)
    client._host_budget_dir = "budget-dir"

    assert client._get("https://example.invalid/jobs") == "<html>ok</html>"
    assert reserved == [("budget-dir", "https://example.invalid/jobs")] * 2
    assert penalized == [("budget-dir", "https://example.invalid/jobs", 3.0)]
