"""Export consolidated Parquet files for the Hugging Face dataset viewer and fast unified downloads.

Why this exists:
----------------
The corpus uses Hive-partitioned shards (shards/source=.../dt=.../part-0.parquet)
across 243+ directories. While ideal for incremental scraping and per-source storage,
Hugging Face's web dataset viewer backend (datasets-server) crashes with an OOM error
when attempting to load and concatenate 300+ separate files with 58 wide columns.

By generating 5 clean consolidated Parquet files under `data/train-*.parquet` and
mapping `default` to `data/*.parquet`:
1. Hugging Face's dataset viewer processes 5 clean files with zero memory spikes.
2. The full dataset viewer becomes active with pagination, search, and column stats.
3. Users running `load_dataset("...")` get fast, consolidated downloads.
4. The existing `shards/` tree remains completely untouched for CI scrapers.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import time

import psycopg2
import psycopg2.extras
import pyarrow.parquet as pq
import yaml
from huggingface_hub import CommitOperationAdd, HfApi

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from job_market_intel.corpus.shard_export import (  # noqa: E402
    SHARD_SELECT,
    to_arrow,
)

REPO = "Shifat2110724169/job-market-intel-corpus"
NUM_SHARDS = 5
CHUNK_SIZE = 55_000

DB_DSN = os.environ.get(
    "LOCAL_DATABASE_URL",
    os.environ.get(
        "DATABASE_URL",
        os.environ.get(
            "LOCAL_DATABASE_URL",
            os.environ.get("DATABASE_URL", "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"),
        ),
    ),
)


def local_token() -> str:
    for var in ("CORPUS_HF_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    p = pathlib.Path(os.environ["CORPUS_HF_TOKEN_FILE"]) if os.environ.get("CORPUS_HF_TOKEN_FILE") else None
    if p is not None and p.exists():
        return p.read_text(encoding="utf-8").strip()
    return None


def pyarrow_type_to_hf(t_str: str) -> str:
    if "string" in t_str or "large_string" in t_str:
        return "string"
    if "int64" in t_str:
        return "int64"
    if "int32" in t_str:
        return "int32"
    if "int16" in t_str:
        return "int16"
    if "float" in t_str or "double" in t_str:
        return "float64"
    if "bool" in t_str:
        return "bool"
    if "date32" in t_str or "date" in t_str:
        return "date32"
    if "timestamp" in t_str:
        return "timestamp[us]"
    return "string"


def main() -> None:
    print("=" * 70)
    print("Exporting Consolidated Parquet files for Hugging Face Viewer")
    print("=" * 70)

    token = local_token()
    api = HfApi(token=token)

    work_dir = ROOT / "corpus_export_tmp" / "data"
    work_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[1] Connecting to PostgreSQL ({DB_DSN})...")
    conn = psycopg2.connect(DB_DSN)
    # Server-side cursor to stream rows without holding all 250k in memory
    cur = conn.cursor(name="consolidated_export_cur")
    cur.itersize = 10_000

    print("    Counting total jobs in database...")
    count_cur = conn.cursor()
    count_cur.execute("SELECT COUNT(*) FROM core.jobs")
    total_jobs = count_cur.fetchone()[0]
    count_cur.close()
    print(f"    Total jobs: {total_jobs:,}")

    stat_cur = conn.cursor()
    stat_cur.execute("SELECT count(DISTINCT source_id), max(posting_date) FROM core.jobs")
    boards_with_data, max_posting_date = stat_cur.fetchone()
    stat_cur.close()
    registry = json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))["sources"]
    registry_total = len(registry)
    registry_enabled = sum(1 for s in registry if s.get("enabled"))

    rows_per_shard = (total_jobs + NUM_SHARDS - 1) // NUM_SHARDS
    print(f"    Exporting {NUM_SHARDS} shards (~{rows_per_shard:,} rows each)...")

    print("\n[2] Querying core.jobs with SHARD_SELECT...")
    cur.execute(SHARD_SELECT)

    shard_idx = 0
    total_exported = 0
    total_bytes = 0
    generated_files = []
    sample_schema = None

    t0 = time.time()
    while shard_idx < NUM_SHARDS:
        shard_rows = []
        needed = rows_per_shard
        while needed > 0:
            fetch_size = min(needed, 10_000)
            chunk = cur.fetchmany(fetch_size)
            if not chunk:
                break
            shard_rows.extend(chunk)
            needed -= len(chunk)

        if not shard_rows:
            break

        table = to_arrow(shard_rows, "local")
        if sample_schema is None:
            sample_schema = table.schema

        filename = f"train-{shard_idx:05d}-of-{NUM_SHARDS:05d}.parquet"
        out_path = work_dir / filename
        pq.write_table(
            table,
            out_path,
            compression="zstd",
            compression_level=3,
            use_dictionary=True,
            write_statistics=True,
        )

        sz = out_path.stat().st_size
        total_bytes += sz
        total_exported += len(shard_rows)
        generated_files.append((out_path, filename, len(shard_rows), sz))
        print(f"    Written {filename}: {len(shard_rows):,} rows ({sz / (1024 * 1024):.1f} MB)")
        shard_idx += 1

    cur.close()
    conn.close()

    print(
        f"\n    Finished writing {len(generated_files)} files: {total_exported:,} rows, {total_bytes / (1024 * 1024):.1f} MB in {time.time() - t0:.1f}s"  # noqa: E501
    )

    # 3. Build features YAML
    print("\n[3] Building dataset_info YAML metadata...")
    features_list = []
    for field in sample_schema:
        hf_type = pyarrow_type_to_hf(str(field.type))
        features_list.append({"name": field.name, "dtype": hf_type})

    dataset_info = [
        {
            "config_name": "default",
            "features": features_list,
            "splits": [
                {
                    "name": "train",
                    "num_bytes": total_bytes,
                    "num_examples": total_exported,
                }
            ],
            "download_size": total_bytes,
            "dataset_size": total_bytes,
        },
        {
            "config_name": "taxonomy",
            "features": [
                {"name": "normalized_title_id", "dtype": "int64"},
                {"name": "normalized_title", "dtype": "string"},
                {"name": "job_family", "dtype": "string"},
            ],
            "splits": [
                {
                    "name": "train",
                    "num_bytes": 73185,
                    "num_examples": 2046,
                }
            ],
            "download_size": 32559,
            "dataset_size": 73185,
        },
    ]

    configs = [
        {
            "config_name": "default",
            "data_files": [{"split": "train", "path": "data/*.parquet"}],
            "default": True,
        },
        {
            "config_name": "taxonomy",
            "data_files": [{"split": "train", "path": "ref/normalized_job_titles.parquet"}],
        },
        {
            "config_name": "shards",
            "data_files": [{"split": "train", "path": "shards/*/*/*.parquet"}],
        },
    ]

    # Fetch current README.md from HF
    readme_url = f"https://huggingface.co/datasets/{REPO}/raw/main/README.md"
    import requests

    r = requests.get(readme_url, headers={"Authorization": f"Bearer {token}"})
    readme_text = r.text

    # Parse existing frontmatter
    parts = readme_text.split("---", 2)
    if len(parts) >= 3:
        frontmatter = yaml.safe_load(parts[1]) or {}
        body = parts[2]
    else:
        frontmatter = {}
        body = readme_text

    # Update frontmatter
    frontmatter["configs"] = configs
    frontmatter["dataset_info"] = dataset_info
    frontmatter["size_categories"] = ["100K<n<1M"]

    new_yaml = yaml.dump(frontmatter, sort_keys=False, allow_unicode=True)
    new_readme = f"---\n{new_yaml}---\n{body}"

    # Keep the human-readable headline numbers in the card body in step with
    # the data/ shards this run is about to publish. Each substitution is
    # best-effort: a card that does not match is left untouched rather than
    # crashing the export.
    import re

    snapshot = str(max_posting_date)
    # Match the Snapshot/Rows block even when blank lines separate the two
    # lines, so a card that wraps awkwardly still gets refreshed.
    body, n1 = re.subn(
        r"\*\*Snapshot:\*\*.*?\*\*Rows:\*\*[^\n]*",
        f"**Snapshot:** {snapshot} (latest posting date in the corpus: {snapshot}).\n"
        f"**Rows:** {total_exported:,}. **Boards with data:** {boards_with_data:,} "
        f"({registry_total:,} registered, {registry_enabled:,} enabled).",
        body,
        flags=re.DOTALL,
    )
    body, n2 = re.subn(r"\| Job rows \| [\d,]+ \|", f"| Job rows | {total_exported:,} |", body)
    print(f"    card body refreshed (snapshot/rows {n1}, table {n2})")
    new_readme = f"---\n{new_yaml}---\n{body}"

    # 4. Upload every file in ONE commit.
    #
    # This used to be one commit per file (5 shards + README = 6 commits). The
    # Hub caps repository commit creation at 128/hour, and the CI matrix (one
    # shard upload per source, ~60 sources per batch) already spends most of
    # that budget, so a 6-commit export reliably stalled part-way with
    # "429 ... exceeded the rate limit for repository commit creation",
    # leaving data/ with some fresh and some stale shards -- an inconsistent
    # viewer. create_commit uploads all files atomically in a single commit, so
    # the refresh costs 1 commit instead of 6 and can never leave a half-updated
    # data/ tree.
    print("\n[4] Uploading consolidated Parquet files to Hugging Face (single commit)...")
    operations = [
        CommitOperationAdd(path_in_repo=f"data/{filename}", path_or_fileobj=str(out_path))
        for out_path, filename, nrows, sz in generated_files
    ]
    operations.append(
        CommitOperationAdd(
            path_in_repo="README.md",
            path_or_fileobj=io.BytesIO(new_readme.encode("utf-8")),
        )
    )
    for _out_path, filename, _nrows, sz in generated_files:
        print(f"    queued data/{filename} ({sz / (1024 * 1024):.1f} MB)")
    print("    queued README.md")
    api.create_commit(
        repo_id=REPO,
        repo_type="dataset",
        operations=operations,
        commit_message=(
            f"Consolidated viewer refresh: {total_exported:,} rows across "
            f"{len(generated_files)} files + dataset card (single commit)"
        ),
    )

    print("\n" + "=" * 70)
    print(f"SUCCESS! {total_exported:,} rows uploaded across 5 clean consolidated files.")
    print("Hugging Face dataset viewer will now index data/*.parquet effortlessly.")
    print("=" * 70)


if __name__ == "__main__":
    main()
