"""P1.9: parser helpers for the placeholder-employer backfill.

Pure functions from ``scripts/backfill_placeholder_careers_companies.py``: the
employer token embedded in a ``*_careers`` board's registered name, and the
website/domain pair claimed only for employer-specific ATS hosts.
"""

from __future__ import annotations

from scripts.backfill_placeholder_careers_companies import (
    employer_token_from_source_name,
    employer_website_domain,
)


class TestEmployerToken:
    def test_workday_style_name(self) -> None:
        assert employer_token_from_source_name("Cvshealth Careers (Workday)") == "Cvshealth"

    def test_greenhouse_style_name(self) -> None:
        assert employer_token_from_source_name("Hitachi Careers (Greenhouse)") == "Hitachi"

    def test_applytojob_style_name(self) -> None:
        assert employer_token_from_source_name("Acme Careers (applytojob)") == "Acme"

    def test_no_at_suffix(self) -> None:
        assert employer_token_from_source_name("Calibercollision Careers") == "Calibercollision"

    def test_extra_words_after_careers_are_stripped(self) -> None:
        assert employer_token_from_source_name("Acme - Careers at Acme") == "Acme"

    def test_generic_residual_returns_none(self) -> None:
        assert employer_token_from_source_name("Careers") is None
        assert employer_token_from_source_name("Careers (Greenhouse)") is None
        assert employer_token_from_source_name("") is None
        assert employer_token_from_source_name(None) is None
        assert employer_token_from_source_name("Group") is None


class TestEmployerWebsiteDomain:
    def test_employer_specific_subdomain_claims_website_and_domain(self) -> None:
        website, domain = employer_website_domain("https://cvshealth.wd1.myworkdayjobs.com")
        assert website == "https://cvshealth.wd1.myworkdayjobs.com"
        assert domain == "cvshealth.wd1.myworkdayjobs.com"

    def test_applytojob_subdomain_claims_domain(self) -> None:
        _website, domain = employer_website_domain("https://acme.applytojob.com")
        assert domain == "acme.applytojob.com"

    def test_shared_ats_hosts_claim_nothing(self) -> None:
        for url in (
            "https://job-boards.greenhouse.io/board/jobs",
            "https://jobs.ashbyhq.com/acme",
            "https://jobs.lever.co/acme",
            "https://jobs.smartrecruiters.com/Acme",
            "https://apply.workable.com/acme",
            "https://jobs.teamtailor.com/acme",
        ):
            website, domain = employer_website_domain(url)
            assert website is None and domain is None, url

    def test_missing_url_claims_nothing(self) -> None:
        assert employer_website_domain(None) == (None, None)
        assert employer_website_domain("") == (None, None)
