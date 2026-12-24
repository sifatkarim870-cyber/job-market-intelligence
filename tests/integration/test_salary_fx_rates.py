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

from job_market_intel.db.job_repository import JobRepository
from job_market_intel.normalization.salary_standardization import resolve_rate_to_usd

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
