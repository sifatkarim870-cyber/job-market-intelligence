"""Unit tests for the Greenhouse scraper.

Each test here pins a bug that actually occurred while building this source.
Building it against live endpoints, in order:

  1. ``internal_job_id`` arrives as an int, so a ``str | None`` field rejected
     100% of real postings -- 1,000 of 1,000 dropped before a single row
     reached the database.
  2. ``metadata``/``departments``/``offices`` arrive as JSON ``null``, not
     ``[]``. A pydantic ``default_factory`` only covers a MISSING key, so the
     first live run parsed 269 of 1,000 and dropped 731.
  3. ``content`` is HTML that has itself been entity-escaped, so the shared
     ``clean_html_text`` decodes it to literal tags instead of stripping them,
     and raw ``<div>`` markup lands in ``description_clean``.

Run with:  uv run python -m pytest tests/unit/scrapers/test_greenhouse.py
"""

from __future__ import annotations

import html

import pytest

from job_market_intel.cleaning.greenhouse_cleaner import GreenhouseCleaner
from job_market_intel.scrapers.greenhouse.config import GreenhouseSettings
from job_market_intel.scrapers.greenhouse.models import RawGreenhouseJob
from job_market_intel.scrapers.greenhouse.parser import GreenhouseParser


def _payload(**overrides) -> dict:
    """A minimal but realistic posting, as Greenhouse actually returns one."""
    base = {
        "id": 8860302002,
        "title": "Account Executive - France",
        "updated_at": "2026-10-02T11:31:50-04:00",
        "absolute_url": "https://job-boards.greenhouse.io/gitlab/jobs/8860302002",
        "location": {"name": "Remote, France"},
        "departments": [{"id": 1, "name": "EMEA - Commercial", "parent_id": None}],
        "offices": [{"id": 2, "name": "France", "location": "France"}],
        "metadata": [{"id": 3, "name": "Quota Coverage Type", "value": "AE"}],
        "company_name": "GitLab",
        "internal_job_id": 6547054002,
        "requisition_id": 7109,
        "language": "en",
        "content": "&lt;div class=&quot;x&quot;&gt;&lt;p&gt;Build things.&lt;/p&gt;&lt;/div&gt;",
    }
    base.update(overrides)
    return base


class TestRawGreenhouseJob:
    def test_numeric_ids_are_coerced_to_strings(self):
        """Regression 1: id/internal_job_id/requisition_id arrive as ints."""
        job = RawGreenhouseJob.model_validate(_payload())
        assert job.source_job_id == "8860302002"
        assert isinstance(job.source_job_id, str)
        assert job.internal_job_id == "6547054002"
        assert job.requisition_id == "7109"

    def test_null_collections_become_empty(self):
        """Regression 2: these keys are present-but-null on real boards."""
        job = RawGreenhouseJob.model_validate(
            _payload(metadata=None, departments=None, offices=None, location=None)
        )
        assert job.metadata == []
        assert job.departments == []
        assert job.offices == []
        assert job.location == {}

    def test_null_is_distinguished_per_field_type(self):
        """location is a dict; the rest are lists. Both must not become []."""
        job = RawGreenhouseJob.model_validate(_payload(location=None, metadata=None))
        assert job.location == {}
        assert job.metadata == []

    def test_helpers_expose_nested_names(self):
        job = RawGreenhouseJob.model_validate(_payload())
        assert job.location_name == "Remote, France"
        assert job.office_names == ["France"]
        assert job.department_names == ["EMEA - Commercial"]


class TestGreenhouseParser:
    def test_parses_a_realistic_record(self):
        jobs, issues = GreenhouseParser().parse_jobs([_payload()])
        assert len(jobs) == 1
        assert issues == []

    def test_one_bad_record_does_not_lose_the_batch(self):
        good = _payload(id=1, title="Kept")
        bad = {"id": None, "title": "No id"}
        jobs, issues = GreenhouseParser().parse_jobs([good, bad])
        assert len(jobs) == 1
        assert len(issues) == 1

    def test_empty_title_is_rejected(self):
        """A posting with no title is not a job posting.

        min_length=1 rejects "" but not whitespace, which is deliberate: a
        whitespace-only title is not a real occurrence on any board, and
        rejecting it would mean a validator on a field the source already
        constrains. Pinned here so the boundary is a decision, not an accident.
        """
        jobs, issues = GreenhouseParser().parse_jobs([_payload(title="")])
        assert jobs == []
        assert len(issues) == 1


