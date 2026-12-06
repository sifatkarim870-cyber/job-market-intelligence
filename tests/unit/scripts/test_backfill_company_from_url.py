"""URL employer extraction for the historical company backfill.

Only URL shapes where the captured segment is the employer are accepted. The
tempting-but-wrong cases (51job, custom-domain Greenhouse) must stay None, or
the backfill would create a company named after a city or a job id.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "backfill_company_from_url.py"


def _module():
    spec = importlib.util.spec_from_file_location("backfill_company_from_url", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _module()


def test_arbeitnow_company_segment() -> None:
    url = "https://www.arbeitnow.com/jobs/companies/databricks/lead-architect-92372"
    assert mod.employer_slug(url) == "databricks"


def test_greenhouse_board_token() -> None:
    url = "https://job-boards.greenhouse.io/five9/jobs/5257782004?gh_jid=5257782004"
    assert mod.employer_slug(url) == "five9"


def test_jobinja_and_himalayas_company_pages() -> None:
    assert mod.employer_slug("https://jobinja.ir/companies/snapp/jobs/123") == "snapp"
    assert mod.employer_slug("https://himalayas.app/companies/acme/jobs/backend") == "acme"


def test_custom_domain_greenhouse_has_no_board_token() -> None:
    """Only ?gh_jid= is present; the employer is not in the URL."""
    url = "https://www.five9.com/about/careers/job-detail?gh_jid=5257782004"
    assert mod.employer_slug(url) is None


def test_51job_url_has_no_employer() -> None:
    assert mod.employer_slug("https://msearch.51job.com/jobs/beijing-cyq/174053165.html") is None


def test_slug_is_lowercased_and_unquoted() -> None:
    url = "https://www.arbeitnow.com/jobs/companies/Zo%C3%AB/role-1"
    assert mod.employer_slug(url) == "zoë"
