"""P5.3: register_backup_task.ps1 must create the weekly full export task.

The daily + logon triggers stay incremental; the weekly task passes ``full``
as ``%1`` so the wrapper selects ``--full``. This guard pins the PS1's
schedule contract so a future half-edit cannot silently drop weekly fulls.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _ps1() -> str:
    return (ROOT / "scripts" / "register_backup_task.ps1").read_text(encoding="utf-8", errors="replace")


def _wrapper() -> str:
    return (ROOT / "scripts" / "run_corpus_sync.cmd").read_text(encoding="utf-8", errors="replace")


def test_ps1_registers_daily_and_weekly_full_and_logon():
    text = _ps1()
    assert 'schtasks /create /tn $dailyName /tr "`"$wrapper`"" /sc daily' in text
    assert 'schtasks /create /tn $weeklyName /tr "`"$wrapper`" full" /sc weekly /d $WeeklyDay' in text
    assert '$dailyName = "JMI Corpus Sync (daily)"' in text
    assert '$weeklyName = "JMI Corpus Sync (weekly full)"' in text
    assert "$logonName" in text
    # Weekly defaults are pinned: Sunday 04:20 (after the daily 03:20).
    assert "[int]    $WeeklyHour  = 4" in text
    assert "[int]    $WeeklyMinute = 20" in text
    assert '[string] $WeeklyDay   = "SUN"' in text


def test_wrapper_accepts_full_arg_and_ps1_flags_agree():
    # The wrapper must understand the "full" argument the PS1 passes.
    assert 'if /I "%~1"=="full" set "EXPORT_MODE=--full"' in _wrapper()
    assert 'set "EXPORT_MODE=--incremental"' in _wrapper()
