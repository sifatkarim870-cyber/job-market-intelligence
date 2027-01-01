"""Phase 3.1: build the atomic release manifest.

The HF corpus currently exposes two overlapping structures -- per-source
``_export_state.json`` ledger entries pointing at one ``last_path``, and a
``shards/`` tree containing full ``part-0.parquet`` snapshots plus timestamped
CI increments. A reader cannot tell "the release" from "the staging area", and
``sum(last_rows)`` is not a corpus total. This script emits a single
``release_manifest.json`` that names one snapshot:

    {
      "snapshot_id": "release_2027-01-01_0000",
      "generated_at": "...",
      "rows": 966615,                 # local DB core.jobs count
      "schema_version": 27,           # number of migration files
      "bytes": 1234,                  # sum of shard sizes
      "shards": [ {file, size, kind: full|increment, rows}, ... ],
      "full_parts": [...], "increment_parts": [...],
      "sources": {<code>: {"last_path": ..., "last_rows": ...}},  # ledger copy
      "unreferenced": [ ...files not in any source's last_path... ],
      "reader_contract": "use manifest.rows; import ONLY files listed in
                          shards with kind=full for a complete snapshot, then
                          apply increments in order; never glob shards/**/*."
    }

It is CWD-independent, needs no HF token, reads the ledger + full tree
listing from the Hub (read-only) and the live DB for `rows`. `--publish`
uploads it to the dataset (requires a write token); local generation is the
default and is what 3.4 parity will consume.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import sys

import pyarrow.parquet as pq

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO_ID = "Shifat2110724169/job-market-intel-corpus"
REPO = pathlib.Path(__file__).resolve().parents[1]
REPORTS_DIR = REPO / "reports"
LEDGER_NAME = "_export_state.json"
MIGRATIONS_DIR = REPO / "migrations"
DEFAULT_DSN = os.environ.get(
    "LOCAL_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"),
)


def latest_manifest() -> pathlib.Path | None:
    found = sorted(REPORTS_DIR.glob("release_manifest_*.json"))
    return found[-1] if found else None


def _download_ledger(token: str | None) -> dict:
    from huggingface_hub import hf_hub_download

    p = hf_hub_download(repo_id=REPO_ID, filename=LEDGER_NAME, repo_type="dataset", token=token)
    return json.loads(pathlib.Path(p).read_text(encoding="utf-8"))


def _list_files(token: str | None) -> list[str]:
    from huggingface_hub import list_repo_files

    return list(list_repo_files(REPO_ID, repo_type="dataset", token=token))


def _db_rows(dsn: str) -> dict[str, int]:
    from sqlalchemy import create_engine, text

    engine = create_engine(dsn)
    try:
        with engine.connect() as conn:
            jobs = int(conn.execute(text("SELECT count(*) FROM core.jobs")).scalar_one())
            canonical = int(
                conn.execute(text("SELECT count(*) FROM core.jobs WHERE is_duplicate_of IS NULL")).scalar_one()
            )
        return {"jobs": jobs, "canonical_jobs": canonical}
    finally:
        engine.dispose()


def _kind(path: str) -> str:
    return "full" if path.endswith("part-0.parquet") else "increment"


def _rows_for(path: str, token: str | None) -> int | None:
    """Row count from the parquet footer; None on OSError (best-effort)."""
    from huggingface_hub import hf_hub_download

    try:
        local = hf_hub_download(repo_id=REPO_ID, filename=path, repo_type="dataset", token=token)
        return pq.ParquetFile(local).metadata.num_rows
    except Exception:  # noqa: BLE001 - footer read is best-effort
        return None


def build(token: str | None = None, dsn: str = DEFAULT_DSN, *, row_count: bool = False) -> dict:
    ledger = _download_ledger(token)
    files = _list_files(token)
    shards = [f for f in files if f.startswith("shards/")]
    counts = _db_rows(dsn)

    last_paths = {e.get("last_path") for e in ledger.values() if e.get("last_path")}
    referenced = sorted(p for p in shards if p in last_paths)
    unreferenced = sorted(p for p in shards if p not in last_paths)

    entries: list[dict] = []
    for p in shards:
        e = {
            "file": p,
            "kind": _kind(p),
            "referenced": p in last_paths,
            "rows": _rows_for(p, token) if row_count else None,
        }
        entries.append(e)

    total_bytes = sum(e.get("last_bytes") or 0 for e in ledger.values())
    snapshot_id = "release_{}_{}".format(
        _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%d"),
        _dt.datetime.now(_dt.UTC).strftime("%H%M%S"),
    )
    return {
        "snapshot_id": snapshot_id,
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "rows": counts["jobs"],
        "canonical_rows": counts["canonical_jobs"],
        "schema_version": len(list(MIGRATIONS_DIR.glob("*.sql"))),
        "bytes": total_bytes,
        "shards": entries,
        "full_parts": [p for p in shards if _kind(p) == "full"],
        "increment_parts": [p for p in shards if _kind(p) == "increment"],
        "sources": {k: {"last_path": v.get("last_path"), "last_rows": v.get("last_rows")} for k, v in ledger.items()},
        "referenced_files": referenced,
        "unreferenced_files": unreferenced,
        "reader_contract": (
            "use manifest.rows as the corpus total; for a complete snapshot import only "
            "manifest.referenced_files, applying kind=increment files in order on top of "
            "kind=full files; never glob shards/**/* (duplicates/overlays will double-count)."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    ap.add_argument("--token", default=None, help="HF token (default: none; public reads)")
    ap.add_argument("--row-count", action="store_true", help="read parquet footers for per-file rows (slower)")
    ap.add_argument("--publish", action="store_true", help="upload manifest to HF (needs write token)")
    args = ap.parse_args(argv)

    m = build(token=args.token, dsn=args.dsn, row_count=args.row_count)
    path = REPORTS_DIR / f"release_manifest_{m['snapshot_id'].split('_', 2)[1]}.json"
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(m, indent=2), encoding="utf-8")
    print(f"wrote {path}")
    print(
        f"rows={m['rows']} (canonical {m['canonical_rows']}) | schema v{m['schema_version']} | "
        f"ledger entries {len(m['sources'])} | shards {len(m['shards'])} "
        f"(referenced {len(m['referenced_files'])}, unreferenced {len(m['unreferenced_files'])})"
    )

    if args.publish:
        from huggingface_hub import HfApi

        token = args.token or os.environ.get("HF_TOKEN") or os.environ.get("CORPUS_HF_TOKEN")
        if not token:
            print("--publish needs a token (HF_TOKEN/CORPUS_HF_TOKEN or --token)", file=sys.stderr)
            return 2
        HfApi(token=token).upload_file(
            path_or_fileobj=str(path), path_in_repo="release_manifest.json", repo_id=REPO_ID, repo_type="dataset"
        )
        print("published release_manifest.json to HF")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
