"""Verify the Hugging Face corpus matches the local database it is built from.

Run after ``scripts/export_corpus_to_hf.py``. Local Postgres is the single
database of record: CI scrapes into a throwaway container and publishes shards,
``sync_corpus_from_hf.py`` + ``merge_incoming_shards.py`` fold those rows into
local, and the full snapshot is then rebuilt from local. So HF must equal local,
not a union of databases.

Why this is careful about identity
----------------------------------
The check used to key on ``(source, source_job_id)`` alone, which collapsed rows
that a source re-listed on a later date -- a genuinely distinct row, because
``posting_date`` is part of ``uq_jobs_source_natural_key``. That reported
113,335 for a 113,373-row database and called a correct HF snapshot "DIVERGED".
The key here is the full natural key.

Reads with PYARROW, not DuckDB. DuckDB's httpfs extension raised
UnicodeDecodeError on these same files with a different byte and a different
column on every run -- weworkremotely/job_category, then glints/description_en
plus three more, then nothing at all -- while pyarrow read every file cleanly
each time. That is a network-read race in the extension, not corrupt data, and
a verifier that reports phantom corruption is worse than no verifier.

Run:  uv run python scripts/verify_local_hf_parity.py
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import sys
from typing import Any

import pyarrow.parquet as pq
import requests
from sqlalchemy import create_engine, text

#: Repository holding the corpus. Overridable for a fork or private mirror.
REPO = os.environ.get("CORPUS_HF_REPO", "Shifat2110724169/job-market-intel-corpus")

#: Where the local database lives.
LOCAL_DSN = (
    os.environ.get("LOCAL_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or "postgresql+psycopg://app_user:changeme@localhost:5432/job_market_intelligence"
)


def _resolve_token() -> str | None:
    """HF token from env, else the local token file.

    Order matches corpus.shard_export.resolve_token so the two scripts agree on
    what "the token" is. Returns None rather than raising so a caller can print
    an actionable message instead of a traceback about an unrelated path.
    """
    for var in ("CORPUS_HF_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    candidates = []
    env_file = os.environ.get("CORPUS_HF_TOKEN_FILE")
    if env_file:
        candidates.append(pathlib.Path(env_file))
    # scripts/ -> repo root -> DataBase/, where the token file has always lived.
    candidates.append(pathlib.Path(__file__).resolve().parents[3] / "API" / "Hugging_Face_token.txt")
    candidates.append(pathlib.Path(__file__).resolve().parents[2] / "Hugging_Face_token.txt")
    for path in candidates:
        if path.exists():
            token = path.read_text(encoding="utf-8").strip()
            if token:
                return token
    return None


TOKEN = _resolve_token()

#: Data columns compared between the database and HF. Kept to the ones that
#: actually drift: a translation applied on the laptop, a re-resolved location, a
#: merged row. ``source`` is a hive partition, handled separately.
#: posting_date is read as the raw column (not the hive partition) because it is
#: part of the natural key, not just a label.
DATA_COLUMNS = (
    "source_job_id",
    "posting_date",
    "description_en",
    "country_code",
    "location_raw",
)


def _read_sources(dsn: str) -> dict[tuple[str, str, str], tuple]:
    """(source, source_job_id, posting_date) -> the compared columns."""
    sql = (
        "SELECT s.source_code, j.source_job_id::text AS source_job_id, "
        "  j.posting_date::text AS posting_date, "
        "  (SELECT d.description_en FROM core.job_descriptions d "
        "    WHERE d.job_id = j.job_id) AS description_en, "
        "  c.iso_code_2 AS country_code, l.raw_location_text AS location_raw "
        "FROM core.jobs j "
        "JOIN ref.sources s ON s.source_id = j.source_id "
        "LEFT JOIN ref.locations l ON l.location_id = j.location_id "
        "LEFT JOIN ref.countries c ON c.country_id = l.country_id"
    )
    engine = create_engine(dsn, connect_args={"connect_timeout": 15})
    with engine.connect() as conn:
        rows = conn.execute(text(sql)).all()
    return {(r[0], r[1], r[2]): r[3:] for r in rows}


def read_shard(url: str, shard_path: str) -> dict[str, list]:
    """Fetch one shard and return the compared columns as Python lists.

    ``source`` is a HIVE PARTITION: it lives in the directory name, not in the
    file's data columns, so requesting it from pyarrow raises. Sourced from the
    path instead, which is also what DuckDB's hive_partitioning does.

    Retries transient HTTP errors (timeouts, 5xx, 429) with short backoff so a
    single CDN blip does not abort the whole parity pass (Phase 3.4; observed
    an HF CDN ReadTimeout on 2027-01-01).
    """
    import time

    for attempt in range(1, 4):
        try:
            response = requests.get(url, timeout=120)
            response.raise_for_status()
            break
        except (requests.exceptions.RequestException, OSError):
            if attempt == 3:
                raise
            time.sleep(1.5 * attempt)
    else:  # pragma: no cover - loop only exits via break or raise
        raise RuntimeError(f"failed to fetch {url}")

    table = pq.read_table(io.BytesIO(response.content), columns=list(DATA_COLUMNS))
    out = {name: table.column(name).to_pylist() for name in DATA_COLUMNS}
    # posting_date comes back as a date object from Arrow but the SQL side casts
    # to text; normalise both to YYYY-MM-DD so the keys can actually match.
    out["posting_date"] = [str(v)[:10] if v is not None else None for v in out["posting_date"]]
    source = shard_path.split("source=", 1)[1].split("/", 1)[0]
    out["source"] = [source] * table.num_rows
    return out


def _manifest_referenced_shards(manifest_path: pathlib.Path) -> tuple[list[str], int, int]:
    """Phase 3.4: return referenced shard files from the release manifest.

    Returns (referenced_files, rows, unreferenced_count). Only the
    referenced files participate in parity -- never the superseded
    full/increment files -- so duplicate identities cannot be counted twice.
    """
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    referenced = sorted(manifest.get("referenced_files") or [])
    rows = int(manifest.get("rows") or 0)
    unreferenced = len(manifest.get("unreferenced_files") or [])
    return referenced, rows, unreferenced


def _select_shards(api: Any, manifest_path: pathlib.Path | None) -> tuple[list[str], str, int]:
    """Resolve the shard list + reporting note for a parity run.

    With a manifest: use only its referenced files (Phase 3.4, so superseded
    files are never read and identities cannot double count), and report the
    unreferenced/missing counts. Without a manifest: the whole shards/ tree.
    Returns (shards, note, manifest_rows).
    """
    if manifest_path is None:
        shards = sorted(
            f
            for f in api.list_repo_files(REPO, repo_type="dataset")
            if f.startswith("shards/") and f.endswith(".parquet")
        )
        return shards, "", 0
    if not manifest_path.exists():
        raise FileNotFoundError(f"manifest not found: {manifest_path}")
    referenced, manifest_rows, unreferenced = _manifest_referenced_shards(manifest_path)
    hub_files = set(api.list_repo_files(REPO, repo_type="dataset"))
    missing = [s for s in referenced if s not in hub_files]
    shards = [s for s in referenced if s in hub_files]
    note = (
        f" (manifest: {manifest_path.name}, rows={manifest_rows:,}, "
        f"unreferenced={unreferenced:,}, missing_on_hub={len(missing)})"
    )
    if missing:
        print(f"WARNING: {len(missing)} referenced shards missing on Hub (stale manifest):")
        for f in missing[:10]:
            print(f"  - {f}")
    return shards, note, manifest_rows


def main(argv: list[str] | None = None) -> int:
    import argparse as _ap

    ap = _ap.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--manifest",
        type=pathlib.Path,
        default=None,
        help="verify ONLY the shards referenced by this release manifest "
        "(Phase 3.4); default: verify the whole shards/ tree as before",
    )
    ap.add_argument(
        "--limit",
        type=int,
        default=0,
        help="read at most this many shards (verification/dry checks; 0 = all)",
    )
    args = ap.parse_args(argv)

    from huggingface_hub import HfApi

    if TOKEN is None:
        print(
            "No Hugging Face token found (looked at CORPUS_HF_TOKEN, HF_TOKEN, "
            "CORPUS_HF_TOKEN_FILE and the local Hugging_Face_token.txt).\n"
            "Proceeding anonymously, which is enough for the public corpus repo "
            "but will fail against a private fork."
        )
    api = HfApi(token=TOKEN)
    shards, manifest_note, manifest_rows = _select_shards(api, args.manifest)
    if args.limit > 0:
        shards = shards[: args.limit]
    print(f"{len(shards)} shards on HF{manifest_note}")

    # Aggregate across shards one file at a time -- see the module docstring on
    # why DuckDB's parallel glob reader over hf:// is not used.
    hf_rows = 0
    hf: dict[tuple[str, str, str], tuple] = {}
    for shard in shards:
        url = f"https://huggingface.co/datasets/{REPO}/resolve/main/{shard}"
        cols = read_shard(url, shard)
        hf_rows += len(cols["source"])
        for key, values in zip(
            zip(
                cols["source"],
                cols["source_job_id"],
                cols["posting_date"],
                strict=True,
            ),
            zip(
                cols["description_en"],
                cols["country_code"],
                cols["location_raw"],
                strict=True,
            ),
            strict=True,
        ):
            hf[key] = values

    local = _read_sources(LOCAL_DSN)

    only_hf = set(hf) - set(local)
    only_db = set(local) - set(hf)

    print(f"\n{'metric':<30}{'local':>14}{'HF':>14}  match")
    print("-" * 70)
    ok = True
    for label, a, b in (
        ("rows", len(local), hf_rows),
        ("distinct identities", len(local), len(hf)),
    ):
        same = a == b
        ok = ok and same
        print(f"{label:<30}{a:>14,}{b:>14,}  {'OK' if same else 'MISMATCH'}")

    desc_hf = sum(1 for v in hf.values() if v[0])
    desc_db = sum(1 for v in local.values() if v[0])
    nocountry_hf = sum(1 for v in hf.values() if v[1] is None)
    nocountry_db = sum(1 for v in local.values() if v[1] is None)

    for label, a, b in (
        ("description_en filled", desc_db, desc_hf),
        ("no country (count)", nocountry_db, nocountry_hf),
    ):
        same = a == b
        ok = ok and same
        print(f"{label:<30}{a:>14,}{b:>14,}  {'OK' if same else 'MISMATCH'}")

    if only_hf:
        print(f"\n  on HF but not in the local database : {len(only_hf):,}  <-- investigate")
        ok = False
    if only_db:
        print(f"  in the local database but not on HF : {len(only_db):,}  <-- re-run export")

    top: dict[str, int] = {}
    for values in hf.values():
        if values[2]:
            top[values[2]] = top.get(values[2], 0) + 1
    print("\nHF location_raw top values:")
    for loc, n in sorted(top.items(), key=lambda kv: -kv[1])[:5]:
        print(f"   {str(loc)[:48]:<48}{n:>9,}")

    print(
        "\nRESULT:",
        "HF agrees with local" if ok else "DIVERGED -- re-run export_corpus_to_hf.py",
    )
    if args.manifest is not None:
        # Phase 3.4: the manifest's asserted row count must also match local,
        # otherwise the reader contract (rows == corpus total) is broken.
        manifest_ok = manifest_rows == len(local)
        print(
            f"manifest rows {manifest_rows:,} vs local {len(local):,} -> "
            f"{'OK' if manifest_ok else 'MISMATCH -- regenerate the manifest'}"
        )
        ok = ok and manifest_ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
