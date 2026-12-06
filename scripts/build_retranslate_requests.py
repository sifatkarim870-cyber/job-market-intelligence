"""Build (and optionally upload) the re-translation request list.

Why this exists
---------------
The Kaggle translation kernel only ever *adds* work: it selects corpus keys that
are neither translated nor already in the overlay. Once the overlay covers the
whole corpus (96,649 keys), a run selects nothing and the old 600M translations
are never revisited. This script produces the other half of the handoff: a
``requests/retranslate.parquet`` file in the overlay repo naming the keys to
force-redo. ``scripts/patch_kaggle_retranslate.py`` teaches the kernel to read
it, include its keys even when already published, and trim satisfied keys after
a successful run.

Two ways to pick the keys
-------------------------
* ``--records PATH`` reads a ``records.csv`` from ``scripts/eval_translation.py``
  and takes the sampled rows whose ``flags`` column is non-empty -- i.e. the
  measured-worst offenders in a specific language/source. Good for a targeted
  fix and for a cheap before/after.
* ``--all-translated`` redoes *every* key that already has an English
  description. That is the full backfill (the model, chunking and decoding all
  changed, so every old row is a candidate). The kernel trims as it goes, so a
  request larger than one 9-hour run is completed over several runs.

Identity is ``(source_code, source_job_id)``, never ``job_id``: each database has
its own sequence, so local job 12345 and CI job 12345 are unrelated. The mapping
from the eval's ``job_id`` back to that pair is a join through ``ref.sources``.

Free and local by default: it reads Postgres and writes a local parquet. Nothing
leaves the machine until ``--upload``.

Usage::

    python scripts/build_retranslate_requests.py                 # latest eval, dry run
    python scripts/build_retranslate_requests.py --languages fa,zh
    python scripts/build_retranslate_requests.py --all-translated
    python scripts/build_retranslate_requests.py --upload
"""

from __future__ import annotations

import argparse
import csv
import pathlib

from loguru import logger
from sqlalchemy import bindparam, text

from job_market_intel.common.logger import configure_logging
from job_market_intel.corpus.shard_export import CorpusSettings, resolve_token
from job_market_intel.db.session import get_session

#: Overlay repo that holds translations.parquet and, now, requests/.
OVERLAY_REPO_ID = "Shifat2110724169/job-market-intel-translations"

#: Path inside the overlay repo that the kernel reads.
RETRANSLATE_FILE = "requests/retranslate.parquet"

#: Default local output; the repo is the system of record, this is a staging file.
DEFAULT_OUT = pathlib.Path("build/retranslate/retranslate.parquet")

#: Where eval_translation.py writes its run directories.
EVAL_ROOT = pathlib.Path("reports/translation_eval")


