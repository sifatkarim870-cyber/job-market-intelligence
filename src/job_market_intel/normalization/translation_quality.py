"""Reference-free quality diagnostics for machine-translated job descriptions.

Why this exists
---------------
``normalization/translation.py`` and the Kaggle worker write ``job_title_en``
and ``description_en`` and nothing has ever measured the result. "There are no
references" is the usual excuse for skipping evaluation, but the symptoms that
make an operator say *the translation quality is terrible* are all detectable
without a gold translation:

* output that is empty or whitespace only;
* the source echoed back untranslated;
* a sentence cut mid-word because the chunker sliced at an arbitrary
  character offset (the production worker does exactly this);
* a phrase looped to the token cap;
* source-script characters left inside an "English" field.

This module detects those failure modes directly. It is pure: no database, no
model, no network, no new dependency. That keeps it reproducible, fast enough
to score the whole corpus, and testable in a unit test. It is not a substitute
for COMET/chrF against a human reference; it is the measurement that makes a
real reference set worth building (see ``scripts/eval_translation.py``).

What each metric catches
------------------------
``blank``
    The batch wrote ``""``. Nothing downstream can use the row.
``not_english``
    Reuses the batch's own gate (``looks_like_non_english_output``): more
    than half the letters are non-ASCII, i.e. NLLB echoed the source or
    emitted the wrong language.
``echoed``
    Source and hypothesis are near-identical by character similarity --
    the untranslated-text failure in a different shape.
``truncated``
    The text ends on a long, unpunctuated line. NLLB hitting
    ``max_new_tokens`` mid-sentence looks like this; a genuine bullet list
    ends on a short line and is not flagged.
``script_leak``
    Non-Latin letters remain in an output that is supposed to be English.
    Unlike ``not_english`` this is Unicode-name based, so it flags Chinese
    or Arabic remnants but allows legitimate ``café``/``São``.
``repetition_loop``
    A single stored n-gram occupies a large share of the text -- the
    "we are looking for a we are looking for a ..." collapse.

``length_ratio`` is reported but is not a flag: it depends on the source
script (CJK packs far more meaning per character than Persian), so a single
threshold would be wrong. It is useful for reading a report, not for gating.

Threshold policy
----------------
Thresholds are deliberately conservative: a false positive costs a glance at
one sample, while a false negative hides a real defect. They are module
constants so a report can state them and a later eval can override them.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from statistics import median

from job_market_intel.normalization.translation import looks_like_non_english_output

#: Similarity at/above this is treated as "the source came back unchanged".
#: Real translations of a non-Latin source score far below it; a passthrough
#: scores 1.0.
ECHO_RATIO_THRESHOLD = 0.65

#: Share of tokens occupied by one repeated 5-gram at/above which the output
#: is a loop. Ordinary prose virtually never repeats a 5-gram more than twice.
REPETITION_RATIO_THRESHOLD = 0.20

#: Share of non-Latin letters at/above which an "English" field is leaking
#: source script. A few accented Latin letters never trip this.
NON_LATIN_RATIO_THRESHOLD = 0.15

#: A trailing line with at least this many words and no terminal punctuation
#: is treated as a cut-off sentence rather than a list item.
MIN_TRUNCATION_TAIL_WORDS = 12

#: Whole-output fallback for single-paragraph text.
MIN_TRUNCATION_WORDS = 25

#: ``SequenceMatcher.ratio`` is quadratic; long descriptions are compared on
#: their first N characters, which is ample to tell a passthrough from a
#: translation (a passthrough is near-identical from the first sentence).
MAX_ECHO_COMPARE_CHARS = 1500

#: Characters that mean a sentence, question, exclamation or list item was
#: allowed to finish. Includes CJK and Arabic/Persian punctuation because the
#: *hypothesis* can occasionally retain it.
_TERMINAL_CHARS = frozenset(".!?\"')]}»…:;،。！？؟")

#: Ranges where one character carries roughly one word of meaning, so they are
#: counted individually instead of being split on spaces.
_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3040, 0x30FF),  # Hiragana + Katakana
    (0x3400, 0x4DBF),  # CJK Unified Ideographs Extension A
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0xAC00, 0xD7AF),  # Hangul Syllables
    (0xF900, 0xFAFF),  # CJK Compatibility Ideographs
)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

#: Compiled matcher for the CJK ranges, built from :data:`_CJK_RANGES` so the
#: two can never drift. ``subn`` replaces each CJK character with a space and
#: returns the replacement count in one C-level pass; the previous per-character
#: Python loop was the dominant cost when scoring the whole corpus.
_CJK_RE = re.compile(
    "[" + "".join(f"\\U{low:08x}-\\U{high:08x}" for low, high in _CJK_RANGES) + "]"
)


def content_unit_count(text: str | None) -> int:
    """Approximate meaning-bearing units: CJK characters plus words.

    Persian, Arabic, Cyrillic and Latin text is space-delimited, so a word is
    one unit. CJK text is not, so each character is one unit. This gives a
    length ratio that is comparable across source scripts instead of rewarding
    or punishing Chinese for using fewer characters.

    Args:
        text: Any text; ``None`` is treated as empty.

    Returns:
        A non-negative unit count.
    """
    if not text:
        return 0
    without_cjk, cjk = _CJK_RE.subn(" ", text)
    return cjk + len(without_cjk.split())


@lru_cache(maxsize=8192)
def _unicode_name(character: str) -> str:
    """``unicodedata.name`` cached per character.

    The alphabet of a corpus is tiny compared with its size, so the lookup is
    paid once per distinct letter instead of once per letter occurrence.
    """
    return unicodedata.name(character, "")


def non_latin_letter_ratio(text: str | None) -> float:
    """Fraction of letters whose Unicode name is not ``LATIN ...``.

    Unicode names distinguish ``LATIN SMALL LETTER E WITH ACUTE`` (legitimate
    in English output: *café*, *São*) from ``CJK UNIFIED IDEOGRAPH`` or
    ``ARABIC LETTER`` (source text that was not translated).

    Returns:
        A ratio in ``[0, 1]``; ``0.0`` when there are no letters.
    """
    letters = [character for character in (text or "") if character.isalpha()]
    if not letters:
        return 0.0
    non_latin = sum(
        1 for character in letters if not _unicode_name(character).startswith("LATIN")
    )
    return non_latin / len(letters)


def repetition_ratio(text: str | None, n: int = 5) -> float:
    """Share of the token stream occupied by its most repeated ``n``-gram.

    A loop such as ``"we are looking for a " * 30`` scores near ``1.0``;
    ordinary prose scores near ``0.0`` because exact 5-gram repeats are rare.

    Args:
        text: Hypothesis text.
        n: n-gram size. Five is long enough to ignore common phrases.

    Returns:
        A ratio in ``[0, 1]``.
    """
    tokens = _TOKEN_RE.findall((text or "").lower())
    if len(tokens) < n * 2:
        return 0.0
    grams = Counter(tuple(tokens[index : index + n]) for index in range(len(tokens) - n + 1))
    top_count = max(grams.values())
    if top_count < 2:
        return 0.0
    return min(1.0, top_count * n / len(tokens))


def echo_ratio(source: str | None, hypothesis: str | None) -> float:
    """Character-level similarity between source and hypothesis.

    A passthrough (the untranslated echo failure) scores ``1.0``; a genuine
    translation into another language scores low. The comparison is capped at
    :data:`MAX_ECHO_COMPARE_CHARS` because ``SequenceMatcher.ratio`` is
    quadratic.

    Returns:
        The exact ratio when the pair could plausibly be an echo. Otherwise a
        cheap upper bound that is provably below :data:`ECHO_RATIO_THRESHOLD`
        -- a low value here is a verdict, not an approximation, because the
        bound can only overstate similarity.
    """
    left = (source or "")[:MAX_ECHO_COMPARE_CHARS]
    right = (hypothesis or "")[:MAX_ECHO_COMPARE_CHARS]
    if not left or not right:
        return 0.0
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    # real_quick_ratio is O(1) and quick_ratio is O(n); both are upper bounds
    # on ratio(). Cross-script pairs fail them immediately, which is what
    # keeps a corpus-wide run from paying the quadratic cost per row.
    upper_bound = matcher.real_quick_ratio()
    if upper_bound < ECHO_RATIO_THRESHOLD:
        return upper_bound
    upper_bound = matcher.quick_ratio()
    if upper_bound < ECHO_RATIO_THRESHOLD:
        return upper_bound
    return matcher.ratio()


def looks_truncated(hypothesis: str | None) -> bool:
    """True when the output appears to stop mid-sentence.

    A finished sentence ends in terminal punctuation. A bullet list also ends
    without punctuation, but its final line is short ("Python", "AWS"), so the
    long-tail rule separates the two cases without needing the model's token
    cap.
    """
    text = (hypothesis or "").strip()
    if not text:
        return False
    if text[-1] in _TERMINAL_CHARS:
        return False
    last_line = text.splitlines()[-1].strip()
    if len(last_line.split()) >= MIN_TRUNCATION_TAIL_WORDS:
        return True
    return "\n" not in text and len(text.split()) >= MIN_TRUNCATION_WORDS


@dataclass(frozen=True)
class PairDiagnostics:
    """Diagnostics for one (source, hypothesis) pair."""

    job_id: int | str
    language: str
    source_chars: int
    hypothesis_chars: int
    blank: bool
    not_english: bool
    echoed: bool
    truncated: bool
    script_leak: bool
    repetition_loop: bool
    length_ratio: float
    echo_ratio: float
    repetition_ratio: float
    non_latin_ratio: float

    @property
    def flags(self) -> tuple[str, ...]:
        """Names of the failure modes this pair exhibits."""
        active = (
            ("blank", self.blank),
            ("not_english", self.not_english),
            ("echoed", self.echoed),
            ("truncated", self.truncated),
            ("script_leak", self.script_leak),
            ("repetition_loop", self.repetition_loop),
        )
        return tuple(name for name, is_set in active if is_set)

    @property
    def flagged(self) -> bool:
        return bool(self.flags)

    def as_row(self) -> dict[str, object]:
        """Flat mapping for CSV output."""
        return {
            "job_id": self.job_id,
            "language": self.language,
            "source_chars": self.source_chars,
            "hypothesis_chars": self.hypothesis_chars,
            "blank": self.blank,
            "not_english": self.not_english,
            "echoed": self.echoed,
            "truncated": self.truncated,
            "script_leak": self.script_leak,
            "repetition_loop": self.repetition_loop,
            "length_ratio": round(self.length_ratio, 4),
            "echo_ratio": round(self.echo_ratio, 4),
            "repetition_ratio": round(self.repetition_ratio, 4),
            "non_latin_ratio": round(self.non_latin_ratio, 4),
            "flags": "|".join(self.flags),
        }


def evaluate_pair(
    *,
    job_id: int | str,
    language: str,
    source: str | None,
    hypothesis: str | None,
) -> PairDiagnostics:
    """Computes every diagnostic for one translation.

    Args:
        job_id: Row identity, carried through for the worst-offender report.
        language: Source language code as recorded in ``language_code``.
        source: Original-language description (``description_clean``).
        hypothesis: English translation (``description_en``).

    Returns:
        A frozen :class:`PairDiagnostics`. Never raises on empty input.
    """
    source_text = source or ""
    hypothesis_text = hypothesis or ""
    source_units = content_unit_count(source_text)
    hypothesis_units = content_unit_count(hypothesis_text)
    echo_score = echo_ratio(source_text, hypothesis_text)
    repetition_score = repetition_ratio(hypothesis_text)
    non_latin_score = non_latin_letter_ratio(hypothesis_text)
    return PairDiagnostics(
        job_id=job_id,
        language=language,
        source_chars=len(source_text),
        hypothesis_chars=len(hypothesis_text),
        blank=not hypothesis_text.strip(),
        not_english=looks_like_non_english_output(hypothesis_text),
        echoed=echo_score >= ECHO_RATIO_THRESHOLD,
        truncated=looks_truncated(hypothesis_text),
        script_leak=non_latin_score >= NON_LATIN_RATIO_THRESHOLD,
        repetition_loop=repetition_score >= REPETITION_RATIO_THRESHOLD,
        length_ratio=(hypothesis_units / source_units) if source_units else 0.0,
        echo_ratio=echo_score,
        repetition_ratio=repetition_score,
        non_latin_ratio=non_latin_score,
    )


def _rate(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def percentile(values: Sequence[float], quantile: float) -> float:
    """Linear-interpolated percentile without pulling in numpy.

    Args:
        values: Numeric sample.
        quantile: Position in ``[0, 1]``.

    Returns:
        The interpolated value, or ``0.0`` for an empty sample.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * min(max(quantile, 0.0), 1.0)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


