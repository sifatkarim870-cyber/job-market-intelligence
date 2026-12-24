"""The generic HTML cleaner takes currency and pay period from the board.

Every html source shared one cleaner that stamped "USD" and "monthly" on
every record, so a New Zealand hourly board such as MSD was stored with a
US-dollar monthly salary (2026-10-28).
"""

from __future__ import annotations

from datetime import date

from job_market_intel.cleaning.html_scraper_cleaner import (
    HtmlScraperCleaner,
    map_employment_type,
)
from job_market_intel.scrapers.html_scraper.config import SiteConfig
from job_market_intel.scrapers.html_scraper.models import RawHtmlScraperJob
from job_market_intel.scrapers.html_scraper.pipeline import HtmlScraperPipeline


def _raw() -> RawHtmlScraperJob:
    return RawHtmlScraperJob(
        source_job_id="1",
        title="Cleaner/Janitor",
        company_name="Unknown employer",
        description="A food production factory is looking for a cleaner.",
        location="Marton",
        country="New Zealand",
        employment_type="Full-time",
        posted_date=date(2026, 10, 28),
        url="https://example.invalid/jobs/1",
    )


def test_cleaner_defaults_to_usd_monthly_for_direct_callers() -> None:
    job = HtmlScraperCleaner().clean_job(_raw())

    assert job.currency_iso_code == "USD"
    assert job.pay_period == "monthly"


def test_cleaner_uses_the_boards_currency_and_period() -> None:
    job = HtmlScraperCleaner(currency_iso_code="NZD", pay_period="hourly").clean_job(_raw())

    assert job.currency_iso_code == "NZD"
    assert job.pay_period == "hourly"


def _raw_with_salary(currency: str = "USD") -> RawHtmlScraperJob:
    """A raw record carrying schema.org-style salary facts (P1.7)."""
    raw = _raw()
    raw.raw = {
        "salary_min": 3_000_000,
        "salary_max": 3_000_000,
        "salary_unit_text": "MONTH",
        "salary_currency": currency,
    }
    return raw


def test_published_currency_overrides_the_config_by_default() -> None:
    job = HtmlScraperCleaner(currency_iso_code="PYG", pay_period="monthly").clean_job(_raw_with_salary(currency="USD"))

    assert job.salary_disclosed is True
    assert job.currency_iso_code == "USD"


def test_prefer_config_currency_ignores_the_published_currency() -> None:
    """P1.7: Latin-American Computrabajo payloads publish ``USD`` next to
    local-currency values; opted-in boards keep their home currency."""
    job = HtmlScraperCleaner(
        currency_iso_code="PYG",
        pay_period="monthly",
        prefer_config_currency=True,
    ).clean_job(_raw_with_salary(currency="USD"))

    assert job.currency_iso_code == "PYG"
    # The ad's own period still wins; only the currency is pinned.
    assert job.pay_period == "monthly"


def test_pipeline_passes_prefer_config_currency_through() -> None:
    config = SiteConfig(
        source_code="unit_test",
        source_name="Unit test board",
        country="Paraguay",
        base_url="https://example.invalid",
        currency_iso_code="PYG",
        pay_period="monthly",
        prefer_config_currency=True,
    )
    pipeline = HtmlScraperPipeline("unit_test", site_config=config)

    job = pipeline._cleaner.clean_job(_raw_with_salary(currency="USD"))

    assert job.currency_iso_code == "PYG"


def test_pipeline_passes_the_site_config_to_the_cleaner() -> None:
    config = SiteConfig(
        source_code="unit_test",
        source_name="Unit test board",
        country="New Zealand",
        base_url="https://example.invalid",
        currency_iso_code="NZD",
        pay_period="hourly",
    )
    pipeline = HtmlScraperPipeline("unit_test", site_config=config)

    job = pipeline._cleaner.clean_job(_raw())

    assert job.currency_iso_code == "NZD"
    assert job.pay_period == "hourly"


def test_cleaner_extracts_features_from_multilingual_and_translated_text() -> None:
    raw = RawHtmlScraperJob(
        source_job_id="test-fa-1",
        title="توسعه دهنده ارشد بک اند",
        company_name="دیجیکالا",
        description="ما به دنبال یک توسعه دهنده با حداقل ۳ سال سابقه کار هستیم. مزایا: بیمه تامین اجتماعی و ناهار.",
        location="Tehran",
        country="Iran",
        posted_date=date(2026, 11, 1),
        url="https://example.invalid/jobs/fa-1",
        raw={
            "job_title_en": "Senior Backend Developer",
            "description_en": "We are looking for a Senior Backend Developer with at least 3 years of experience in Python and PostgreSQL. Benefits include health insurance and lunch.",  # noqa: E501
        },
    )

    cleaner = HtmlScraperCleaner()
    job = cleaner.clean_job(raw)

    assert job.experience_years_min == 3
    assert job.seniority_role_type == "individual_contributor"
    assert job.is_managerial is False
    assert job.job_category_code == "swe_backend"
    assert "health_insurance" in (job.benefits_normalized or "")
    assert "python" in (job.skills_normalized or "")
    assert "postgresql" in (job.skills_normalized or "")


def test_employment_type_maps_german_full_and_part_time() -> None:
    """LLV (Liechtenstein) publishes ``Vollzeit`` / ``Teilzeit``.

    ``html_scraper_cleaner`` upper-cases and underscore-joins the value, so the
    German label must be in the map or the posting is stored with no type.
    """
    assert map_employment_type("Vollzeit") == "full_time"
    assert map_employment_type("Teilzeit") == "part_time"
    assert map_employment_type("Full-time") == "full_time"
    assert map_employment_type("Contract") == "contract"
