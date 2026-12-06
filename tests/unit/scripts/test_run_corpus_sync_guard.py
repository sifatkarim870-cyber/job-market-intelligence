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
