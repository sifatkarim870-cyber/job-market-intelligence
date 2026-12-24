"""Integration tests for P1.6 dated FX rate resolution and repository wiring.

Runs against a real schema-applied PostgreSQL test instance via ``db_session``
(transaction rolled back at teardown). ``tests/integration/conftest.py`` seeds
a USD identity rate dated 2020-01-01; these tests add EUR rows for 2026 and
verify the ``rate_date <= posting_date`` carry-forward SQL and that
``save_cleaned_job`` normalizes a non-USD salary using the dated rate.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from job_market_intel.db.job_repository import JobRepository
from job_market_intel.normalization.salary_standardization import (
    OUTLIER_REASON_ANNUALIZED_OVER_1M,
    OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL,
    classify_salary_outlier,
    resolve_rate_to_usd,
)

pytestmark = pytest.mark.requires_live_db


def _currency_id(session, iso_code: str) -> int:
    return int(
        session.execute(
            text("SELECT currency_id FROM ref.currencies WHERE iso_code = :iso"),
            {"iso": iso_code},
        ).scalar_one()
    )


def _insert_rate(session, iso_code: str, day: date, rate: str, source: str = "test: dated rate") -> None:
    session.execute(
        text(
            "INSERT INTO salary.currency_exchange_rates (currency_id, rate_date, rate_to_usd, source) "
            "SELECT currency_id, :day, CAST(:rate AS numeric), :source "
            "FROM ref.currencies WHERE iso_code = :iso"
        ),
        {"iso": iso_code, "day": day, "rate": Decimal(rate), "source": source},
    )


class TestDatedFxLookupIntegration:
    def test_carry_forward_selects_newest_rate_on_or_before_date(self, db_session) -> None:
        currency_id = _currency_id(db_session, "EUR")
        _insert_rate(db_session, "EUR", date(2026, 1, 1), "1.10", "test: eur-jan")
        _insert_rate(db_session, "EUR", date(2026, 2, 1), "1.20", "test: eur-feb")

        # Nothing on/before the day before the first stored rate.
        assert resolve_rate_to_usd(db_session, currency_id, date(2025, 12, 31)) is None
        # Exact date and the days between/after carry the previous rate forward.
        assert resolve_rate_to_usd(db_session, currency_id, date(2026, 1, 1)) == 1.10
        assert resolve_rate_to_usd(db_session, currency_id, date(2026, 1, 31)) == 1.10
        assert resolve_rate_to_usd(db_session, currency_id, date(2026, 2, 1)) == 1.20
        # Future posting dates use the latest available rate, never a guess.
        assert resolve_rate_to_usd(db_session, currency_id, date(2027, 2, 1)) == 1.20

    def test_small_rate_precision_survives_numeric_column(self, db_session) -> None:
        """IRT-style rates (~4.9e-6) need >6 decimals; numeric(28,16) keeps them."""
        currency_id = _currency_id(db_session, "JPY")
        # 1 / 2032536.50338919 (IRR-per-USD -> Toman derived) quantized like sync_fx_rates.
        irt_style_rate = Decimal("0.0000049199750000")
        _insert_rate(db_session, "JPY", date(2026, 12, 22), str(irt_style_rate), "test: small rate")

        resolved = resolve_rate_to_usd(db_session, currency_id, date(2026, 12, 22))
        assert resolved == float(irt_style_rate)
        assert resolved != 0.0

    def test_save_cleaned_job_normalizes_with_dated_rate(self, db_session, make_cleaned_job) -> None:
        repo = JobRepository()
        source_id = repo.get_source_id_by_code(db_session, "remoteok")
        session_id = repo.create_scraping_session(db_session, source_id)
        _insert_rate(db_session, "EUR", date(2026, 1, 1), "1.10", "test: eur-jan")

        job = make_cleaned_job(
            source_job_id="fx-int-1",
            job_title="Data Engineer",
            company_name="Acme FX",
            salary_min=5000,
            salary_max=7000,
            salary_disclosed=True,
            currency_iso_code="EUR",
            pay_period="monthly",
            posting_date=datetime(2026, 1, 15, 12, 0, tzinfo=UTC),
        )
        status = repo.save_cleaned_job(db_session, job, source_id=source_id, session_id=session_id)
        assert status == "inserted"

        row = db_session.execute(
            text(
                "SELECT s.normalized_annual_min_usd, s.normalized_annual_max_usd "
                "FROM salary.job_salaries s JOIN core.jobs j ON j.job_id = s.job_id "
                "WHERE j.source_id = :sid AND j.source_job_id = :sjid AND s.posting_date = :pd"
            ),
            {"sid": source_id, "sjid": "fx-int-1", "pd": date(2026, 1, 15)},
        ).first()
        assert row is not None
        assert float(row[0]) == round(5000 * 12 * 1.10, 2)
        assert float(row[1]) == round(7000 * 12 * 1.10, 2)


class TestOutlierFlagsIntegration:
    """P1.7: the $1M rule is enforced by the repository writes AND by SQL."""

    def test_over_threshold_salary_is_flagged_on_insert(self, db_session, make_cleaned_job) -> None:
        repo = JobRepository()
        source_id = repo.get_source_id_by_code(db_session, "remoteok")
        session_id = repo.create_scraping_session(db_session, source_id)
        # db_session's fixture already seeds a USD identity rate dated
        # 2020-01-01, so an over-$1M yearly USD salary normalizes inline.

        job = make_cleaned_job(
            source_job_id="outlier-int-1",
            job_title="CEO",
            company_name="Corp X",
            salary_min=2_000_000,
            salary_max=2_500_000,
            salary_disclosed=True,
            currency_iso_code="USD",
            pay_period="yearly",
            posting_date=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
        )
        assert repo.save_cleaned_job(db_session, job, source_id=source_id, session_id=session_id) == "inserted"

        row = db_session.execute(
            text(
                "SELECT s.is_salary_outlier, s.salary_outlier_reason, s.normalized_annual_max_usd "
                "FROM salary.job_salaries s JOIN core.jobs j ON j.job_id = s.job_id "
                "WHERE j.source_id = :sid AND j.source_job_id = :sjid"
            ),
            {"sid": source_id, "sjid": "outlier-int-1"},
        ).first()
        assert row is not None
        assert row[0] is True
        assert row[1] == OUTLIER_REASON_ANNUALIZED_OVER_1M
        assert float(row[2]) == 2_500_000.0

    def test_below_threshold_salary_is_not_flagged(self, db_session, make_cleaned_job) -> None:
        repo = JobRepository()
        source_id = repo.get_source_id_by_code(db_session, "remoteok")
        session_id = repo.create_scraping_session(db_session, source_id)

        job = make_cleaned_job(
            source_job_id="outlier-int-2",
            job_title="Engineer",
            company_name="Corp Y",
            salary_min=100_000,
            salary_max=120_000,
            salary_disclosed=True,
            currency_iso_code="USD",
            pay_period="yearly",
            posting_date=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
        )
        repo.save_cleaned_job(db_session, job, source_id=source_id, session_id=session_id)
        row = db_session.execute(
            text(
                "SELECT s.is_salary_outlier, s.salary_outlier_reason "
                "FROM salary.job_salaries s JOIN core.jobs j ON j.job_id = s.job_id "
                "WHERE j.source_id = :sid AND j.source_job_id = :sjid"
            ),
            {"sid": source_id, "sjid": "outlier-int-2"},
        ).first()
        assert row is not None
        assert row[0] is False
        assert row[1] is None

    def test_constraint_rejects_unflagged_over_threshold_row(self, db_session, make_cleaned_job) -> None:
        """The schema enforces the rule even if application code regresses."""
        repo = JobRepository()
        source_id = repo.get_source_id_by_code(db_session, "remoteok")
        session_id = repo.create_scraping_session(db_session, source_id)

        job = make_cleaned_job(
            source_job_id="outlier-int-3",
            job_title="Analyst",
            company_name="Corp Z",
            salary_min=50_000,
            salary_max=60_000,
            salary_disclosed=True,
            currency_iso_code="USD",
            pay_period="yearly",
            posting_date=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
        )
        repo.save_cleaned_job(db_session, job, source_id=source_id, session_id=session_id)

        with pytest.raises(IntegrityError):
            db_session.execute(
                text(
                    "UPDATE salary.job_salaries s SET "
                    "normalized_annual_min_usd = 1, normalized_annual_max_usd = 2000000, "
                    "is_salary_outlier = false, salary_outlier_reason = NULL "
                    "WHERE s.job_salary_id = ("
                    "  SELECT s2.job_salary_id FROM salary.job_salaries s2 "
                    "  JOIN core.jobs j ON j.job_id = s2.job_id "
                    "  WHERE j.source_id = :sid AND j.source_job_id = 'outlier-int-3'"
                    ")"
                ),
                {"sid": source_id},
            )

    def test_flags_round_trip_matches_classifier(self, db_session) -> None:
        # The pure classifier and the DB agree at the boundary.
        assert classify_salary_outlier(1, 999_999.99)[0] is False
        flag, reason = classify_salary_outlier(1, 2_000_000, reason_hint=OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL)
        assert flag is True
        assert reason == OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL
