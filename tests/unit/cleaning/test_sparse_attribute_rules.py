"""Unit tests for the P1.12 conservative sparse-attribute backfill rules.

These are pure, DB-free tests over the rule functions in
``cleaning/sparse_attribute_rules.py``. They pin the documented decisions:
* experience level is taken from explicit title markers or structured labels
  only -- never from ``seniority_hint``, ``job_title_en``, or years text;
* employment type from explicit title/label markers with mixed-type
  conflicts left NULL;
* remote scope is never invented: bare "Remote" and legacy placeholder
  location strings stay NULL.
"""

from __future__ import annotations

import pytest

from job_market_intel.cleaning.sparse_attribute_rules import (
    classify_employment_label,
    classify_experience_label,
    classify_remote_label,
    classify_remote_location_text,
    employment_type_from_title,
    experience_level_from_title,
    extract_label_from_description,
    is_pure_global_location_text,
    location_text_names_geography,
    remote_work_type_from_title,
)

# ============================================================================
# Experience level
# ============================================================================


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Senior Software Engineer", "senior"),
        ("Sr. Data Scientist", "senior"),
        ("Seniors Living Coordinator", None),  # "Senior Living" exclusion
        ("Senior Vice President, Sales", "executive"),  # strong VP wins, senior excluded
        ("Team Lead, Core Platform", "lead"),
        ("Tech Lead", "lead"),
        ("Lead Data Engineer", "lead"),
        ("Product Marketing Lead", "lead"),
        ("Lead Generation Specialist", None),  # lead generation is not a team lead
        ("Principal Software Engineer", "principal"),
        ("Staff/Principal Product Designer", "principal"),
        ("Principal, Elementary School", None),  # principal without a role noun
        ("Chief Technology Officer", "executive"),
        ("Chief Comms Officer", "executive"),
        ("Vice President, Product", "executive"),
        ("VP of Engineering (Agentic AI)", "executive"),
        ("VP-LS Monteur", None),  # hyphenated non-role "VP" code
        ("Personal Assistant CEO", None),  # support role, not C-suite
        ("Software Engineer - CTO Office", None),  # department tag, not C-suite
        ("CTO Operations Engineer", None),  # engineer role, not C-suite
        ("CFO", "executive"),  # a standalone C-level role title
        ("Credit Marketing Officer (CMO)", None),  # acronym is a different role
        ("Executive Director of Diligence", "executive"),
        ("Managing Director, Originations", "executive"),
        ("Junior Software Engineer", "junior"),
        ("Jr. Accountant", "junior"),
        ("Ingeniero de Calidad Junior (H/M)", "junior"),
        ("Mid - Senior SOC Analyst", None),  # conflicting range
        ("Junior/Senior Marketing Executive", None),  # conflicting range
        ("Medior Software Developer", "mid"),
        ("Mid-Level Designer", "mid"),
        ("Intermediate Care Nurse", None),  # not an explicit mid-level marker
        ("Entry Level Analyst", "entry"),
        ("Intern, Quantum Architecture", "entry"),
        ("Internship Sales Marketing", "entry"),
        ("Management Trainee", "entry"),
        ("New Grad Software Engineer", "entry"),
        ("Apprentice Electrician", "entry"),
        ("Stagiaire Marketing", "entry"),
        ("Temporary Assistant Stage Manager", None),  # "stage manager" staging role
        (None, None),
        ("", None),
    ],
)
def test_experience_level_from_title(title: str | None, expected: str | None) -> None:
    assert experience_level_from_title(title) == expected


# ============================================================================
# Employment type
# ============================================================================


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Full Time Math Teacher in Japan", "full_time"),
        ("Medical Assistant (Full-time)", "full_time"),
        ("Koch (m/w/d) in Vollzeit", "full_time"),
        ("Verkoper Fulltime", "full_time"),
        ("Brand Representative (Part time/Casual)", "part_time"),
        ("Retail Sales Associate - Part Time", "part_time"),
        ("Mitarbeiter im Verkauf (Teilzeit)", "part_time"),
        ("Software Engineer Intern", "internship"),
        ("Co-op Software Engineering Student", "internship"),
        ("Apprentice Electrician", "apprenticeship"),
        ("Freelance Video Producer/Editor", "freelance"),
        ("Floating School Administrator (Independent Contractor)", "freelance"),
        ("Respiratory Therapist (Contract)", "contract"),
        ("Contract Opportunity: Home Care Providers (1099)", "contract"),
        ("Property Tax Consultant - Texas (Contract Position)", "contract"),
        ("IT Support Engineer (1-Year Contract)", "contract"),
        ("Contract Manager", None),  # role, not a contract engagement
        ("Contract Specialist", None),
        ("Seasonal Sales Representative", "temporary"),
        ("Interim Controller", "temporary"),
        ("Temp to Full Time Employee Application", None),  # ambiguous
        ("Part-Time/Full-Time Store Associate", None),  # mixed
        ("Part-time to Full-time Analyst", None),
        (None, None),
    ],
)
def test_employment_type_from_title(title: str | None, expected: str | None) -> None:
    assert employment_type_from_title(title) == expected


# ============================================================================
# Remote work type
# ============================================================================


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Systems Engineer - Hybrid", "hybrid"),
        ("Capital Markets Analyst (Hybrid)", "hybrid"),
        ("On-Site Project Manager - Furniture Installations", "on_site"),
        ("Academic Tutor (IN-PERSON)", "on_site"),
        ("Onsite Coding Teacher K-6", "on_site"),
        ("Senior JAVA Backend Engineer - Remote", None),  # bare remote, no scope
        ("Implementation Project Manager II (Remote)", None),
        ("Remote Accountant (Full-Time)", None),  # scope not asserted by title
        ("Transaction Monitoring Analyst - (100% remote Worldwide)", "remote_global"),
        ("Marketing Project Manager - Remote Worldwide", "remote_global"),
        ("Work from Anywhere Writer", "remote_global"),
        ("Hybrid/On-Site Field Technician", None),  # conflicting markers
        (None, None),
    ],
)
def test_remote_work_type_from_title(title: str | None, expected: str | None) -> None:
    assert remote_work_type_from_title(title) == expected


