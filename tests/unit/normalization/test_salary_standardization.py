"""Unit tests for normalization.salary_standardization (P1.6 dated FX).

``normalize_annual_salary`` is a pure function over an already-resolved
``rate_to_usd`` -- these tests cover the annualization math, the dated-rate
arithmetic, and the honest "can't convert" exits (unrecognized pay_period,
missing/non-positive rate). ``resolve_rate_to_usd`` is tested against a mocked
Session: it must query ``salary.currency_exchange_rates`` for the newest
``rate_date <= posting_date`` and short-circuit on a missing currency/date.
The real-SQL path is covered by the live-DB integration tests.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

from job_market_intel.normalization.salary_standardization import (
    OUTLIER_REASON_ANNUALIZED_OVER_1M,
    OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL,
    OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL,
    classify_salary_outlier,
    normalize_annual_salary,
    resolve_rate_to_usd,
    salary_is_valid,
)


class TestPayPeriodAnnualization:
    def test_yearly_is_unchanged(self) -> None:
        lo, hi = normalize_annual_salary(100000, 150000, rate_to_usd=1.0, pay_period="yearly")
        assert lo == 100000.0
        assert hi == 150000.0

    def test_monthly_is_multiplied_by_twelve(self) -> None:
        lo, hi = normalize_annual_salary(5000, 7000, rate_to_usd=1.0, pay_period="monthly")
        assert lo == 60000.0
        assert hi == 84000.0

    def test_weekly_is_multiplied_by_fifty_two(self) -> None:
        lo, hi = normalize_annual_salary(1000, 1500, rate_to_usd=1.0, pay_period="weekly")
        assert lo == 52000.0
        assert hi == 78000.0

    def test_daily_is_multiplied_by_two_hundred_sixty(self) -> None:
        lo, hi = normalize_annual_salary(200, 300, rate_to_usd=1.0, pay_period="daily")
        assert lo == 52000.0
        assert hi == 78000.0

    def test_hourly_is_multiplied_by_two_thousand_eighty(self) -> None:
        lo, hi = normalize_annual_salary(50, 75, rate_to_usd=1.0, pay_period="hourly")
        assert lo == 104000.0
        assert hi == 156000.0

    def test_unrecognized_pay_period_returns_none_none(self) -> None:
        lo, hi = normalize_annual_salary(100000, 150000, rate_to_usd=1.0, pay_period="fortnightly")
        assert lo is None
        assert hi is None


class TestCurrencyConversion:
    def test_usd_rate_one_passes_through(self) -> None:
        lo, hi = normalize_annual_salary(100000, 150000, rate_to_usd=1.0, pay_period="yearly")
        assert lo == 100000.0
        assert hi == 150000.0

    def test_rate_multiplies_annualized_amount(self) -> None:
        # 450-600 GBP/day * 260 working days * dated rate 1.27 USD/GBP.
        lo, hi = normalize_annual_salary(450, 600, rate_to_usd=1.27, pay_period="daily")
        assert lo == round(450 * 260 * 1.27, 2)
        assert hi == round(600 * 260 * 1.27, 2)

    def test_decimal_rate_keeps_small_currency_precision(self) -> None:
        # IRT is derived as 10 / IRR-per-USD (~4.92e-6 USD per Toman);
        # 50,000,000 Toman/month must not collapse to zero.
        rate = Decimal("0.00000492")
        lo, hi = normalize_annual_salary(50_000_000, 70_000_000, rate_to_usd=rate, pay_period="monthly")
        assert lo == round(50_000_000 * 12 * float(rate), 2)
        assert hi == round(70_000_000 * 12 * float(rate), 2)
        assert lo is not None and lo > 0

    def test_decimal_inputs_are_rounded_to_cents(self) -> None:
        lo, hi = normalize_annual_salary(
            Decimal("123.45"), Decimal("234.56"), rate_to_usd=0.987654, pay_period="monthly"
        )
        assert lo == round(123.45 * 12 * 0.987654, 2)
        assert hi == round(234.56 * 12 * 0.987654, 2)

    def test_missing_rate_returns_none_none_not_a_guess(self) -> None:
        lo, hi = normalize_annual_salary(100000, 150000, rate_to_usd=None, pay_period="yearly")
        assert lo is None
        assert hi is None

    def test_zero_or_negative_rate_returns_none_none(self) -> None:
        assert normalize_annual_salary(100000, 150000, rate_to_usd=0, pay_period="yearly") == (None, None)
        assert normalize_annual_salary(100000, 150000, rate_to_usd=-0.5, pay_period="yearly") == (None, None)


class TestNullHandling:
    def test_both_none_stays_none(self) -> None:
        lo, hi = normalize_annual_salary(None, None, rate_to_usd=1.0, pay_period="yearly")
        assert lo is None
        assert hi is None

    def test_both_none_without_rate_stays_none(self) -> None:
        lo, hi = normalize_annual_salary(None, None, rate_to_usd=None, pay_period="yearly")
        assert lo is None
        assert hi is None

    def test_only_min_disclosed(self) -> None:
        lo, hi = normalize_annual_salary(100000, None, rate_to_usd=1.0, pay_period="yearly")
        assert lo == 100000.0
        assert hi is None

    def test_only_max_disclosed(self) -> None:
        lo, hi = normalize_annual_salary(None, 150000, rate_to_usd=1.0, pay_period="yearly")
        assert lo is None
        assert hi == 150000.0


class TestResolveRateToUsd:
    def test_queries_newest_rate_on_or_before_posting_date(self) -> None:
        session = MagicMock()
        session.execute.return_value.scalar.return_value = Decimal("0.00000492")

        rate = resolve_rate_to_usd(session, 99, date(2026, 12, 22))

        assert rate == 0.00000492
        assert isinstance(rate, float)
        statement, params = session.execute.call_args.args
        sql = " ".join(str(statement).split())
        assert "SELECT rate_to_usd FROM salary.currency_exchange_rates" in sql
        assert "WHERE currency_id = :currency_id AND rate_date <= :posting_date" in sql
        assert "ORDER BY rate_date DESC LIMIT 1" in sql
        assert params == {"currency_id": 99, "posting_date": date(2026, 12, 22)}

    def test_no_stored_rate_returns_none(self) -> None:
        session = MagicMock()
        session.execute.return_value.scalar.return_value = None

        assert resolve_rate_to_usd(session, 99, date(2010, 1, 1)) is None

    def test_missing_currency_or_date_skips_query(self) -> None:
        session = MagicMock()
        assert resolve_rate_to_usd(session, None, date(2026, 12, 22)) is None
        assert resolve_rate_to_usd(session, 99, None) is None
        session.execute.assert_not_called()


class TestOutlierClassification:
    """P1.7: every normalized bound > $1M is flagged with a documented reason."""

    def test_under_threshold_is_not_an_outlier(self) -> None:
        flag, reason = classify_salary_outlier(90_000, 120_000)
        assert flag is False
        assert reason is None

    def test_exactly_one_million_is_not_an_outlier(self) -> None:
        flag, reason = classify_salary_outlier(999_999.99, 1_000_000)
        assert flag is False
        assert reason is None

    def test_over_threshold_default_reason(self) -> None:
        flag, reason = classify_salary_outlier(800_000, 1_200_000)
        assert flag is True
        assert reason == OUTLIER_REASON_ANNUALIZED_OVER_1M

    def test_min_above_threshold_also_flags(self) -> None:
        flag, reason = classify_salary_outlier(2_500_000, None)
        assert flag is True
        assert reason == OUTLIER_REASON_ANNUALIZED_OVER_1M

    def test_max_above_threshold_single_bound(self) -> None:
        flag, _reason = classify_salary_outlier(None, 30_000_000)
        assert flag is True

    def test_no_normalized_bounds_is_never_an_outlier(self) -> None:
        flag, reason = classify_salary_outlier(None, None)
        assert flag is False
        assert reason is None

    def test_reason_hint_is_preserved_when_known(self) -> None:
        flag, reason = classify_salary_outlier(
            1,
            2_000_000,
            reason_hint=OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL,
        )
        assert flag is True
        assert reason == OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL

    def test_period_mislabel_hint(self) -> None:
        _flag, reason = classify_salary_outlier(
            1,
            2_000_000,
            reason_hint=OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL,
        )
        assert reason == OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL

    def test_unknown_hint_falls_back_to_default(self) -> None:
        flag, reason = classify_salary_outlier(1, 2_000_000, reason_hint="not-a-documented-reason")
        assert flag is True
        assert reason == OUTLIER_REASON_ANNUALIZED_OVER_1M

    def test_hint_does_not_apply_below_threshold(self) -> None:
        flag, reason = classify_salary_outlier(1, 10_000, reason_hint=OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL)
        assert flag is False
        assert reason is None

    def test_decimal_bounds_are_accepted(self) -> None:
        flag, _reason = classify_salary_outlier(Decimal("500000"), Decimal("2000000.50"))
        assert flag is True
        flag2, _r2 = classify_salary_outlier(Decimal("500000"), Decimal("900000.50"))
        assert flag2 is False


class TestSalaryIsValid:
    """P1.1 quarantine flag: mirrors migrations/add_salary_validity_flag.sql."""

    def test_valid_kernel_requires_disclosed_positive_bounds(self) -> None:
        assert salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=50_000.0,
            normalized_max_usd=80_000.0,
            is_salary_outlier=False,
        )

    def test_undisclosed_is_never_valid(self) -> None:
        assert not salary_is_valid(
            salary_disclosed=False,
            normalized_min_usd=50_000.0,
            normalized_max_usd=80_000.0,
            is_salary_outlier=False,
        )

    def test_null_bound_is_never_valid(self) -> None:
        assert not salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=None,
            normalized_max_usd=80_000.0,
            is_salary_outlier=False,
        )
        assert not salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=50_000.0,
            normalized_max_usd=None,
            is_salary_outlier=False,
        )

    def test_nonpositive_bound_is_never_valid(self) -> None:
        assert not salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=0.0,
            normalized_max_usd=80_000.0,
            is_salary_outlier=False,
        )
        assert not salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=50_000.0,
            normalized_max_usd=0.0,
            is_salary_outlier=False,
        )

    def test_outlier_flagged_is_never_valid(self) -> None:
        assert not salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=500_000.0,
            normalized_max_usd=1_200_000.0,
            is_salary_outlier=True,
        )

    def test_edge_positive_pennies(self) -> None:
        assert salary_is_valid(
            salary_disclosed=True,
            normalized_min_usd=0.01,
            normalized_max_usd=0.01,
            is_salary_outlier=False,
        )
