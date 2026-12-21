"""Unit tests for scripts/run_browser_scraper.py's bot-challenge decision.

104_tw answers GitHub Actions' datacenter IPs with a managed challenge while
serving ordinary pages to a residential IP, so its challenge can never clear
in CI. P0.7 keeps the source enabled for local runs and marks it
``challenge_non_fatal`` in its site config: the runner must report the run as
BLOCKED, exit 0, write ``blocked=true`` so the workflow skips the export, and
leave a note in the Actions step summary. Every other site must keep failing
loudly on a challenge.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from job_market_intel.scrapers.browser_scraper.config import (
    BrowserSiteConfig,
    load_browser_site_config,
)
from job_market_intel.scrapers.browser_scraper.exceptions import BrowserChallengeError

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "run_browser_scraper.py"

CHALLENGE = "https://www.104.com.tw/jobs/search/ returned a bot challenge (matched 'challenge-platform')"


def _load_script():
    spec = importlib.util.spec_from_file_location("_run_browser_scraper", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_runner = _load_script()


class _ChallengePipeline:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def run(self, *, store_db: bool = True, max_jobs: int | None = None) -> Any:
        raise BrowserChallengeError(CHALLENGE)


def _prepare(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    code: str,
    non_fatal: bool,
) -> tuple[Path, Path]:
    summary = tmp_path / "summary.md"
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(_runner, "BrowserScraperPipeline", _ChallengePipeline)
    monkeypatch.setattr(_runner, "BrowserScraperSettings", lambda: SimpleNamespace(sites_dir="unused"))
    monkeypatch.setattr(
        _runner,
        "load_browser_site_config",
        lambda source, sites_dir=None: BrowserSiteConfig(
            source_code=source,
            source_name="Test Board",
            country="Testland",
            base_url="https://example.com",
            listing_path="/jobs",
            challenge_non_fatal=non_fatal,
        ),
    )
    monkeypatch.setattr(sys, "argv", ["run_browser_scraper.py", "--source-code", code, "--no-db"])
    return summary, output


def test_challenge_on_a_non_fatal_site_is_reported_blocked_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary, output = _prepare(monkeypatch, tmp_path, code="104_tw", non_fatal=True)

    assert _runner.main() == 0

    out = capsys.readouterr().out
    assert "BLOCKED BY BOT CHALLENGE (non-fatal)" in out
    assert "challenge-platform" in out
    assert "blocked=true" in output.read_text(encoding="utf-8")
    note = summary.read_text(encoding="utf-8")
    assert "104_tw" in note and "BLOCKED" in note and "no export" in note


def test_challenge_still_fails_a_site_without_the_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary, output = _prepare(monkeypatch, tmp_path, code="ethiojobs", non_fatal=False)

    with pytest.raises(BrowserChallengeError):
        _runner.main()

    assert not summary.exists()
    assert not output.exists()


@pytest.mark.parametrize(
    "code",
    [
        "104_tw",
        "ghanajob_com",
        "yenibiris",
        "rozee_pk",
        "bumeran_com_ar",
        "bumeran_com_pe",
        "occ_com_mx",
    ],
)
def test_chronic_ci_challenged_sites_are_marked_challenge_non_fatal(code: str) -> None:
    """The boards Cloudflare refuses from a runner IP, and only those."""
    assert load_browser_site_config(code).challenge_non_fatal is True


@pytest.mark.parametrize("code", ["ethiojobs", "mojedelo", "pracuj_pl"])
def test_other_browser_sites_keep_challenges_fatal(code: str) -> None:
    assert load_browser_site_config(code).challenge_non_fatal is False