# ============================================================================
# Remote location alias classification
# ============================================================================


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Remote - Denmark", {"remote"}),
        ("Remote, Singapore", {"remote"}),
        ("Remote UK", {"remote"}),
        ("Remote in Reston, VA 20190", {"remote"}),
        ("Remote, Worldwide", {"remote", "global"}),
        ("Worldwide / remote", {"remote", "global"}),
        ("Anywhere in the World", {"global"}),
        ("Worldwide", {"global"}),
        ("Global Remote", {"remote", "global"}),
        ("Hybrid - Tampa, FL", {"hybrid"}),
        ("Hybrid", {"hybrid"}),
        ("On-Site", {"onsite"}),
        ("Presencial", {"onsite"}),
        ("Manhattan, NY", set()),
        ("Worldwide / remote (unspecified location)", {"remote", "global"}),
        ("", set()),
    ],
)
def test_classify_remote_location_text(text: str, expected: set[str]) -> None:
    assert set(classify_remote_location_text(text)) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Anywhere in the World", True),
        ("Worldwide", True),
        ("Remote, Worldwide", True),
        ("Global Remote", True),
        ("Anywhere in the World; London", False),  # picker artifact, not a global claim
        ("Worldwide / remote (unspecified location)", False),
        ("Remote - Denmark", False),
    ],
)
def test_is_pure_global_location_text(text: str, expected: bool) -> None:
    assert is_pure_global_location_text(text) is expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Remote - Denmark", True),
        ("Remote, Singapore", True),
        ("Remote UK", True),
        ("Remote", False),
        ("Fully Remote", False),
        ("Remote - Professional Nurse - LPN", False),  # role words, no geography
    ],
)
def test_location_text_names_geography(text: str, expected: bool) -> None:
    # The backfill passes the ref countries/regions/cities lexicon; these
    # texts only name Denmark, Singapore, or UK among those places.
    assert (
        location_text_names_geography(text, ("denmark", "singapore", "uk", "reston", "mexico city", "new york"))
        is expected
    )


# ============================================================================
# Structured description labels
# ============================================================================


def test_employment_label_classification() -> None:
    assert classify_employment_label("Full-time") == "full_time"
    assert classify_employment_label("full time") == "full_time"
    assert classify_employment_label("Permanent") == "full_time"
    assert classify_employment_label("Part-time") == "part_time"
    assert classify_employment_label("Contract") == "contract"
    assert classify_employment_label("Fixed-term") == "contract"
    assert classify_employment_label("Temporary (Fixed Term) (Seasonal)") == "temporary"
    assert classify_employment_label("Intern") == "internship"
    assert classify_employment_label("Apprenticeship") == "apprenticeship"
    assert classify_employment_label("Independent Contractor, Full-time") == "freelance"
    assert classify_employment_label("Part-time to Full-Time") is None
    assert classify_employment_label("Contract Management") is None
    assert classify_employment_label("Volunteer") is None
    assert classify_employment_label("Casual") is None


def test_experience_label_classification() -> None:
    assert classify_experience_label("Entry level") == "entry"
    assert classify_experience_label("Graduate") == "entry"
    assert classify_experience_label("Junior") == "junior"
    assert classify_experience_label("Mid") == "mid"
    assert classify_experience_label("Intermediate") == "mid"
    assert classify_experience_label("Senior Level") == "senior"
    assert classify_experience_label("Advanced") == "senior"
    assert classify_experience_label("Principal") == "principal"
    assert classify_experience_label("Executive") == "executive"
    assert classify_experience_label("Junior, Mid-Level, Senior") is None  # range
    assert classify_experience_label("Mid-Senior Level") is None  # range
    assert classify_experience_label("Not Applicable") is None
    assert classify_experience_label("Not specified") is None


def test_remote_label_classification() -> None:
    assert classify_remote_label("Hybrid") == "hybrid"
    assert classify_remote_label("Hybrid | Flexible In-Office & Remote") == "hybrid"
    assert classify_remote_label("On-site") == "on_site"
    assert classify_remote_label("In-Person") == "on_site"
    assert classify_remote_label("Worldwide") == "remote_global"
    assert classify_remote_label("Remote from anywhere in Germany") is None  # scope inferred by reader, not rule
    assert classify_remote_label("Fully Remote") is None
    assert classify_remote_label("Remote") is None


def test_extract_label_from_description() -> None:
    emp = "About the role. Employment Type: Full-time\nHours per Week: 40 hours/week Typical Daily Schedule: 8 am-5 pm"
    code, raw = extract_label_from_description(emp, "employment")
    assert code == "full_time"
    assert raw.startswith("Full-time")

    exp = "Seniority Level: Executive Reporting To: Accounts Manager Location Ebene, Mauritius"
    exp_code, exp_raw = extract_label_from_description(exp, "experience")
    assert exp_code == "executive"
    assert exp_raw.startswith("Executive")

    rem = "Work Arrangement: Onsite\nAbout Us A career at Hitachi Rail..."
    rem_code, rem_raw = extract_label_from_description(rem, "remote")
    assert rem_code == "on_site"
    assert rem_raw.startswith("Onsite")

    assert extract_label_from_description(None, "employment") == (None, None)
    assert extract_label_from_description("no labels here", "employment") == (None, None)
