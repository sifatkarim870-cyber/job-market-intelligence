"""Unit tests for scripts/sync_fx_rates.py (P1.6 dated FX sync).

Covers the provider payload parsers, the USD-per-unit -> USD-per-currency
conversion (including the derived IRT = 10 / IRR rule), provider fallback
selection, quantization to the column's numeric(28,16), and the coverage-gap
check used before anything is written to ``salary.currency_exchange_rates``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import urllib.error
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "sync_fx_rates.py"


def _module():
    spec = importlib.util.spec_from_file_location("sync_fx_rates_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _module()


def _http_404(url: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, 404, "Not Found", None, None)


class TestParsers:
    def test_parse_fawaz_upper_cases_codes_and_injects_usd(self) -> None:
        payload = {"date": "2026-12-22", "usd": {"eur": 0.9358, "irr": 2032536.5, "bad": -1}}
        rates = mod.parse_fawaz(payload, date(2026, 12, 22))
        assert rates == {
            "EUR": Decimal("0.9358"),
            "IRR": Decimal("2032536.5"),
            "USD": Decimal(1),
        }

    def test_parse_fawaz_rejects_wrong_date_or_empty_payload(self) -> None:
        assert mod.parse_fawaz({"date": "2026-12-21", "usd": {"eur": 0.9}}, date(2026, 12, 22)) is None
        assert mod.parse_fawaz({"date": "2026-12-22", "usd": {}}, date(2026, 12, 22)) is None
        assert mod.parse_fawaz({"date": "2026-12-22", "usd": {"eur": 0}}, date(2026, 12, 22)) is None

    def test_parse_fxratesapi_accepts_iso_timestamp_and_injects_usd(self) -> None:
        payload = {
            "success": True,
            "date": "2026-08-19T23:59:00.000Z",
            "base": "USD",
            "rates": {"BTN": 87.1, "IRR": 1000000},
        }
        rates = mod.parse_fxratesapi(payload, date(2026, 8, 19))
        assert rates == {"USD": Decimal(1), "BTN": Decimal("87.1"), "IRR": Decimal("1000000")}

    def test_parse_fxratesapi_rejects_failure_wrong_base_or_date(self) -> None:
        payload = {"success": True, "date": "2026-08-19", "base": "USD", "rates": {"EUR": 0.9}}
        assert mod.parse_fxratesapi({**payload, "success": False}, date(2026, 8, 19)) is None
        assert mod.parse_fxratesapi({**payload, "base": "EUR"}, date(2026, 8, 19)) is None
        assert mod.parse_fxratesapi(payload, date(2026, 8, 18)) is None


class TestFetchChain:
    def test_post_2024_uses_fawaz_first(self) -> None:
        calls: list[str] = []

        def fake(url: str):
            calls.append(url)
            return {"date": "2026-12-22", "usd": {"eur": 0.9}}

        result = mod.fetch_day_rates(date(2026, 12, 22), fetch_json_fn=fake)
        assert result.source == mod.SOURCE_FAWAZ
        assert len(calls) == 1
        assert calls[0].startswith("https://cdn.jsdelivr.net/")

    def test_fawaz_404_falls_back_to_fxratesapi(self) -> None:
        calls: list[str] = []

        def fake(url: str):
            calls.append(url)
            if "jsdelivr" in url:
                raise _http_404(url)
            return {"success": True, "date": "2025-12-10T23:59:00.000Z", "base": "USD", "rates": {"EUR": 0.9}}

        result = mod.fetch_day_rates(date(2025, 12, 10), fetch_json_fn=fake)
        assert result.source == mod.SOURCE_FXRATES
        assert result.error is None
        assert len(calls) == 2

    def test_pre_2024_uses_fxratesapi_only(self) -> None:
        calls: list[str] = []

        def fake(url: str):
            calls.append(url)
            return {"success": True, "date": "2020-01-15T23:59:00.000Z", "base": "USD", "rates": {"IRR": 42105}}

        result = mod.fetch_day_rates(date(2020, 1, 15), fetch_json_fn=fake)
        assert result.source == mod.SOURCE_FXRATES
        assert result.rates_per_usd["IRR"] == Decimal("42105")
        assert len(calls) == 1
        assert "fxratesapi.com" in calls[0]

    def test_both_providers_failing_returns_source_none(self) -> None:
        def fake(url: str):
            raise _http_404(url)

        result = mod.fetch_day_rates(date(2026, 12, 22), fetch_json_fn=fake)
        assert result.source is None
        assert result.rates_per_usd == {}
        assert result.error


class TestRowBuilding:
    CURRENCIES = {"USD": 1, "EUR": 2, "IRT": 3, "VES": 4, "JPY": 5, "CHF": 6}

    def test_converts_quotes_and_derives_irt_from_irr(self) -> None:
        rates = {
            "EUR": Decimal("0.5"),
            "VES": Decimal("100"),
            "IRR": Decimal("1000000"),
            "JPY": Decimal("150"),
        }
        rows = mod.build_rate_rows(date(2026, 12, 22), "test-feed", rates, self.CURRENCIES)
        by_code = {row.iso_code: row for row in rows}

        assert by_code["USD"].rate_to_usd == Decimal("1.0000000000000000")
        assert by_code["USD"].source == mod.SOURCE_USD
        assert by_code["EUR"].rate_to_usd == Decimal("2.0000000000000000")
        assert by_code["EUR"].source == "test-feed"
        assert by_code["VES"].rate_to_usd == Decimal("0.0100000000000000")
        assert by_code["IRT"].rate_to_usd == Decimal("0.0000100000000000")
        assert by_code["IRT"].source == "derived: IRT=10*IRR (test-feed)"
        assert by_code["JPY"].rate_to_usd == Decimal("0.0066666666666667")
        # CHF has no quote in the feed -> no row for that date (carry-forward later).
        assert "CHF" not in by_code

    def test_irt_is_skipped_when_irr_is_absent(self) -> None:
        rows = mod.build_rate_rows(date(2026, 12, 22), "test-feed", {"EUR": Decimal("0.9")}, self.CURRENCIES)
        assert {row.iso_code for row in rows} == {"USD", "EUR"}

    def test_quantize_rounds_half_up_to_sixteen_places(self) -> None:
        assert mod.quantize_rate(Decimal(1) / Decimal(3)) == Decimal("0.3333333333333333")
        assert mod.quantize_rate(Decimal("1.00000000000000005")) == Decimal("1.0000000000000001")


class TestCoverageCheck:
    def test_pair_is_covered_by_any_earlier_rate(self) -> None:
        rates_by_currency = {7: [date(2026, 3, 2), date(2026, 1, 1)]}
        required = [(7, date(2026, 1, 1)), (7, date(2026, 12, 31)), (7, date(2025, 12, 31))]
        assert mod.find_uncovered_pairs(rates_by_currency, required) == [(7, date(2025, 12, 31))]

    def test_currency_with_no_rate_is_uncovered(self) -> None:
        assert mod.find_uncovered_pairs({}, [(7, date(2026, 1, 1))]) == [(7, date(2026, 1, 1))]


def test_module_parses_json_payloads_via_fetch_json(monkeypatch) -> None:
    """fetch_json decodes JSON and retries are bypassed on a normal response."""
    calls: list[str] = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"ok": True}).encode()

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        return _Response()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    assert mod.fetch_json("https://example.test/x") == {"ok": True}
    assert calls == ["https://example.test/x"]