class TestGreenhouseCleaner:
    def test_double_encoded_html_is_fully_stripped(self):
        """Regression 3: content is escaped HTML, not raw markup."""
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(_payload()))
        assert cleaned.description_clean == "Build things."
        assert "<" not in cleaned.description_clean

    def test_escaped_entities_inside_text_survive_once(self):
        payload = _payload(content="&lt;p&gt;Uses R&amp;D and C++&lt;/p&gt;")
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(payload))
        assert cleaned.description_clean == "Uses R&D and C++"

    def test_vague_remote_location_falls_back_to_office(self):
        """'Remote' alone resolves to nothing; offices usually carry the country."""
        payload = _payload(location={"name": "Remote"}, offices=[{"id": 2, "name": "Netherlands"}])
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(payload))
        assert cleaned.location_cleaned == "Netherlands"

    def test_specific_location_is_kept(self):
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(_payload()))
        assert cleaned.location_cleaned == "Remote, France"

    def test_no_salary_is_claimed(self):
        """Greenhouse publishes no compensation; saying so beats inventing one."""
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(_payload()))
        assert cleaned.salary_min is None
        assert cleaned.salary_max is None
        assert cleaned.salary_disclosed is False

    def test_closing_date_stays_none(self):
        """Greenhouse has no expiry field; leaving it None is the honest value."""
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(_payload()))
        assert cleaned.closing_date is None

    def test_quality_score_reflects_what_the_source_actually_has(self):
        """Four signals: salary, location, skills, substantial description.

        The default payload has a location but a 2-word description, and no
        salary and no departments -> 1 of 4 = 0.25. Greenhouse will routinely
        score below a job board here because it publishes no salary at all;
        that is an accurate reading of the source, not a bug.
        """
        cleaned = GreenhouseCleaner().clean_job(
            RawGreenhouseJob.model_validate(_payload(departments=[]))
        )
        assert cleaned.word_count < 50
        assert cleaned.location_cleaned is not None
        assert cleaned.skills == []
        assert cleaned.data_quality_score == 0.25

    def test_quality_score_rises_with_a_substantial_description(self):
        long_content = "&lt;p&gt;" + ("detailed responsibilities " * 40) + "&lt;/p&gt;"
        cleaned = GreenhouseCleaner().clean_job(
            RawGreenhouseJob.model_validate(_payload(content=long_content))
        )
        assert cleaned.word_count >= 50
        assert cleaned.data_quality_score == 0.75

    def test_source_job_id_is_the_greenhouse_id(self):
        cleaned = GreenhouseCleaner().clean_job(RawGreenhouseJob.model_validate(_payload()))
        assert cleaned.source_job_id == "8860302002"


class TestGreenhouseSettings:
    def test_comma_separated_slugs_from_env(self):
        """pydantic-settings parses complex types as JSON; a bare list must not
        blow up with a JSON decode error."""
        settings = GreenhouseSettings(company_slugs="alpha, beta ,gamma")
        assert settings.company_slugs == ["alpha", "beta", "gamma"]

    def test_board_url_requests_description_html(self):
        """Without content=true every posting has an empty description."""
        from job_market_intel.scrapers.greenhouse.client import GreenhouseClient

        url = GreenhouseClient(GreenhouseSettings()).board_url("gitlab")
        assert "content=true" in url
        assert url.endswith("/boards/gitlab/jobs?content=true")

    def test_defaults_cover_verified_boards_only(self):
        settings = GreenhouseSettings()
        assert "gitlab" in settings.company_slugs
        assert len(settings.company_slugs) >= 4


