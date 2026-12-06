"""Measure the quality of the English translations already in the corpus.

Why this exists
---------------
The translation batch has no evaluation step. "Quality is terrible" is a fair
complaint but not an actionable one: it does not say whether 2% or 40% of rows
are broken, whether the problem is truncation or loops or passthrough, or
which languages and sources are affected. This script turns that impression
into numbers and a worst-offender list.

It reads ``core.job_descriptions.description_clean`` (source) and
``description_en`` (production translation), scores each pair with
:mod:`job_market_intel.normalization.translation_quality`, and writes:

* ``report.md``    -- human-readable tables and examples;
* ``records.csv``  -- one row per sample, every metric and flag;
* ``summary.json`` -- machine-readable aggregate, for before/after diffs.

The sample is stratified by language and deterministic for a given ``--seed``
(``md5(job_id || seed)`` ordering), so two runs on an unchanged corpus compare
like for like -- which is what makes it usable as a before/after check when
chunking, decoding or the model changes.

No model, no network, no API cost: the diagnostics are pure text analysis.
That is deliberate -- the project's translation budget is zero by decision, so
the measurement has to be free and repeatable too.

Usage::

    python scripts/eval_translation.py
    python scripts/eval_translation.py --languages fa,zh,ar --per-language-cap 80
    python scripts/eval_translation.py --input-jsonl candidate.jsonl   # no DB

The JSONL input path is for scoring an overlay or a candidate model without
touching Postgres. Each line needs ``job_id``, ``language``, ``source`` and
``hypothesis``.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from sqlalchemy import bindparam, text

from job_market_intel.common.config import get_settings
from job_market_intel.common.logger import configure_logging
from job_market_intel.db.session import get_session
from job_market_intel.normalization.translation_quality import (
    ECHO_RATIO_THRESHOLD,
    MIN_TRUNCATION_TAIL_WORDS,
    MIN_TRUNCATION_WORDS,
    NON_LATIN_RATIO_THRESHOLD,
    REPETITION_RATIO_THRESHOLD,
    LanguageSummary,
    PairDiagnostics,
    evaluate_pair,
    flag_counts,
    summarize,
    summarize_by_language,
)

#: Fixed CSV column order -- keeping it stable makes spreadsheets and diffs sane.
_CSV_FIELDS = (
    "job_id",
    "language",
    "source_chars",
    "hypothesis_chars",
    "blank",
    "not_english",
    "echoed",
    "truncated",
    "script_leak",
    "repetition_loop",
    "length_ratio",
    "echo_ratio",
    "repetition_ratio",
    "non_latin_ratio",
    "flags",
)

SampledText = tuple[dict[object, str], dict[object, str]]


def _parse_languages(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [code.strip() for code in raw.split(",") if code.strip()]


def _top_languages(session, limit: int) -> list[str]:
    # The excluded codes are fixed literals, so they are inlined rather than
    # bound: ``IN :param`` needs an expanding bindparam, which is easy to get
    # subtly wrong and buys nothing for a two-value constant list.
    rows = session.execute(
        text(
            "SELECT language_code, count(*) AS rows FROM core.jobs "
            "WHERE language_code IS NOT NULL "
            "  AND language_code NOT IN ('en', 'unknown') "
            "GROUP BY 1 ORDER BY rows DESC LIMIT :limit"
        ),
        {"limit": limit},
    ).all()
    return [row.language_code for row in rows]


def _corpus_context(session) -> dict[str, list[dict[str, object]]]:
    languages = session.execute(
        text(
            "SELECT language_code, count(*) AS rows FROM core.jobs "
            "WHERE language_code IS NOT NULL GROUP BY 1 ORDER BY rows DESC"
        )
    ).all()
    provenance = session.execute(
        text("SELECT translated_by, count(*) AS rows FROM core.jobs GROUP BY 1 ORDER BY rows DESC")
    ).all()
    return {
        "languages": [{"language": row.language_code, "rows": row.rows} for row in languages],
        "provenance": [
            {"translated_by": row.translated_by, "rows": row.rows} for row in provenance
        ],
    }


def _sample_from_database(
    session,
    languages: list[str],
    *,
    per_language_cap: int,
    min_chars: int,
    seed: str,
) -> tuple[list[PairDiagnostics], SampledText]:
    """Samples descriptions and scores them; also returns the sampled text.

    The text is returned alongside the diagnostics so the report can quote
    examples without a second (and potentially non-deterministic) query.

    One query partitions the candidate rows by language and keeps the
    ``cap`` lowest-hash rows per language. Running one query per language
    re-scans and re-joins the whole corpus each time, which made the first
    version of this harness take minutes; the window function pays that cost
    once and keeps the sample equally deterministic.
    """
    statement = text(
        "WITH candidates AS ("
        "  SELECT j.job_id, j.language_code, jd.description_clean, jd.description_en,"
        "         row_number() OVER ("
        "           PARTITION BY j.language_code"
        "           ORDER BY md5(j.job_id::text || :seed)"
        "         ) AS rn"
        "  FROM core.jobs j"
        "  JOIN core.job_descriptions jd ON jd.job_id = j.job_id"
        "  WHERE j.language_code IN :languages"
        "    AND jd.description_en IS NOT NULL"
        "    AND jd.description_clean IS NOT NULL"
        "    AND length(jd.description_clean) >= :min_chars"
        ")"
        " SELECT job_id, language_code, description_clean, description_en"
        " FROM candidates WHERE rn <= :cap"
        " ORDER BY language_code, rn"
    ).bindparams(bindparam("languages", expanding=True))
    rows = session.execute(
        statement,
        {
            "languages": languages,
            "min_chars": min_chars,
            "seed": seed,
            "cap": per_language_cap,
        },
    ).all()

    records: list[PairDiagnostics] = []
    sources: dict[object, str] = {}
    hypotheses: dict[object, str] = {}
    for row in rows:
        records.append(
            evaluate_pair(
                job_id=row.job_id,
                language=row.language_code,
                source=row.description_clean,
                hypothesis=row.description_en,
            )
        )
        sources[row.job_id] = row.description_clean or ""
        hypotheses[row.job_id] = row.description_en or ""

    sampled = Counter(row.language_code for row in rows)
    for language in languages:
        logger.info("Sampled {} rows for {!r}.", sampled.get(language, 0), language)
    return records, (sources, hypotheses)


def _load_jsonl(path: Path) -> tuple[list[PairDiagnostics], SampledText]:
    records: list[PairDiagnostics] = []
    sources: dict[object, str] = {}
    hypotheses: dict[object, str] = {}
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        payload = json.loads(line)
        job_id = payload.get("job_id", f"line-{line_number}")
        source = payload.get("source") or ""
        hypothesis = payload.get("hypothesis") or ""
        records.append(
            evaluate_pair(
                job_id=job_id,
                language=str(payload.get("language", "unknown")),
                source=source,
                hypothesis=hypothesis,
            )
        )
        sources[job_id] = source
        hypotheses[job_id] = hypothesis
    logger.info("Loaded {} records from {}.", len(records), path)
    return records, (sources, hypotheses)


def _md_cell(value: object, limit: int = 150) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text.replace("|", "\\|")


def _summary_table(summaries: list[LanguageSummary]) -> list[str]:
    lines = [
        "| Language | Rows | Flagged | Blank | Not English | Echoed | Truncated "
        "| Script leak | Repeat loop | Median len ratio |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for summary in summaries:
        lines.append(
            f"| {summary.language} | {summary.rows} | {summary.flagged_rate:.1%} "
            f"| {summary.blank_rate:.1%} | {summary.not_english_rate:.1%} "
            f"| {summary.echo_rate:.1%} | {summary.truncated_rate:.1%} "
            f"| {summary.script_leak_rate:.1%} | {summary.repetition_loop_rate:.1%} "
            f"| {summary.median_length_ratio:.2f} |"
        )
    return lines


def _severity(record: PairDiagnostics) -> tuple[float, float, float, float]:
    return (
        float(len(record.flags)),
        record.repetition_ratio,
        record.non_latin_ratio,
        1.0 - record.length_ratio,
    )


def _build_report(
    *,
    records: list[PairDiagnostics],
    overall: LanguageSummary,
    by_language: dict[str, LanguageSummary],
    counts: dict[str, int],
    run_meta: dict[str, object],
    context: dict[str, list[dict[str, object]]] | None,
    worst: int,
) -> str:
    lines = [
        "# Translation quality report",
        "",
        f"- Generated: {run_meta['generated_at']}",
        f"- Sample: {overall.rows} descriptions across {len(by_language)} languages",
        f"- Sampling seed: `{run_meta['seed']}`",
        f"- Per-language cap: {run_meta['per_language_cap']}",
        f"- Minimum source length: {run_meta['min_chars']} characters",
        f"- Flagged rows: {overall.flagged_rows}/{overall.rows} ({overall.flagged_rate:.1%})",
        "",
        "## What the flags mean",
        "",
        "| Flag | Threshold | Catches |",
        "|---|---|---|",
        "| blank | output is empty | the batch wrote nothing |",
        "| not_english | >50% non-ASCII letters | echoed source / wrong language |",
        f"| echoed | similarity ≥ {ECHO_RATIO_THRESHOLD:.2f} | source returned untranslated |",
        f"| truncated | long trailing line, no terminal punctuation "
        f"(≥{MIN_TRUNCATION_TAIL_WORDS} words, or ≥{MIN_TRUNCATION_WORDS} in one paragraph) "
        f"| cut off at the token cap |",
        f"| script_leak | ≥{NON_LATIN_RATIO_THRESHOLD:.0%} non-Latin letters "
        f"| source script left in English |",
        f"| repetition_loop | one 5-gram is ≥{REPETITION_RATIO_THRESHOLD:.0%} of tokens "
        f"| NLLB loop collapse |",
        "",
        "`length_ratio` is hypothesis units ÷ source units (CJK characters count "
        "individually, other scripts count words). It is reported, not flagged: "
        "the expected ratio depends on the source script.",
        "",
        "## Overall",
        "",
        *_summary_table([overall]),
        "",
        "## By language",
        "",
        *_summary_table(list(by_language.values())),
        "",
        "## Failure modes",
        "",
        "| Failure mode | Rows | Share |",
        "|---|---:|---:|",
    ]
    for name, count in counts.items():
        share = count / overall.rows if overall.rows else 0.0
        lines.append(f"| {name} | {count} | {share:.1%} |")
    if not counts:
        lines.append("| (none) | 0 | 0.0% |")

    lines.extend(["", f"## Worst {worst} offenders", ""])
    offenders = sorted(records, key=_severity, reverse=True)
    offenders = [record for record in offenders if record.flagged][:worst]
    if not offenders:
        lines.append("No flagged rows in this sample.")
    else:
        sources, hypotheses = run_meta["text"]
        lines.extend(
            [
                "| # | job_id | lang | flags | len ratio | repeat | source (truncated) "
                "| translation (truncated) |",
                "|---:|---|---|---|---:|---:|---|---|",
            ]
        )
        for index, record in enumerate(offenders, start=1):
            lines.append(
                f"| {index} | {record.job_id} | {record.language} "
                f"| {', '.join(record.flags)} | {record.length_ratio:.2f} "
                f"| {record.repetition_ratio:.2f} | "
                f"{_md_cell(sources.get(record.job_id, ''), 120)} | "
                f"{_md_cell(hypotheses.get(record.job_id, ''), 160)} |"
            )

    if context:
        lines.extend(["", "## Corpus context", "", "### Language distribution", ""])
        lines.extend(["| Language | Rows |", "|---|---:|"])
        for row in context["languages"]:
            lines.append(f"| {row['language']} | {row['rows']} |")
        lines.extend(["", "### Translation provenance (`translated_by`)", ""])
        lines.extend(["| Provenance | Rows |", "|---|---:|"])
        for row in context["provenance"]:
            label = row["translated_by"] if row["translated_by"] is not None else "(NULL)"
            lines.append(f"| {label} | {row['rows']} |")

    lines.extend(
        [
            "",
            "## Reading this report",
            "",
            "- These are reference-free failure diagnostics, not a COMET/BLEU "
            "score. They answer \"is it broken, and how?\", which is what a "
            "before/after comparison needs.",
            "- Compare two runs by diffing `summary.json`; the sample is stable "
            "for the same seed and corpus.",
            "- A high `truncated` rate points at chunking and `max_new_tokens`; "
            "a high `repetition_loop` rate points at greedy decoding; a high "
            "`not_english`/`script_leak` rate points at language detection or "
            "the source-language token.",
            "",
        ]
    )
    return "\n".join(lines)


def _write_csv(path: Path, records: list[PairDiagnostics]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_CSV_FIELDS)
        writer.writeheader()
        for record in records:
            writer.writerow(record.as_row())


def _write_json(
    path: Path,
    *,
    overall: LanguageSummary,
    by_language: dict[str, LanguageSummary],
    counts: dict[str, int],
    run_meta: dict[str, object],
) -> None:
    run = {key: value for key, value in run_meta.items() if key != "text"}
    payload = {
        "run": run,
        "overall": overall.__dict__,
        "by_language": {name: summary.__dict__ for name, summary in by_language.items()},
        "failure_modes": counts,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _print_summary(overall: LanguageSummary, counts: dict[str, int], out_dir: Path) -> None:
    print()
    print("=" * 72)
    print("TRANSLATION QUALITY — SAMPLE")
    print("=" * 72)
    print(f"Rows evaluated:      {overall.rows}")
    print(f"Flagged:             {overall.flagged_rows} ({overall.flagged_rate:.1%})")
    print(f"Blank:               {overall.blank_rate:.1%}")
    print(f"Not English:         {overall.not_english_rate:.1%}")
    print(f"Echoed source:       {overall.echo_rate:.1%}")
    print(f"Truncated:           {overall.truncated_rate:.1%}")
    print(f"Script leak:         {overall.script_leak_rate:.1%}")
    print(f"Repetition loop:     {overall.repetition_loop_rate:.1%}")
    print(f"Median length ratio: {overall.median_length_ratio:.2f}")
    if counts:
        print(f"Failure modes:       {counts}")
    print(f"Report directory:    {out_dir}")
    print("=" * 72)


def main() -> int:
    parser = argparse.ArgumentParser(description="Reference-free translation quality report")
    parser.add_argument(
        "--languages",
        default=None,
        help="Comma-separated language codes (default: top languages by row count).",
    )
    parser.add_argument(
        "--top-languages",
        type=int,
        default=10,
        help="How many languages to sample when --languages is omitted (default: 10).",
    )
    parser.add_argument(
        "--per-language-cap",
        type=int,
        default=40,
        help="Maximum descriptions sampled per language (default: 40).",
    )
    parser.add_argument(
        "--min-chars",
        type=int,
        default=200,
        help="Skip descriptions shorter than this many source characters (default: 200).",
    )
    parser.add_argument(
        "--seed",
        default="2026-11-08",
        help="Deterministic sampling seed (default: 2026-11-08).",
    )
    parser.add_argument(
        "--worst",
        type=int,
        default=15,
        help="How many worst offenders to show in the report (default: 15).",
    )
    parser.add_argument(
        "--out-dir",
        default="reports/translation_eval",
        help="Base output directory; a timestamped subdirectory is created "
        "(default: reports/translation_eval).",
    )
    parser.add_argument(
        "--input-jsonl",
        default=None,
        help="Score this JSONL instead of the database. "
        "Fields: job_id, language, source, hypothesis.",
    )
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(log_dir="logs", console_level=settings.log_level, file_level="DEBUG")

    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    out_dir = Path(args.out_dir) / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)

    context: dict[str, list[dict[str, object]]] | None = None
    if args.input_jsonl:
        records, sampled_text = _load_jsonl(Path(args.input_jsonl))
        languages: list[str] = sorted({record.language for record in records})
    else:
        with get_session() as session:
            languages = _parse_languages(args.languages) or _top_languages(
                session, args.top_languages
            )
            context = _corpus_context(session)
            records, sampled_text = _sample_from_database(
                session,
                languages,
                per_language_cap=args.per_language_cap,
                min_chars=args.min_chars,
                seed=args.seed,
            )

    overall = summarize(records)
    by_language = summarize_by_language(records)
    counts = flag_counts(records)

    run_meta: dict[str, object] = {
        "generated_at": generated_at,
        "seed": args.seed,
        "languages": languages,
        "per_language_cap": args.per_language_cap,
        "min_chars": args.min_chars,
        "input_jsonl": args.input_jsonl,
        "text": sampled_text,
    }

    _write_csv(out_dir / "records.csv", records)
    _write_json(
        out_dir / "summary.json",
        overall=overall,
        by_language=by_language,
        counts=counts,
        run_meta=run_meta,
    )
    (out_dir / "report.md").write_text(
        _build_report(
            records=records,
            overall=overall,
            by_language=by_language,
            counts=counts,
            run_meta=run_meta,
            context=context,
            worst=args.worst,
        ),
        encoding="utf-8",
    )

    _print_summary(overall, counts, out_dir)
    logger.info("Wrote report, CSV and summary JSON to {}.", out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())