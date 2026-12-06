"""Defect-targeted selection must be relative to each language's own baseline.

The whole point of ``scripts/build_defect_requests.py`` is to avoid queuing the
whole corpus. Two mistakes would be costly:

1. **A global length threshold.** Chinese packs more meaning per character
   (median ratio ~0.39) than Persian (~0.96), so a single absolute cutoff would
   flag nearly every Chinese row. Truncation is therefore judged against the
   language's median, and these tests pin that.
2. **Queuing clean rows or missing hard defects.** Blank/echoed/not-English/
   script-leak/repetition-loop are unconditional; a clean row must never be
   selected.

The module is loaded by path (it is a script, not a package module) exactly the
way the Kaggle patcher tests do.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "build_defect_requests.py"


@pytest.fixture(scope="module")
def builder():
    spec = importlib.util.spec_from_file_location("build_defect_requests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(
    *,
    language: str = "fa",
    source_code: str = "src",
    source_job_id: str = "1",
    source_chars: int = 1000,
    length_ratio: float = 0.9,
    truncated: bool = False,
    blank: bool = False,
    not_english: bool = False,
    echoed: bool = False,
    script_leak: bool = False,
    repetition_loop: bool = False,
    repetition_ratio: float = 0.0,
    non_latin_ratio: float = 0.0,
) -> dict:
    return {
        "source_code": source_code,
        "source_job_id": source_job_id,
        "language": language,
        "blank": blank,
        "not_english": not_english,
        "echoed": echoed,
        "truncated": truncated,
        "script_leak": script_leak,
        "repetition_loop": repetition_loop,
        "length_ratio": length_ratio,
        "repetition_ratio": repetition_ratio,
        "non_latin_ratio": non_latin_ratio,
        "echo_ratio": 0.0,
        "source_chars": source_chars,
        "hypothesis_chars": int(source_chars * length_ratio),
    }


def _to_columns(rows: list[dict]) -> dict[str, list]:
    return {name: [row[name] for row in rows] for name in rows[0]}


def test_language_medians_ignore_truncated_rows(builder) -> None:
    rows = _to_columns(
        [
            _row(language="zh", length_ratio=0.40),
            _row(language="zh", length_ratio=0.38),
            _row(language="zh", length_ratio=0.42),
            _row(language="zh", length_ratio=0.05, truncated=True),
        ]
    )
    medians = builder._language_medians(rows)
    # Median of the three non-truncated rows (0.40), not of all four (0.39).
    assert medians["zh"] == pytest.approx(0.40)


def test_truncation_is_relative_to_language_median(builder) -> None:
    rows = _to_columns(
        [
            # zh baseline ~0.40: 0.08 is a real cut, 0.37 is ordinary output.
            _row(language="zh", source_job_id="cut", length_ratio=0.08, truncated=True),
            _row(language="zh", source_job_id="fine", length_ratio=0.37, truncated=True),
            _row(language="zh", source_job_id="normal", length_ratio=0.40),
            _row(language="zh", source_job_id="normal2", length_ratio=0.41),
        ]
    )
    keys, counts, _, _, _ = builder.select(
        rows,
        truncation_factor=0.55,
        languages=None,
        excluded={"en"},
        min_source_chars=0,
    )
    selected = {source_job_id for _, source_job_id in keys}
    assert selected == {"cut"}
    assert counts["truncated"] == 1


def test_hard_defects_are_always_selected(builder) -> None:
    rows = _to_columns(
        [
            _row(source_job_id="blank", blank=True, length_ratio=0.0),
            _row(source_job_id="echo", echoed=True),
            _row(source_job_id="lang", not_english=True),
            _row(source_job_id="leak", script_leak=True),
            _row(source_job_id="loop", repetition_loop=True, repetition_ratio=0.6),
            _row(source_job_id="clean"),
        ]
    )
    keys, counts, _, _, _ = builder.select(
        rows,
        truncation_factor=0.55,
        languages=None,
        excluded={"en"},
        min_source_chars=0,
    )
    selected = {source_job_id for _, source_job_id in keys}
    assert selected == {"blank", "echo", "lang", "leak", "loop"}
    assert "clean" not in selected


def test_hard_defects_rank_before_truncation(builder) -> None:
    rows = _to_columns(
        [
            _row(language="fa", source_job_id="trunc", length_ratio=0.01, truncated=True),
            _row(language="fa", source_job_id="loop", repetition_loop=True, repetition_ratio=0.9),
            _row(language="fa", source_job_id="normal", length_ratio=0.95),
            _row(language="fa", source_job_id="normal2", length_ratio=0.96),
        ]
    )
    keys, _, _, _, _ = builder.select(
        rows,
        truncation_factor=0.55,
        languages=None,
        excluded={"en"},
        min_source_chars=0,
    )
    # The loop is a hard defect; the truncation is only corroborated.
    assert [source_job_id for _, source_job_id in keys] == ["loop", "trunc"]


def test_english_is_never_selected(builder) -> None:
    rows = _to_columns(
        [
            _row(language="en", source_job_id="en-blank", blank=True),
            _row(language="fa", source_job_id="fa-blank", blank=True),
        ]
    )
    keys, _, _, _, _ = builder.select(
        rows,
        truncation_factor=0.55,
        languages=None,
        excluded={"en"},
        min_source_chars=0,
    )
    assert {source_job_id for _, source_job_id in keys} == {"fa-blank"}


def test_min_source_chars_is_respected(builder) -> None:
    rows = _to_columns(
        [
            _row(source_job_id="short", blank=True, source_chars=10),
            _row(source_job_id="long", blank=True, source_chars=500),
        ]
    )
    keys, _, _, _, _ = builder.select(
        rows,
        truncation_factor=0.55,
        languages=None,
        excluded={"en"},
        min_source_chars=100,
    )
    assert {source_job_id for _, source_job_id in keys} == {"long"}
