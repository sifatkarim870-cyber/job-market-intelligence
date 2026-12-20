"""Integration test verifying JobRepository prevents cross-partition duplicates."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.cleaning.common import CleanedJob
from job_market_intel.db.job_repository import JobRepository

pytestmark = pytest.mark.requires_live_db


def test_save_cleaned_job_updates_across_posting_date_shift(db_session: Session) -> None:
    repo = JobRepository()
    job_v1 = CleanedJob(
        source_job_id="cross-part-test-1",
        job_title="Data Engineer",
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
        posting_date=datetime(2026, 9, 15, tzinfo=UTC),
        data_quality_score=0.7,
        raw_payload={"id": "cross-part-test-1"},
        currency_iso_code="USD",
        pay_period="yearly",
    )
    source_id = repo.get_source_id_by_code(db_session, "remoteok")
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
            "SELECT j.job_id, j.job_title FROM core.jobs j "
            "JOIN ref.sources s ON s.source_id = j.source_id "
            "WHERE s.source_code = 'remoteok' AND j.source_job_id = 'cross-part-test-1'"
        )
    ).all()
    assert len(rows) == 1
    assert rows[0][1] == "Senior Data Engineer"
