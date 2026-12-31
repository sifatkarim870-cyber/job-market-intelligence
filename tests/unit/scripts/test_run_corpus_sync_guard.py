"""The nightly wrapper must never export after a failed merge.

``export_corpus_to_hf.py`` rebuilds ``shards/`` from local and deletes every
shard it did not just write. The merge is what folds CI's shards into local
first. Exporting after a failed merge therefore deletes exactly the rows the
merge was meant to save -- the failure mode the wrapper's ordering exists to
prevent.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SYNC = ROOT / "scripts" / "run_corpus_sync.cmd"


def test_merge_failure_skips_export() -> None:
    text = SYNC.read_text(encoding="utf-8")

    guard = text.index('if "%MERGE_RC%"=="1"')
    export = text.index(r'"%REPO%\scripts\export_corpus_to_hf.py"')

    assert guard < export, "the merge guard must be evaluated before export"
    assert "SKIPPING export" in text[guard:export]
    assert 'set "EXPORT_RC=1"' in text[guard:export]


def test_export_is_inside_the_else_branch() -> None:
    """A bare ``if`` without ``else`` would skip export on success too."""
    text = SYNC.read_text(encoding="utf-8")
    guard = text.index('if "%MERGE_RC%"=="1"')
    tail = text[guard:]
    assert ") else (" in tail
    assert tail.index(r'"%REPO%\scripts\export_corpus_to_hf.py"') > tail.index(") else (")


def test_wrapper_pins_cwd_to_repo_before_python_steps() -> None:
    """Task Scheduler starts the wrapper with WorkingDirectory empty."""
    text = SYNC.read_text(encoding="utf-8")
    cd = text.index('cd /d "%REPO%"')
    first_python = text.index(r'"%REPO%\.venv\Scripts\python.exe"')
    assert cd < first_python
    assert "cannot change directory" in text[cd:first_python]


def test_wrapper_uses_absolute_log_dir_and_passes_it_to_title_classifier() -> None:
    text = SYNC.read_text(encoding="utf-8")
    assert 'set "LOGDIR=%DEST%\\logs"' in text
    assert 'set "LOG=%LOGDIR%\\sync.log"' in text
    assert r'>> "%DEST%\logs\sync.log"' not in text
    assert r'>> "%LOG%"' in text
    assert r'run_title_classification_batch.py" --log-dir "%LOGDIR%"' in text


def test_every_enrichment_step_exit_code_is_captured_and_checked() -> None:
    text = SYNC.read_text(encoding="utf-8")
    steps = {
        "apply_translations.py": "TRANSLATE_RC",
        "fill_description_sections.py": "SECTIONS_RC",
        "run_title_classification_batch.py": "TITLE_RC",
        "apply_classifications.py": "CLASSIFY_RC",
    }
    for script, rc_var in steps.items():
        start = text.index(f'scripts\\{script}"')
        end = text.index("if errorlevel 1 (", start)
        block = text[start:end]
        assert f"echo [run_corpus_sync] {script[:-3]} FAILED, see sync.log" in text[end : end + 400]
        assert f'set "{rc_var}=1"' in text[end : end + 400]
        assert rc_var in text  # initialized before use and included in final status
        assert f'set "{rc_var}=0"' in text
        assert block  # invocation precedes the errorlevel check


def test_wrapper_overlay_scripts_use_strict_and_final_exit_checks_all_steps() -> None:
    text = SYNC.read_text(encoding="utf-8")
    assert r'apply_translations.py" --strict' in text
    assert r'apply_classifications.py" --strict' in text
    for rc_var in (
        "PULL_RC",
        "PARITY_RC",
        "MERGE_RC",
        "TRANSLATE_RC",
        "SECTIONS_RC",
        "TITLE_RC",
        "CLASSIFY_RC",
        "SKILL_RC",
        "MATVIEW_RC",
        "EXPORT_RC",
        "MONITOR_RC",
    ):
        assert f'if "%{rc_var}%"=="1"' in text or f'if not "%{rc_var}%"=="0"' in text
    assert 'set "FINAL_RC=0"' in text
    assert "exit /b %FINAL_RC%" in text
    assert "FAILED ^(pull=%PULL_RC% parity=%PARITY_RC% merge=%MERGE_RC% translate=%TRANSLATE_RC%" in text


def test_title_classifier_log_dir_defaults_absolute_and_is_configurable() -> None:
    script = (ROOT / "scripts" / "run_title_classification_batch.py").read_text(encoding="utf-8")
    assert 'DEFAULT_LOG_DIR = Path(__file__).resolve().parents[1] / "logs"' in script
    assert '"--log-dir"' in script
    assert "configure_logging(log_dir=args.log_dir" in script
    assert 'configure_logging(log_dir="logs"' not in script
