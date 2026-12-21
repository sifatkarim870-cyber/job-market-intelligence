"""Unit tests for scripts/run_occ_com_mx_scraper.py's bot-challenge decision.

OCC's listing sits behind a Cloudflare managed challenge that a GitHub runner's
datacenter IP never clears. P0.7's follow-up marks the site challenge_non_fatal
so its bespoke runner reports BLOCKED, exits 0, writes blocked=true (the
workflow then skips the export) and leaves the browser matrix green. Without
the flag the challenge must still fail the run.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from job_market_intel.scrapers.browser_scraper.config import BrowserSiteConfig
from job_market_intel.scrapers.browser_scraper.exceptions import BrowserChallengeError
from job_market_intel.scrapers.occ_com_mx.exceptions import OccComMxChallengeError

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "run_occ_com_mx_scraper.py"

CHALLENGE = "https://www.occ.com.mx/empleos/ returned a bot challenge (matched 'challenge-platform')"


def _load_script():
    spec = importlib.util.spec_from_file_location("_run_occ_com_mx_scraper", _SCRIPT)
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
        raise OccComMxChallengeError(CHALLENGE)


def _prepare(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    non_fatal: bool,
    extra_args: list[str] | None = None,
) -> tuple[Path, Path]:
    summary = tmp_path / "summary.md"
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(_runner, "OccComMxPipeline", _ChallengePipeline)
    monkeypatch.setattr(_runner, "BrowserScraperSettings", lambda: SimpleNamespace(sites_dir="unused"))
    monkeypatch.setattr(_runner, "get_settings", lambda: SimpleNamespace(log_level="INFO"))
    monkeypatch.setattr(_runner, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(
        _runner,
        "load_browser_site_config",
        lambda source, sites_dir=None: BrowserSiteConfig(
            source_code=source,
            source_name="OCC Mundial (Mexico)",
            country="Mexico",
            base_url="https://www.occ.com.mx",
            listing_path="/empleos/",
            challenge_non_fatal=non_fatal,
        ),
    )
    monkeypatch.setattr(sys, "argv", ["run_occ_com_mx_scraper.py", *(extra_args or [])])
    return summary, output


def test_challenge_on_the_non_fatal_occ_site_is_reported_blocked_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary, output = _prepare(monkeypatch, tmp_path, non_fatal=True, extra_args=["--max-jobs", "5"])

    assert _runner.main() == 0

    out = capsys.readouterr().out
    assert "OCC_COM_MX - BLOCKED BY BOT CHALLENGE (non-fatal)" in out
    assert "challenge-platform" in out
    assert "blocked=true" in output.read_text(encoding="utf-8")
    assert "occ_com_mx" in summary.read_text(encoding="utf-8")


def test_challenge_still_fails_when_the_site_is_not_flagged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary, output = _prepare(monkeypatch, tmp_path, non_fatal=False)

    with pytest.raises(BrowserChallengeError):
        _runner.main()

    assert not summary.exists()
    assert not output.exists()
