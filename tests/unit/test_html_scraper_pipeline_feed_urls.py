"""Pipeline wiring: structured feeds may keep postings on a branded/tenant host.

Teamtailor/Recruitee feeds return canonical posting URLs on e.g.
``careers.telenor.se`` while the site config's ``base_url`` is
``telenorsweden.teamtailor.com``. ``_uses_structured_feed`` turns on
``allow_offsite`` for ``filter_postings`` only when a structured feed drives
discovery, so plain HTML listing boards keep the offsite rejection.
"""

from __future__ import annotations

from types import SimpleNamespace

from job_market_intel.scrapers.html_scraper.config import SiteConfig
from job_market_intel.scrapers.html_scraper.pipeline import HtmlScraperPipeline

DESCRIPTION = "We are hiring a senior engineer to work on distributed systems. " * 4


class _StubClient:
    def fetch_raw_jobs(self, max_jobs: int | None = None):
        return [{"url": "https://careers.telenor.se/jobs/123-senior-engineer"}], {}


class _StubParser:
    def parse_many(self, raw_jobs):
        job = SimpleNamespace(
            url="https://careers.telenor.se/jobs/123-senior-engineer",
            title="Senior Engineer",
            description=DESCRIPTION,
        )
        return [job], []


class _StubValidator:
    def validate(self, raw_jobs, parsed):
        return SimpleNamespace(passed=True, issues=[])


class _StubCleaner:
    def clean_jobs(self, parsed):
        return list(parsed)


def _run(base_url: str, **extra) -> int:
    config = SiteConfig(
        source_code="unit_test",
        source_name="Unit test board",
        country="",
        base_url=base_url,
        **extra,
    )
    pipeline = HtmlScraperPipeline(
        source_code="unit_test",
        site_config=config,
        client=_StubClient(),  # type: ignore[arg-type]
        parser=_StubParser(),  # type: ignore[arg-type]
        validator=_StubValidator(),
        cleaner=_StubCleaner(),
    )
    result = pipeline.run(store_db=False)
    return result.parsed_count


def test_feed_source_keeps_offsite_branded_host_posting() -> None:
    assert (
        _run(
            "https://telenorsweden.teamtailor.com",
            listing_json_url="https://telenorsweden.teamtailor.com/jobs.json",
        )
        == 1
    )
    assert (
        _run(
            "https://carrier.example.com",
            listing_sitemap_url="https://carrier.example.com/jobs-sitemap.xml",
        )
        == 1
    )


def test_html_listing_source_still_rejects_offsite_posting() -> None:
    assert _run("https://telenorsweden.teamtailor.com") == 0


def test_rate_limit_summary_reads_client_counters() -> None:
    class _CounterClient:
        def rate_limit_summary(self):
            return {"429_by_host": {"apply.workable.com": 3}, "retry_after_honored": 1, "retries": 4}

    pipeline = HtmlScraperPipeline(
        source_code="unit_test",
        site_config=SiteConfig(
            source_code="unit_test",
            source_name="Unit test board",
            country="",
            base_url="https://apply.workable.com",
        ),
        client=_CounterClient(),  # type: ignore[arg-type]
    )
    assert pipeline.rate_limit_summary() == {
        "429_by_host": {"apply.workable.com": 3},
        "retry_after_honored": 1,
        "retries": 4,
    }
