"""Integration tests for P1.2 canonical identity: (source_id, source_job_id).

A re-scrape with a shifted posting_date must update the existing row instead of
inserting a second row, even when the shift crosses a monthly partition. Uses a
synthetic fake source so it does not depend on any real board's data.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.cleaning.common import CleanedJob
from job_market_intel.db.job_repository import JobRepository

pytestmark = pytest.mark.requires_live_db


def _fake_source(session: Session, code: str) -> int:
    # Explicit low id: location_aliases.source_id is SMALLINT (max 32767) and
    # the identity sequence on ref.sources has advanced past it in test DBs.
    return int(
        session.execute(
            text(
                "INSERT INTO ref.sources (source_id, source_code, source_name, source_type) "
                "OVERRIDING SYSTEM VALUE VALUES (32000, :code, 'P1.2 Fake Source', 'job_board') "
                "RETURNING source_id"
            ),
            {"code": code},
        ).scalar_one()
    )


def _job(source_job_id: str, posting_date: datetime, title: str) -> CleanedJob:
    return CleanedJob(
        source_job_id=source_job_id,
        job_title=title,
        company_name="Acme Corp",
        company_logo_url=None,
        location_cleaned="Remote",
        skills=["python"],
        salary_min=None,
        salary_max=None,
        salary_disclosed=False,
        description_clean="Build data pipelines.",
        word_count=3,
        apply_url="https://example.com/1",
        original_url="https://example.com/1",
        posting_date=posting_date,
        data_quality_score=0.7,
        raw_payload={"id": source_job_id},
        currency_iso_code="USD",
        pay_period="yearly",
    )


def test_save_cleaned_job_updates_across_posting_date_shift(db_session: Session) -> None:
    repo = JobRepository()
    source_id = _fake_source(db_session, "p12_fake_source")
    job_v1 = _job("cross-part-test-1", datetime(2026, 9, 15, tzinfo=UTC), "Data Engineer")
    assert repo.save_cleaned_job(db_session, job_v1, source_id=source_id) == "inserted"

    # Re-scrape with a shifted posting_date (different monthly partition) and updated title.
    job_v2 = job_v1.model_copy(
        update={
            "posting_date": datetime(2026, 11, 20, tzinfo=UTC),
            "job_title": "Senior Data Engineer",
        }
    )
    assert repo.save_cleaned_job(db_session, job_v2, source_id=source_id) == "updated"

    rows = db_session.execute(
        text(
            "SELECT j.job_id, j.job_title, j.posting_date FROM core.jobs j "
            "WHERE j.source_id = :source_id AND j.source_job_id = 'cross-part-test-1'"
        ),
        {"source_id": source_id},
    ).all()
    assert len(rows) == 1
    assert rows[0].job_title == "Senior Data Engineer"
    assert rows[0].posting_date == date(2026, 9, 15), "existing row keeps its original posting_date"

    dup_groups = db_session.execute(
        text(
            "SELECT count(*) FROM ("
            " SELECT 1 FROM core.jobs WHERE source_id = :source_id AND source_job_id = 'cross-part-test-1'"
            " GROUP BY source_id, source_job_id HAVING count(*) > 1) t"
        ),
        {"source_id": source_id},
    ).scalar_one()
    assert dup_groups == 0

    # A genuinely different source_job_id is still a new row.
    job_v3 = _job("cross-part-test-2", datetime(2026, 11, 20, tzinfo=UTC), "Data Engineer")
    assert repo.save_cleaned_job(db_session, job_v3, source_id=source_id) == "inserted"
    assert (
        db_session.execute(
            text("SELECT count(*) FROM core.jobs WHERE source_id = :source_id"),
            {"source_id": source_id},
        ).scalar_one()
        == 2
    )