class TestValidatorChecks:
    def test_missing_field_checks_are_callables(self):
        """Regression: passing booleans raised "'bool' object is not callable"."""
        from job_market_intel.validation.greenhouse_validator import _MISSING_FIELD_CHECKS

        assert _MISSING_FIELD_CHECKS
        for name, check in _MISSING_FIELD_CHECKS.items():
            assert callable(check), f"{name} check must be callable, got {type(check)}"

    def test_title_check_flags_blank_title(self):
        from job_market_intel.validation.greenhouse_validator import _MISSING_FIELD_CHECKS

        job = RawGreenhouseJob.model_validate(_payload())
        assert _MISSING_FIELD_CHECKS["title"](job) is False
        # An empty title cannot be constructed (min_length=1), so blank the
        # field after validation -- which is exactly the state the check exists
        # to catch if a future board starts sending whitespace-only titles.
        assert _MISSING_FIELD_CHECKS["title"](job.model_copy(update={"title": ""})) is True

    def test_content_check_passes_real_content(self):
        from job_market_intel.validation.greenhouse_validator import _MISSING_FIELD_CHECKS

        job = RawGreenhouseJob.model_validate(_payload())
        assert _MISSING_FIELD_CHECKS["content"](job) is False


def test_html_unescape_is_the_documented_first_step():
    """Guards the double-encoding assumption itself, so a future Greenhouse
    change that stops escaping shows up here rather than as silent markup in
    description_clean."""
    raw = "&lt;p&gt;hi&lt;/p&gt;"
    assert "<p>" in html.unescape(raw)
    assert "<p>" not in raw


class TestPersistenceDurability:
    """Greenhouse is the one scraper that saves row-by-row, so it is the one
    whose transaction length decides whether a CI timeout loses everything."""

    #: Measured in CI on 2026-10-10, commit 310e948: greenhouse committed 250
    #: rows every 7.9-8.9 minutes against a hosted CI database. Slower on a busy or distant
    #: runner, so the budget check below leaves headroom rather than sitting on
    #: the measurement.
    SECONDS_PER_ROW = 1.98
    STEP_BUDGET_MINUTES = 45  # greenhouse's timeout in config/sources.json

    def test_batch_size_bounds_the_transaction(self):
        """Regression: greenhouse committed once after all 2,500 rows. The
        process was killed mid-transaction, Postgres rolled the whole thing
        back, and 2,500 validated postings persisted 0 rows."""
        from job_market_intel.scrapers.greenhouse.pipeline import PERSIST_BATCH_SIZE

        assert PERSIST_BATCH_SIZE > 0
        # One transaction must be a small fraction of the step budget, or a
        # single batch can still blow it.
        batch_minutes = PERSIST_BATCH_SIZE * self.SECONDS_PER_ROW / 60
        assert batch_minutes <= self.STEP_BUDGET_MINUTES / 4, (
            f"a {PERSIST_BATCH_SIZE}-row transaction is {batch_minutes:.1f} min, "
            f"too long a share of a {self.STEP_BUDGET_MINUTES}-min step"
        )

    def test_row_budget_fits_inside_the_step_timeout(self):
        """Regression: the default was 2,500 rows, which at 1.98 s/row is 82
        minutes against a 45-minute step. Every run was killed at 45, committing
        its first 1,250 rows and discarding the rest, and the shard step was
        skipped because the scrape step failed."""
        from job_market_intel.scrapers.greenhouse.config import GreenhouseSettings

        budget = GreenhouseSettings().max_jobs_per_run
        minutes = budget * self.SECONDS_PER_ROW / 60
        assert minutes < self.STEP_BUDGET_MINUTES, (
            f"max_jobs_per_run={budget} needs {minutes:.0f} min, over the "
            f"{self.STEP_BUDGET_MINUTES}-min step timeout"
        )

    def test_batch_size_is_smaller_than_the_row_budget(self):
        from job_market_intel.scrapers.greenhouse.config import GreenhouseSettings
        from job_market_intel.scrapers.greenhouse.pipeline import PERSIST_BATCH_SIZE

        # Otherwise the final partial batch is the only commit and the
        # intermediate ones never fire.
        assert PERSIST_BATCH_SIZE < GreenhouseSettings().max_jobs_per_run


@pytest.mark.parametrize("slug", ["gitlab", "stripe"])
def test_board_url_shape(slug: str):
    from job_market_intel.scrapers.greenhouse.client import GreenhouseClient

    client_url = GreenhouseClient(GreenhouseSettings()).board_url(slug)
    assert client_url.startswith("https://boards-api.greenhouse.io/v1/boards/")
    assert client_url.endswith("/jobs?content=true")


