"""tests/unit/test_workflows_are_valid.py

Workflow files are validated by yaml.safe_load before every deploy, and that
is not enough. PyYAML silently keeps the LAST of two duplicate mapping keys
instead of raising, so a step written with two ``env:`` blocks parses cleanly,
looks correct in review, and is rejected by GitHub only when someone tries to
dispatch it:

    HTTP 422: Invalid Argument - failed to parse workflow:
    (Line: 108, Col: 9): 'env' is already defined

That happened to all five seeded workflows at once when the DSN indirection was
introduced. The duplicate was introduced and locally "verified" in the same
edit.

These tests use a loader that rejects duplicate keys, so the failure surfaces
in the suite rather than on a dispatch.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

WORKFLOW_DIR = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows"

#: No workflow should reference a hosted database secret; there is no hosted DB.
DEAD_SECRETS = (
    "secrets.DATABASE_URL",
    "secrets.CI_DATABASE_URL",
    "CI_DATABASE_URL",
    "NEON_DATABASE_URL",
)


class StrictLoader(yaml.SafeLoader):
    """SafeLoader that raises on a duplicate mapping key."""


def _construct_mapping(self, node, deep=False):
    seen = set()
    for key_node, _value_node in node.value:
        key = self.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(self, node, deep=deep)


StrictLoader.construct_mapping = _construct_mapping


def workflow_files() -> list[pathlib.Path]:
    return sorted(WORKFLOW_DIR.glob("*.yml"))


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_workflow_has_no_duplicate_keys(path: pathlib.Path):
    """GitHub rejects a duplicate mapping key that PyYAML happily accepts."""
    yaml.load(path.read_text(encoding="utf-8"), Loader=StrictLoader)


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_workflow_does_not_use_a_hosted_database_secret(path: pathlib.Path):
    """There is no hosted database; CI uses a throwaway container.

    The one allowed occurrence is inside a comment, so the test asserts on
    active uses rather than raw text.
    """
    text = path.read_text(encoding="utf-8")
    active = [
        line
        for line in text.splitlines()
        if any(secret in line for secret in DEAD_SECRETS) and not line.lstrip().startswith("#")
    ]
    assert not active, f"{path.name} still uses a hosted database secret: {active}"


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_steps_that_dump_a_database_name_one(path: pathlib.Path):
    """A step that actually dumps must say which database it dumps.

    A step with no DATABASE_URL silently inherits whatever the job set, or
    falls through to the local default and dumps that. That is how the pg_dump
    step once kept targeting a different database than the rest of its
    workflow: it carried its own hardcoded reference and nothing tied it to the
    seeded database.

    The check is on the pg_dump INVOCATION, not the mention: one step installs
    pg_dump from the PGDG repository and mentions it in a comment without ever
    connecting to anything.
    """
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job_name, job in (doc.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            name = step.get("name", "<unnamed>")
            run = str(step.get("run", ""))
            if '"$PG_BIN/pg_dump" -h' not in run:
                continue
            env = step.get("env") or {}
            assert "DATABASE_URL" in env, f"{path.name}::{job_name}::{name} dumps without naming a DSN"


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_seed_steps_name_a_dsn(path: pathlib.Path):
    """The state-snapshot restore must be told which database to restore into."""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job_name, job in (doc.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            if "restore_state_snapshot" not in str(step.get("run", "")):
                continue
            run = str(step["run"])
            if "--download-only" in run:
                # The seed job only downloads the snapshot into an artifact; no DB is touched.
                continue
            assert "--dsn" in run, (
                f"{path.name}::{job_name}::{step.get('name')} restores without --dsn, "
                "so it defaults to the laptop's DSN and fails on every runner"
            )
            assert "postgres:postgres@localhost:5432/jmi_ci" in run, (
                f"{path.name}::{job_name}::{step.get('name')} restores without pointing at the CI container DSN"
            )


#: Phase 2B.3: an export job must be bounded so a hung HF upload can never keep
#: the whole run alive (a scrape_html export on 2026-12-31 ran 8h+ despite the
#: declared 90 min ceiling -- regress that failure mode explicitly).
EXPORT_JOB_TIMEOUT_CEILING_MINUTES = 120


@pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
def test_export_jobs_declare_a_bounded_timeout(path: pathlib.Path):
    """Every job whose runs include upload_corpus_export / export_corpus_shards
    must declare a hard timeout-minutes at or below the Phase 2B.3 ceiling."""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job_name, job in (doc.get("jobs") or {}).items():
        steps = job.get("steps") or []
        is_export = any(
            "upload_corpus_export" in str(s.get("run", "")) or "export_corpus_shards" in str(s.get("run", ""))
            for s in steps
        )
        if not is_export:
            continue
        minutes = job.get("timeout-minutes")
        assert minutes is not None, (
            f"{path.name}::{job_name} runs an exporter without timeout-minutes (hang-protection, Phase 2B.3)"
        )
        assert int(minutes) <= EXPORT_JOB_TIMEOUT_CEILING_MINUTES, (
            f"{path.name}::{job_name} timeout-minutes={minutes} exceeds ceiling {EXPORT_JOB_TIMEOUT_CEILING_MINUTES}"
        )