def _latest_records() -> pathlib.Path:
    candidates = sorted(
        EVAL_ROOT.glob("*/records.csv"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise SystemExit(
            f"no records.csv under {EVAL_ROOT}; run scripts/eval_translation.py "
            "or pass --records / --all-translated"
        )
    return candidates[0]


def _flagged_ids(records_path: pathlib.Path, languages: set[str] | None) -> list[int]:
    """job_id of every sampled row that carries at least one quality flag."""
    ids: list[int] = []
    seen: set[int] = set()
    with records_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if languages and (row.get("language") or "") not in languages:
                continue
            if not (row.get("flags") or "").strip():
                continue
            try:
                job_id = int(row["job_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if job_id not in seen:
                seen.add(job_id)
                ids.append(job_id)
    return ids


def _map_ids_to_keys(session, job_ids: list[int]) -> list[tuple[str, str]]:
    """(source_code, source_job_id) for each job_id, de-duplicated."""
    if not job_ids:
        return []
    statement = text(
        "SELECT s.source_code, j.source_job_id::text AS source_job_id "
        "  FROM core.jobs j "
        "  JOIN ref.sources s ON s.source_id = j.source_id "
        " WHERE j.job_id IN :ids "
        "   AND j.source_job_id IS NOT NULL"
    ).bindparams(bindparam("ids", expanding=True))
    return list(
        dict.fromkeys(
            (row.source_code, row.source_job_id)
            for row in session.execute(statement, {"ids": job_ids})
        )
    )


def _all_translated_keys(
    session,
    languages: set[str] | None,
    excluded: set[str],
) -> list[tuple[str, str]]:
    """Every key whose description already has an English translation.

    ``excluded`` drops languages that do not need re-translating. English is the
    important one: those rows are already correct, so re-copying them costs no
    GPU but grows the overlay to nearly the whole corpus.
    """
    clauses = ["d.description_en IS NOT NULL", "j.source_job_id IS NOT NULL"]
    params: dict[str, object] = {}
    if languages:
        clauses.append("j.language_code IN :languages")
        params["languages"] = sorted(languages)
    if excluded:
        clauses.append("(j.language_code IS NULL OR j.language_code NOT IN :excluded)")
        params["excluded"] = sorted(excluded)
    statement = text(
        "SELECT DISTINCT s.source_code, j.source_job_id::text AS source_job_id "
        "  FROM core.jobs j "
        "  JOIN ref.sources s ON s.source_id = j.source_id "
        "  JOIN core.job_descriptions d ON d.job_id = j.job_id "
        " WHERE " + " AND ".join(clauses) + " ORDER BY 1, 2"
    )
    if languages:
        statement = statement.bindparams(bindparam("languages", expanding=True))
    if excluded:
        statement = statement.bindparams(bindparam("excluded", expanding=True))
    return [(row.source_code, row.source_job_id) for row in session.execute(statement, params)]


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


def _summarize(keys: list[tuple[str, str]], source: str) -> None:
    by_source: dict[str, int] = {}
    for source_code, _ in keys:
        by_source[source_code] = by_source.get(source_code, 0) + 1
    print(f"selection : {source}")
    print(f"keys      : {len(keys):,}")
    for source_code, count in sorted(by_source.items(), key=lambda kv: -kv[1])[:15]:
        print(f"   {source_code:<24} {count:>8,}")


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--records", type=pathlib.Path, default=None,
                    help="records.csv from eval_translation.py (default: latest run)")
    ap.add_argument("--all-translated", action="store_true",
                    help="select every key that already has an English description")
    ap.add_argument("--languages", default=None,
                    help="comma-separated language filter (e.g. fa,zh)")
    ap.add_argument("--exclude-languages", default=None,
                    help="comma-separated languages to omit (e.g. en)")
    ap.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    ap.add_argument("--repo", default=OVERLAY_REPO_ID,
                    help=f"overlay dataset repo (default: {OVERLAY_REPO_ID})")
    ap.add_argument("--upload", action="store_true",
                    help="upload to <repo>/" + RETRANSLATE_FILE + " (default: dry run)")
    ap.add_argument("--limit", type=int, default=0,
                    help="cap the number of keys written (0 = no cap)")
    args = ap.parse_args(argv)

    languages = (
        {c.strip() for c in args.languages.split(",") if c.strip()}
        if args.languages
        else None
    )
    excluded = (
        {c.strip() for c in args.exclude_languages.split(",") if c.strip()}
        if args.exclude_languages
        else set()
    )

    if args.all_translated:
        source = "all translated keys (full backfill)"
        with get_session() as session:
            keys = _all_translated_keys(session, languages, excluded)
    else:
        records_path = args.records or _latest_records()
        if not records_path.is_file():
            raise SystemExit(f"records file not found: {records_path}")
        source = f"flagged rows in {records_path}"
        job_ids = _flagged_ids(records_path, languages)
        with get_session() as session:
            keys = _map_ids_to_keys(session, job_ids)
        logger.info("{} flagged job_ids -> {} mapped keys.", len(job_ids), len(keys))

    if args.limit:
        keys = keys[: args.limit]

    _summarize(keys, source)
    if not keys:
        print("nothing selected; refusing to write or upload an empty request")
        return 0

    _write_parquet(args.out, keys)

    if not args.upload:
        print(f"\n--dry run (default): not uploaded. Re-run with --upload to publish to "
              f"{args.repo}/{RETRANSLATE_FILE}")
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
        commit_message=f"retranslate: queue {len(keys)} keys",
    )
    print(f"\nuploaded {len(keys):,} keys to {args.repo}/{RETRANSLATE_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
