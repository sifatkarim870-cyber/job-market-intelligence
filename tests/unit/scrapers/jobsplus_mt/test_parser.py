"""Unit tests for Jobsplus (Malta) vacancy parser."""

from __future__ import annotations

from job_market_intel.scrapers.jobsplus_mt.models import RawJobsplusMtJob
from job_market_intel.scrapers.jobsplus_mt.parser import JobsplusMtParser

SAMPLE_JOBSPLUS_HTML = """
<div class="job-list-content-area__wrapper__detail__title">
    <img alt="" />
    <div>
        <h2>SUPERVISOR</h2>
        <h3>€7.00 - €10.00 hour</h3>
    </div>
</div>
<ul class="tag-list-b">
    <li><span><i class="fad fa-clock"></i> FULL TIME</span></li>
    <li><span><i class="fad fa-map-pin"></i> IN-NAXXAR, MALTA</span></li>
    <li><span><i class="fad fa-briefcase"></i> SHIFT</span></li>
    <li><span><i class="fad fa-calendar-alt"></i> 25 December 2026</span></li>
    <li><span><i class="fas fa-sticky-note"></i> Ref: 461174</span></li>
</ul>
<p>We are seeking a Supervisor to oversee daily restaurant operations.</p>
<p>Key Responsibilities: Supervise daily restaurant operations and staff activities.</p>
"""


def test_parse_jobsplus_vacancy() -> None:
    """Verify extraction of title, hourly salary, location, closing date, and description."""
    parser = JobsplusMtParser()
    raw = RawJobsplusMtJob(
        url="https://jobsplus.gov.mt/vacancy/vacancy-details?id=461174",
        job_id="461174",
        html_content=SAMPLE_JOBSPLUS_HTML,
        company_hint=None,
    )
    cleaned = parser.parse_job(raw)

    assert cleaned.source_job_id == "461174"
    assert cleaned.job_title == "SUPERVISOR"
    assert cleaned.company_name == "Confidential Employer"
    assert cleaned.location_cleaned == "IN-NAXXAR, MALTA"
    assert cleaned.salary_disclosed is True
    assert cleaned.salary_min == 7.0
    assert cleaned.salary_max == 10.0
    assert cleaned.pay_period == "hourly"
    assert cleaned.currency_iso_code == "EUR"
    assert cleaned.employment_type_code == "full_time"
    assert str(cleaned.closing_date).startswith("2026-12-25")
    assert "oversee daily restaurant operations" in cleaned.description_clean