@dataclass(frozen=True)
class LanguageSummary:
    """Aggregated rates for one language (or the whole sample)."""

    language: str
    rows: int
    flagged_rows: int
    blank_rate: float
    not_english_rate: float
    echo_rate: float
    truncated_rate: float
    script_leak_rate: float
    repetition_loop_rate: float
    median_length_ratio: float
    p10_length_ratio: float
    p90_length_ratio: float
    median_repetition_ratio: float

    @property
    def flagged_rate(self) -> float:
        return _rate(self.flagged_rows, self.rows)


def summarize(records: Sequence[PairDiagnostics], language: str = "ALL") -> LanguageSummary:
    """Aggregates a set of diagnostics into rates and length percentiles."""
    rows = len(records)
    length_ratios = [record.length_ratio for record in records]
    repetition_ratios = [record.repetition_ratio for record in records]
    return LanguageSummary(
        language=language,
        rows=rows,
        flagged_rows=sum(1 for record in records if record.flagged),
        blank_rate=_rate(sum(record.blank for record in records), rows),
        not_english_rate=_rate(sum(record.not_english for record in records), rows),
        echo_rate=_rate(sum(record.echoed for record in records), rows),
        truncated_rate=_rate(sum(record.truncated for record in records), rows),
        script_leak_rate=_rate(sum(record.script_leak for record in records), rows),
        repetition_loop_rate=_rate(sum(record.repetition_loop for record in records), rows),
        median_length_ratio=median(length_ratios) if length_ratios else 0.0,
        p10_length_ratio=percentile(length_ratios, 0.10),
        p90_length_ratio=percentile(length_ratios, 0.90),
        median_repetition_ratio=median(repetition_ratios) if repetition_ratios else 0.0,
    )


def summarize_by_language(
    records: Sequence[PairDiagnostics],
) -> dict[str, LanguageSummary]:
    """Groups records by language and summarizes each group, largest first."""
    groups: dict[str, list[PairDiagnostics]] = {}
    for record in records:
        groups.setdefault(record.language or "unknown", []).append(record)
    summaries = {
        language: summarize(group, language=language) for language, group in groups.items()
    }
    return dict(sorted(summaries.items(), key=lambda item: item[1].rows, reverse=True))


def flag_counts(records: Sequence[PairDiagnostics]) -> dict[str, int]:
    """How many records exhibit each failure mode."""
    counts: Counter[str] = Counter()
    for record in records:
        counts.update(record.flags)
    return dict(sorted(counts.items(), key=lambda item: item[1], reverse=True))
