"""Export unique pending job titles for Kaggle Qwen translation and apply results.

Usage:
    uv run --no-sync python scripts/export_title_backfill_queue.py --upload
    uv run --no-sync python scripts/export_title_backfill_queue.py --apply
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys

import duckdb
import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from dotenv import load_dotenv
from huggingface_hub import HfApi, hf_hub_download
from loguru import logger

load_dotenv(pathlib.Path(__file__).resolve().parents[1] / ".env")


def _local_dsn() -> str:
    """Resolve the local database DSN from the environment (or repo .env)."""
    dsn = os.environ.get("LOCAL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("Set LOCAL_DATABASE_URL or DATABASE_URL (or provide .env) before running this script")
    return dsn.replace("postgresql+psycopg://", "postgresql://", 1)


OVERLAY_REPO = "Shifat2110724169/job-market-intel-translations"
PENDING_REMOTE_PATH = "requests/unique_titles_pending.parquet"
DONE_REMOTE_PATH = "results/unique_titles_done.parquet"
DEFAULT_OUT = pathlib.Path("build/title_backfill/unique_titles_pending.parquet")
TOKEN_FILE = pathlib.Path(r"D:\Research_Project\API\Hugging_Face_token.txt")


def _hf_token() -> str:
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def export_pending(out_path: pathlib.Path, *, upload: bool) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(_local_dsn()) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT language_code, job_title
            FROM core.jobs
            WHERE language_code NOT IN ('en', 'unknown')
              AND job_title_en IS NULL
              AND job_title IS NOT NULL
              AND btrim(job_title) <> ''
            ORDER BY language_code, job_title
            """
        ).fetchall()

    table = pa.table(
        {
            "language_code": pa.array([r[0] for r in rows], type=pa.string()),
            "job_title": pa.array([r[1] for r in rows], type=pa.string()),
        }
    )
    pq.write_table(table, out_path, compression="zstd")
    size_mb = out_path.stat().st_size / (1024 * 1024)
    logger.info("Wrote {:,} unique (language_code, job_title) pairs to {} ({:.2f} MB)", len(rows), out_path, size_mb)

    if upload:
        api = HfApi(token=_hf_token())
        api.upload_file(
            path_or_fileobj=str(out_path),
            path_in_repo=PENDING_REMOTE_PATH,
            repo_id=OVERLAY_REPO,
            repo_type="dataset",
            commit_message=f"Upload {len(rows):,} unique pending job titles for Qwen backfill",
        )
        logger.info("Uploaded {} to hf://datasets/{}/{}", out_path, OVERLAY_REPO, PENDING_REMOTE_PATH)
    return 0


def apply_done(local_file: pathlib.Path | None) -> int:
    if local_file is not None:
        parquet_path = str(local_file)
    else:
        parquet_path = hf_hub_download(
            repo_id=OVERLAY_REPO,
            filename=DONE_REMOTE_PATH,
            repo_type="dataset",
            token=_hf_token(),
        )

    con = duckdb.connect()
    rows = con.execute(
        """
        SELECT DISTINCT language_code, job_title, job_title_en
        FROM read_parquet(?)
        WHERE job_title_en IS NOT NULL AND trim(job_title_en) <> ''
        """,
        [parquet_path],
    ).fetchall()
    logger.info("Loaded {:,} translated unique title pairs from {}", len(rows), parquet_path)
    if not rows:
        return 0

    with psycopg.connect(_local_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TEMP TABLE title_backfill_stage (
                    language_code text,
                    job_title text,
                    job_title_en text
                ) ON COMMIT DROP
                """
            )
            with cur.copy("COPY title_backfill_stage (language_code, job_title, job_title_en) FROM STDIN") as cp:
                for lang, title, title_en in rows:
                    cp.write_row((lang, title, title_en))

            cur.execute(
                """
                UPDATE core.jobs j
                SET job_title_en = s.job_title_en,
                    translated_by = 'qwen2.5-7b-title-backfill',
                    updated_at = now()
                FROM title_backfill_stage s
                WHERE j.language_code = s.language_code
                  AND j.job_title = s.job_title
                  AND j.language_code NOT IN ('en', 'unknown')
                  AND j.job_title_en IS NULL
                """
            )
            logger.info("Updated {:,} rows in core.jobs", cur.rowcount)
        conn.commit()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--local-done", type=pathlib.Path, default=None)
    args = ap.parse_args()

    if args.apply:
        return apply_done(args.local_done)
    return export_pending(args.out, upload=args.upload)


if __name__ == "__main__":
    sys.exit(main())
