"""Build a *defect-targeted* re-translation request list.

Why this exists
---------------
``scripts/build_retranslate_requests.py`` can queue every non-English key or the
flagged rows of a small eval sample. Both are too blunt for the GPU budget:
the full non-English backfill is ~130k keys, roughly 90-110 GPU-hours, and most
of those rows are fine. This script narrows the queue to the rows that are
actually broken, using the pure reference-free diagnostics in
``job_market_intel.normalization.translation_quality`` -- no model, no network,
no API cost.

Two passes (so the expensive scan is paid once)
-----------------------------------------------
1. **Staging** streams every translated non-English row, scores it, and writes
   the per-row diagnostics to a local parquet. This is the ~40 minute pass; it
   is deterministic and reusable (``--reuse-staging``).
2. **Selection** reads that parquet and applies the thresholds. It is instant,
   so the policy can be tuned without rescanning the corpus.

What counts as a defect
-----------------------
* ``blank`` / ``echoed`` / ``not_english`` / ``script_leak`` -- the hard
  failures: nothing was written, the source came back, or source script is left
  in an "English" field.
* ``repetition_loop`` -- NLLB collapsed into a repeated n-gram. No false
  positives to speak of: ordinary prose never repeats a 5-gram that often.
* ``truncated`` **and** a very low length ratio -- a genuine cut at the token
  cap. ``looks_truncated`` alone over-flags unpunctuated but complete NLLB
  output (bullet lists, single long paragraphs), so the length ratio is
  required as corroboration.

The length ratio is **script-dependent**: Chinese packs more meaning per
character, so a correct zh translation sits near 0.39 while Persian sits near
0.96. A single absolute threshold would flag nearly every Chinese row. The
selection therefore compares each row against its own language's median length
ratio and only trusts ``truncated`` below ``--truncation-factor`` (default
0.55) of that median.

The result is written as the same two-column parquet the kernel already reads
(``requests/retranslate.parquet`` in the overlay repo). Identity is
``(source_code, source_job_id)``, never ``job_id``. Free and local by default;
nothing leaves the machine until ``--upload``. Rows are written worst-first so
that a capped queue still spends the first GPU-hours on the worst offenders.

Usage::

    python scripts/build_defect_requests.py                       # scan + dry run
    python scripts/build_defect_requests.py --reuse-staging       # reselect only
    python scripts/build_defect_requests.py --truncation-factor 0.5
    python scripts/build_defect_requests.py --limit 15000 --upload
"""

from __future__ import annotations

import argparse
import pathlib
import time
from collections import Counter
from statistics import median

from loguru import logger
from sqlalchemy import text

from job_market_intel.common.logger import configure_logging
from job_market_intel.corpus.shard_export import CorpusSettings, resolve_token
from job_market_intel.db.session import get_session
from job_market_intel.normalization.translation_quality import evaluate_pair

#: Overlay repo that holds translations.parquet and requests/.
OVERLAY_REPO_ID = "Shifat2110724169/job-market-intel-translations"

#: Path inside the overlay repo that the kernel reads.
RETRANSLATE_FILE = "requests/retranslate.parquet"

#: Default local outputs.
DEFAULT_STAGING = pathlib.Path("build/retranslate/defect_staging.parquet")
DEFAULT_OUT = pathlib.Path("build/retranslate/defects.parquet")

#: Defect flags that are always a redo, no corroboration needed.
HARD_DEFECTS = ("blank", "echoed", "not_english", "script_leak", "repetition_loop")

#: A ``truncated`` flag is only trusted below this fraction of the language's
#: median length ratio. Complete output sits near the median by construction.
DEFAULT_TRUNCATION_FACTOR = 0.55

#: Staging columns: the numeric/bool diagnostics needed to reselect cheaply.
_STAGING_FIELDS = (
    "source_code",
    "source_job_id",
    "language",
    "blank",
    "not_english",
    "echoed",
    "truncated",
    "script_leak",
    "repetition_loop",
    "length_ratio",
    "repetition_ratio",
    "non_latin_ratio",
    "echo_ratio",
    "source_chars",
    "hypothesis_chars",
)

