"""Unit tests for normalization/translation_quality.py.

The module under test is deliberately pure -- no database, no NLLB, no
network -- so these tests are fast and deterministic. They pin the failure
modes the evaluation report is built on: blank output, echoed source, leaked
script, repetition loops and cut-off sentences.
"""

from __future__ import annotations

import pytest

from job_market_intel.normalization.translation_quality import (
    content_unit_count,
    echo_ratio,
    evaluate_pair,
    flag_counts,
    looks_truncated,
    non_latin_letter_ratio,
    percentile,
    repetition_ratio,
    summarize,
    summarize_by_language,
)

# ---------------------------------------------------------------------------
# Length measurement (script-aware)
# ---------------------------------------------------------------------------


def test_content_unit_count_counts_words_for_space_delimited_scripts() -> None:
    assert content_unit_count("one two three") == 3
    assert content_unit_count("ما به دنبال مهندس هستیم") == 5


def test_content_unit_count_counts_cjk_characters_individually() -> None:
    assert content_unit_count("招聘软件工程师") == 7


def test_content_unit_count_mixes_words_and_cjk_characters() -> None:
    # "Python" is one word; 工程师 is three characters.
    assert content_unit_count("Python 工程师") == 4


def test_content_unit_count_handles_empty() -> None:
    assert content_unit_count(None) == 0
    assert content_unit_count("") == 0
    assert content_unit_count("   ") == 0


# ---------------------------------------------------------------------------
# Script leakage
# ---------------------------------------------------------------------------


def test_non_latin_ratio_allows_accented_latin() -> None:
    # café / Développeur are legitimate in English output.
    assert non_latin_letter_ratio("Développeur Café") == 0.0


def test_non_latin_ratio_flags_source_script() -> None:
    assert non_latin_letter_ratio("软件工程师") == 1.0
    assert non_latin_letter_ratio("مهندس نرم‌افزار") == 1.0


def test_non_latin_ratio_handles_no_letters() -> None:
    assert non_latin_letter_ratio("12345 !!!") == 0.0
    assert non_latin_letter_ratio("") == 0.0


# ---------------------------------------------------------------------------
# Repetition loop
# ---------------------------------------------------------------------------


def test_repetition_ratio_flags_a_loop() -> None:
    looped = "we are looking for a " * 30
    assert repetition_ratio(looped) > 0.5


def test_repetition_ratio_normal_prose_is_low() -> None:
    prose = (
        "We are looking for a backend engineer to join our platform team. "
        "You will build services, review code, and partner with product."
    )
    assert repetition_ratio(prose) < 0.20


def test_repetition_ratio_short_text_is_zero() -> None:
    assert repetition_ratio("short text") == 0.0


# ---------------------------------------------------------------------------
# Echo / untranslated
# ---------------------------------------------------------------------------


def test_echo_ratio_identical_text_is_one() -> None:
    assert echo_ratio("hello world", "hello world") == 1.0


def test_echo_ratio_translated_text_is_low() -> None:
    assert echo_ratio("نحن نبحث عن مهندس", "We are looking for an engineer") < 0.50


def test_echo_ratio_handles_empty() -> None:
    assert echo_ratio("", "anything") == 0.0
    assert echo_ratio("anything", None) == 0.0


# ---------------------------------------------------------------------------
# Truncation heuristic
# ---------------------------------------------------------------------------


def test_looks_truncated_flags_a_long_unpunctuated_ending() -> None:
    cut_off = (
        "We are hiring a backend engineer who will design and build reliable services "
        "and partner with product and data teams to ship features that customers "
        "depend on every day"
    )
    assert looks_truncated(cut_off) is True


def test_looks_truncated_accepts_a_finished_sentence() -> None:
    assert looks_truncated("We are hiring a backend engineer.") is False
    assert looks_truncated("Do you want to join us?") is False


def test_looks_truncated_accepts_a_short_list_tail() -> None:
    # A bullet list legitimately ends without punctuation; its last line is short.
    assert looks_truncated("Requirements:\nPython\nSQL\nAWS") is False


def test_looks_truncated_ignores_empty() -> None:
    assert looks_truncated("") is False
    assert looks_truncated(None) is False


# ---------------------------------------------------------------------------
# Pair diagnostics
# ---------------------------------------------------------------------------


def test_evaluate_pair_flags_blank_output() -> None:
    record = evaluate_pair(job_id=1, language="fa", source="متن", hypothesis="")
    assert record.blank is True
    assert record.flags == ("blank",)
    assert record.flagged is True


def test_evaluate_pair_flags_echoed_source() -> None:
    source = "نحن نبحث عن مهندس برمجيات للعمل في فريقنا"
    record = evaluate_pair(job_id=1, language="ar", source=source, hypothesis=source)
    assert record.echoed is True
    assert "echoed" in record.flags


def test_evaluate_pair_flags_leaked_source_script() -> None:
    record = evaluate_pair(
        job_id=1,
        language="zh",
        source="招聘软件工程师",
        hypothesis="我们招聘软件工程师负责后端开发",
    )
    assert record.script_leak is True
    assert record.not_english is True


def test_evaluate_pair_clean_translation_is_not_flagged() -> None:
    record = evaluate_pair(
        job_id=1,
        language="fa",
        source="ما به دنبال مهندس نرم‌افزار با تجربه هستیم.",
        hypothesis="We are looking for an experienced software engineer to join our team.",
    )
    assert record.flags == ()
    assert record.flagged is False
    assert 0.30 <= record.length_ratio <= 2.50


def test_evaluate_pair_never_raises_on_empty_everything() -> None:
    record = evaluate_pair(job_id=1, language="unknown", source=None, hypothesis=None)
    assert record.blank is True
    assert record.length_ratio == 0.0


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def test_percentile_interpolates_and_handles_empty() -> None:
    assert percentile([0.0, 10.0], 0.5) == pytest.approx(5.0)
    assert percentile([], 0.5) == 0.0
    assert percentile([7.0], 0.9) == 7.0


def test_summarize_and_flag_counts() -> None:
    records = [
        evaluate_pair(job_id=1, language="fa", source="x" * 100, hypothesis=""),
        evaluate_pair(
            job_id=2,
            language="fa",
            source="x" * 100,
            hypothesis="A clean English sentence.",
        ),
        evaluate_pair(job_id=3, language="zh", source="软件" * 20, hypothesis="软件" * 20),
    ]

    overall = summarize(records)
    assert overall.rows == 3
    assert overall.blank_rate == pytest.approx(1 / 3)
    assert overall.flagged_rows == 2

    counts = flag_counts(records)
    assert counts["blank"] == 1
    assert counts["echoed"] == 1


def test_summarize_by_language_groups_and_sorts_by_size() -> None:
    records = [
        evaluate_pair(job_id=1, language="fa", source="x" * 100, hypothesis=""),
        evaluate_pair(
            job_id=2,
            language="fa",
            source="x" * 100,
            hypothesis="A clean English sentence.",
        ),
        evaluate_pair(
            job_id=3,
            language="zh",
            source="x" * 100,
            hypothesis="A clean English sentence.",
        ),
    ]

    by_language = summarize_by_language(records)
    assert list(by_language) == ["fa", "zh"]
    assert by_language["fa"].rows == 2
    assert by_language["fa"].blank_rate == pytest.approx(0.5)
    assert by_language["zh"].rows == 1
    assert by_language["zh"].blank_rate == 0.0