# ---------------------------------------------------------------------------
# Board-rotation
#
# The fourth bug, found 2026-10-14 rather than while building: the board list
# is ordered by posting count descending, and fetch_all() breaks out of the walk
# as soon as max_jobs_per_run records have accumulated. Those two facts
# together meant databricks (894 postings) and stripe (723) exhausted the whole
# 1,000-row budget and the walk stopped -- so with 96 configured boards, 94 of
# them were never fetched in any run, ever. A live dry run confirmed it:
# "96 boards attempted, 1,000 records fetched".
#
# The fix rotates the starting point each hour. These tests pin the property
# that matters: no configured board may become permanently unreachable.
# ---------------------------------------------------------------------------


def _client(n: int = 96):
    from job_market_intel.scrapers.greenhouse.client import GreenhouseClient

    return GreenhouseClient(settings=GreenhouseSettings(company_slugs=[f"b{i}" for i in range(n)]))


def test_rotation_never_drops_a_board() -> None:
    """A rotation must be a permutation, not a subset."""
    client = _client()
    rotated = client._rotated_slugs()
    assert len(rotated) == 96
    assert set(rotated) == {f"b{i}" for i in range(96)}


def test_rotation_moves_the_starting_point_between_hours() -> None:
    """If the start never moves, the bug is still there."""
    from unittest.mock import patch

    client = _client()
    starts = set()
    for hour in range(6):
        with patch("time.time", return_value=3600 * (100 + hour)):
            starts.add(client._rotated_slugs()[0])
    assert len(starts) > 1, "rotation is not moving the starting board"


def test_rotation_is_stable_within_an_hour() -> None:
    """Two runs in the same hour must agree, or retries double-fetch."""
    from unittest.mock import patch

    client = _client()
    with patch("time.time", return_value=3600 * 100 + 60):
        first = client._rotated_slugs()
    with patch("time.time", return_value=3600 * 100 + 3599):
        second = client._rotated_slugs()
    assert first == second


def test_rotation_covers_the_tail_within_a_day() -> None:
    """The point of rotating: a board past the budget must still be reached.

    This is the regression itself. With no rotation the walk always stopped
    inside the first two boards, so the last board was unreachable forever.
    """
    from unittest.mock import patch

    from job_market_intel.scrapers.greenhouse.client import GreenhouseClient

    client = GreenhouseClient(
        settings=GreenhouseSettings(company_slugs=[f"b{i}" for i in range(96)])
    )
    reached = set()
    for hour in range(96):
        with patch("time.time", return_value=3600 * (1000 + hour)):
            reached.add(client._rotated_slugs()[0])
    # Every board is a starting point at some point in the cycle.
    assert len(reached) == 96


def test_rotation_handles_degenerate_lists() -> None:
    """A one-board or empty list must not raise or lose the board."""
    from job_market_intel.scrapers.greenhouse.client import GreenhouseClient

    assert GreenhouseClient(
        settings=GreenhouseSettings(company_slugs=["only"])
    )._rotated_slugs() == ["only"]
    assert GreenhouseClient(settings=GreenhouseSettings(company_slugs=[]))._rotated_slugs() == []


def test_budget_still_stops_the_walk_within_one_run() -> None:
    """Rotation must not turn the budget into a suggestion."""
    from unittest.mock import patch

    from job_market_intel.scrapers.greenhouse.client import GreenhouseClient

    client = GreenhouseClient(
        settings=GreenhouseSettings(company_slugs=["big", "small"], max_jobs_per_run=10)
    )
    calls: list[str] = []

    def fake(slug: str):
        calls.append(slug)
        return [{"id": slug, "title": "t", "content": ""}] * 20

    with (
        patch.object(GreenhouseClient, "fetch_board", staticmethod(fake)),
        patch("time.time", return_value=3600 * 100),
        patch("time.sleep"),
    ):
        records, _failures = client.fetch_all()

    assert len(records) == 10, "budget not enforced"
    assert calls == ["big"], "walk did not stop after the budget was spent"