_SELECT = text(
    "SELECT s.source_code AS source_code,"
    "       j.source_job_id::text AS source_job_id,"
    "       j.language_code AS language_code,"
    "       jd.description_clean AS source_text,"
    "       jd.description_en AS hypothesis"
    "  FROM core.jobs j"
    "  JOIN ref.sources s ON s.source_id = j.source_id"
    "  JOIN core.job_descriptions jd ON jd.job_id = j.job_id"
    " WHERE jd.description_en IS NOT NULL"
    "   AND jd.description_clean IS NOT NULL"
    "   AND j.source_job_id IS NOT NULL"
    "   AND j.language_code IS NOT NULL"
    "   AND j.language_code NOT IN ('en', 'unknown')"
)


def _language_filters(languages: set[str] | None, excluded: set[str]) -> tuple[set[str] | None, set[str]]:
    excluded = set(excluded)
    excluded.add("en")  # English rows are already correct; never redo them.
    return languages, excluded


def scan_to_staging(
    staging_path: pathlib.Path,
    *,
    languages: set[str] | None,
    excluded: set[str],
    min_source_chars: int,
    batch: int,
) -> int:
    """Scores every translated non-English row into a diagnostics parquet.

    Returns the number of rows written. Rows shorter than ``min_source_chars``
    are skipped entirely (they are not meaningfully assessable).
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    columns: dict[str, list] = {field: [] for field in _STAGING_FIELDS}
    scanned = 0
    started = time.time()

    with get_session() as session:
        result = session.execute(_SELECT.execution_options(yield_per=batch))
        for row in result:
            language = row.language_code
            if languages and language not in languages:
                continue
            if language in excluded:
                continue
            if len(row.source_text or "") < min_source_chars:
                continue
            scanned += 1
            record = evaluate_pair(
                job_id=row.source_job_id,
                language=language,
                source=row.source_text,
                hypothesis=row.hypothesis,
            )
            columns["source_code"].append(row.source_code)
            columns["source_job_id"].append(row.source_job_id)
            columns["language"].append(language)
            columns["blank"].append(record.blank)
            columns["not_english"].append(record.not_english)
            columns["echoed"].append(record.echoed)
            columns["truncated"].append(record.truncated)
            columns["script_leak"].append(record.script_leak)
            columns["repetition_loop"].append(record.repetition_loop)
            columns["length_ratio"].append(record.length_ratio)
            columns["repetition_ratio"].append(record.repetition_ratio)
            columns["non_latin_ratio"].append(record.non_latin_ratio)
            columns["echo_ratio"].append(record.echo_ratio)
            columns["source_chars"].append(record.source_chars)
            columns["hypothesis_chars"].append(record.hypothesis_chars)
            if scanned % 5000 == 0:
                elapsed = time.time() - started
                logger.info(
                    "scanned {:,} rows in {:.0f}s ({:.0f} rows/s)",
                    scanned,
                    elapsed,
                    scanned / elapsed if elapsed else 0,
                )

    staging_path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.table(
        {
            "source_code": pa.array(columns["source_code"], type=pa.string()),
            "source_job_id": pa.array(columns["source_job_id"], type=pa.string()),
            "language": pa.array(columns["language"], type=pa.string()),
            **{
                field: pa.array(columns[field], type=pa.bool_())
                for field in (
                    "blank",
                    "not_english",
                    "echoed",
                    "truncated",
                    "script_leak",
                    "repetition_loop",
                )
            },
            **{
                field: pa.array(columns[field], type=pa.float64())
                for field in ("length_ratio", "repetition_ratio", "non_latin_ratio", "echo_ratio")
            },
            **{field: pa.array(columns[field], type=pa.int64()) for field in ("source_chars", "hypothesis_chars")},
        }
    )
    pq.write_table(table, staging_path, compression="zstd")
    logger.info("Wrote {:,} staging rows to {}.", scanned, staging_path)
    return scanned


def _read_staging(path: pathlib.Path) -> dict[str, list]:
    import pyarrow.parquet as pq

    table = pq.read_table(path)
    return {name: table.column(name).to_pylist() for name in table.column_names}


def _language_medians(rows: dict[str, list]) -> dict[str, float]:
    """Median ``length_ratio`` per language over *completed* rows.

    Rows whose output trips ``looks_truncated`` are excluded so a genuinely cut
    tail cannot drag the baseline down. A language with too few completed rows
    falls back to all its rows, then to the global median.
    """
    completed: dict[str, list[float]] = {}
    everything: dict[str, list[float]] = {}
    for language, truncated, ratio in zip(rows["language"], rows["truncated"], rows["length_ratio"], strict=True):
        everything.setdefault(language, []).append(ratio)
        if not truncated:
            completed.setdefault(language, []).append(ratio)

    global_completed = [r for values in completed.values() for r in values]
    fallback = median(global_completed) if global_completed else 1.0
    medians: dict[str, float] = {}
    for language, values in everything.items():
        sample = completed.get(language) or values
        medians[language] = median(sample) if sample else fallback
    return medians


def _severity(row: dict, labels: tuple[str, ...]) -> tuple:
    hard = sum(label in HARD_DEFECTS for label in labels)
    loop = "repetition_loop" in labels
    trunc = "truncated" in labels
    return (
        hard,
        loop,
        trunc,
        row["repetition_ratio"],
        row["non_latin_ratio"],
        1.0 - row["length_ratio"],
    )


def select(
    rows: dict[str, list],
    *,
    truncation_factor: float,
    languages: set[str] | None,
    excluded: set[str],
    min_source_chars: int,
) -> tuple[list[tuple[str, str]], Counter, Counter, dict[str, float], Counter]:
    """Applies the defect policy to staged diagnostics.

    Returns ``(ranked_keys, defect_counts, rows_by_language, medians,
    scanned_by_language)``.
    """
    medians = _language_medians(rows)
    defect_counts: Counter[str] = Counter()
    rows_by_language: Counter[str] = Counter()
    scanned_by_language: Counter[str] = Counter()
    ranked: list[tuple[tuple, str, str]] = []

    for index, language in enumerate(rows["language"]):
        if languages and language not in languages:
            continue
        if language in excluded:
            continue
        if rows["source_chars"][index] < min_source_chars:
            continue
        scanned_by_language[language] += 1

        labels = [name for name in HARD_DEFECTS if rows[name][index]]
        baseline = medians.get(language) or 1.0
        if rows["truncated"][index] and rows["length_ratio"][index] < truncation_factor * baseline:
            labels.append("truncated")
        if not labels:
            continue

        row = {name: rows[name][index] for name in rows}
        defect_counts.update(labels)
        rows_by_language[language] += 1
        ranked.append(
            (
                _severity(row, tuple(labels)),
                rows["source_code"][index],
                rows["source_job_id"][index],
            )
        )

    ranked.sort(key=lambda item: item[0], reverse=True)
    keys = [(source_code, source_job_id) for _, source_code, source_job_id in ranked]
    return keys, defect_counts, rows_by_language, medians, scanned_by_language


def _write_parquet(path: pathlib.Path, keys: list[tuple[str, str]]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.table(
        {
            "source_code": pa.array([k[0] for k in keys], type=pa.string()),
            "source_job_id": pa.array([k[1] for k in keys], type=pa.string()),
        }
    )
    pq.write_table(table, path, compression="zstd")
    logger.info("Wrote {} keys to {}.", len(keys), path)


def _summarize(
    keys: list[tuple[str, str]],
    defect_counts: Counter,
    rows_by_language: Counter,
    medians: dict[str, float],
    scanned_by_language: Counter,
    *,
    truncation_factor: float,
    gpu_s_per_key: float,
) -> None:
    total_rows = sum(rows_by_language.values())
    total_scanned = sum(scanned_by_language.values())
    rate = (total_rows / total_scanned) if total_scanned else 0.0
    est_hours = len(keys) * gpu_s_per_key / 3600.0
    print("=" * 68)
    print("DEFECT-TARGETED SELECTION")
    print("=" * 68)
    print(f"rows staged         : {total_scanned:,}")
    print(f"defective rows      : {total_rows:,} ({rate:.2%})")
    print(f"keys selected       : {len(keys):,}")
    print(f"est. GPU time       : ~{est_hours:.1f} h at {gpu_s_per_key:.1f} s/key")
    print(f"truncation rule     : truncated AND ratio < {truncation_factor:.2f} x language median")
    print("-" * 68)
    print("failure modes (rows can have several):")
    for name, count in defect_counts.most_common():
        print(f"   {name:<18} {count:>9,}  ({count / total_scanned:.2%} of staged)")
    print("-" * 68)
    print("defective rows by language (top 20):")
    for language, count in rows_by_language.most_common(20):
        scanned = scanned_by_language.get(language, 0)
        share = (count / scanned) if scanned else 0.0
        print(
            f"   {language:<12} {count:>8,} / {scanned:>8,}  ({share:>6.1%})  "
            f"median_len_ratio={medians.get(language, 0):.2f}"
        )
    print("=" * 68)


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--truncation-factor",
        type=float,
        default=DEFAULT_TRUNCATION_FACTOR,
        help="Trust 'truncated' only below this fraction of the language's "
        f"median length ratio (default: {DEFAULT_TRUNCATION_FACTOR})",
    )
    ap.add_argument("--languages", default=None, help="comma-separated language allow-list (e.g. fa,zh)")
    ap.add_argument(
        "--exclude-languages",
        default=None,
        help="comma-separated language deny-list (default: none; en always excluded)",
    )
    ap.add_argument(
        "--min-source-chars",
        type=int,
        default=0,
        help="skip rows whose source is shorter than this (default: 0)",
    )
    ap.add_argument("--batch", type=int, default=2000, help="streaming fetch batch size (default: 2000)")
    ap.add_argument(
        "--limit",
        type=int,
        default=0,
        help="cap the number of keys written, worst-first (0 = no cap)",
    )
    ap.add_argument(
        "--staging",
        type=pathlib.Path,
        default=DEFAULT_STAGING,
        help=f"per-row diagnostics parquet (default: {DEFAULT_STAGING})",
    )
    ap.add_argument(
        "--reuse-staging",
        action="store_true",
        help="skip the scan and reselect from an existing --staging file",
    )
    ap.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    ap.add_argument("--repo", default=OVERLAY_REPO_ID)
    ap.add_argument(
        "--gpu-s-per-key",
        type=float,
        default=5.7,
        help="estimate only: seconds of GPU per key (default: 5.7)",
    )
    ap.add_argument(
        "--upload",
        action="store_true",
        help="upload to <repo>/" + RETRANSLATE_FILE + " (default: dry run)",
    )
    args = ap.parse_args(argv)

    languages = {c.strip() for c in args.languages.split(",") if c.strip()} if args.languages else None
    excluded = {c.strip() for c in args.exclude_languages.split(",") if c.strip()} if args.exclude_languages else set()
    languages, excluded = _language_filters(languages, excluded)

    if args.reuse_staging:
        if not args.staging.is_file():
            raise SystemExit(f"--reuse-staging given but {args.staging} does not exist")
        logger.info("Reusing staging file {}.", args.staging)
    else:
        scan_to_staging(
            args.staging,
            languages=languages,
            excluded=excluded,
            min_source_chars=args.min_source_chars,
            batch=args.batch,
        )

    rows = _read_staging(args.staging)
    keys, defect_counts, rows_by_language, medians, scanned_by_language = select(
        rows,
        truncation_factor=args.truncation_factor,
        languages=languages,
        excluded=excluded,
        min_source_chars=args.min_source_chars,
    )

    if args.limit:
        keys = keys[: args.limit]

    _summarize(
        keys,
        defect_counts,
        rows_by_language,
        medians,
        scanned_by_language,
        truncation_factor=args.truncation_factor,
        gpu_s_per_key=args.gpu_s_per_key,
    )

    if not keys:
        print("nothing selected; refusing to write or upload an empty request")
        return 0

    _write_parquet(args.out, keys)

    if not args.upload:
        print(f"\n--dry run (default): not uploaded. Re-run with --upload to publish to {args.repo}/{RETRANSLATE_FILE}")
        return 0

    token = resolve_token(CorpusSettings())
    if not token:
        raise SystemExit("no HF token (set CORPUS_HF_TOKEN or HF_TOKEN, or a token file)")
    from huggingface_hub import HfApi

    HfApi(token=token).upload_file(
        path_or_fileobj=str(args.out),
        path_in_repo=RETRANSLATE_FILE,
        repo_id=args.repo,
        repo_type="dataset",
        commit_message=f"retranslate: defect-targeted queue {len(keys)} keys",
    )
    print(f"\nuploaded {len(keys):,} keys to {args.repo}/{RETRANSLATE_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
