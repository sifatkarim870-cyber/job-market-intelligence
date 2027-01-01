"""Phase 3.3: guarded pruning of unreferenced HF shard files.

The Hub ``shards/`` tree accumulates files the current release no longer
references (superseded full ``part-0`` snapshots, and obsolete increments).
This script deletes ONLY files that the current release manifest marks
``unreferenced`` AND passes every safety refusal inherited from the exporter
(export_corpus_to_hf.deletable_shards):

  1. non-zero corpus rows          -- an empty DB must never clean the corpus;
  2. source present in the release -- a source with no shards this release is
                                     never touched (transient read loss must
                                     not become permanent);
  3. never the current last_path   -- what the release points at stays put;
  4. nothing outside shards/**/*.parquet and nothing under non-shard trees.

Safe by default: ``--dry-run`` (default) only lists. ``--apply`` deletes via
the HF API in one commit. You should re-generate the manifest right after a
successful ``--full`` export, then run pruning: the manifest is the contract
for exactly what the release imports.

Usage:
    uv run python scripts/publish_release_manifest.py --pointer     # refresh
    uv run python scripts/prune_unreferenced_hf_shards.py            # dry-run
    uv run python scripts/prune_unreferenced_hf_shards.py --apply    # delete
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO_ID = "Shifat2110724169/job-market-intel-corpus"
REPO = pathlib.Path(__file__).resolve().parents[1]
REPORTS_DIR = REPO / "reports"
SHARD_TREES = {"shards"}


def _latest_manifest() -> pathlib.Path | None:
    found = sorted(REPORTS_DIR.glob("release_manifest_*.json"))
    return found[-1] if found else None


def build_delete_set(manifest: dict) -> tuple[list[str], list[str]]:
    """Return (delete_list, refused) applying the four safety refusals.

    ``manifest`` is the release manifest dict (see publish_release_manifest).
    ``unreferenced_files`` is the candidates; ``sources`` maps code ->
    last_path (currently referenced). Refusals:
      * rows == 0            -> nothing is safe;
      * a candidate outside shards/** -> never;
      * a candidate that is a source's current last_path -> never;
      * a candidate whose source_code is NOT in the manifest's sources
        (i.e. the source has no shard this release) -> never.
    """
    rows = int(manifest.get("rows") or 0)
    if rows <= 0:
        return [], list(manifest.get("unreferenced_files") or [])

    sources = manifest.get("sources") or {}
    referenced_paths = {entry.get("last_path") for entry in sources.values() if entry.get("last_path")}

    deletable: list[str] = []
    refused: list[str] = []
    for path in manifest.get("unreferenced_files") or []:
        if not path.endswith(".parquet") or path.split("/", 1)[0] not in SHARD_TREES:
            refused.append(path)
            continue
        if path in referenced_paths:
            refused.append(path)  # safety rule 3: current last_path never
            continue
        code = path.split("source=", 1)[1].split("/", 1)[0] if "source=" in path else None
        if code not in sources:
            refused.append(path)  # safety rule 2: source not in this release
            continue
        deletable.append(path)
    return sorted(deletable), sorted(refused)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=pathlib.Path, default=None, help="release manifest to use (default: latest)")
    ap.add_argument("--apply", action="store_true", help="delete from HF (default: dry-run)")
    ap.add_argument("--token", default=None)
    args = ap.parse_args(argv)

    manifest_path = args.manifest or _latest_manifest()
    if manifest_path is None or not manifest_path.exists():
        print("no release manifest found; run scripts/publish_release_manifest.py first", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    deletable, refused = build_delete_set(manifest)
    print(f"manifest: {manifest_path.name} (rows={manifest.get('rows')})")
    print(f"candidates unreferenced: {len(manifest.get('unreferenced_files') or [])}")
    print(f"safe to delete (dry_run={not args.apply}): {len(deletable)}")
    print(f"refused by safety rules: {len(refused)}")
    for p in deletable[:40]:
        print(f"  - {p}")
    if len(deletable) > 40:
        print(f"  ... and {len(deletable) - 40} more")

    if not args.apply:
        return 0 if deletable else 1

    if not deletable:
        print("nothing to delete")
        return 1
    token = args.token or os.environ.get("HF_TOKEN") or os.environ.get("CORPUS_HF_TOKEN")
    if not token:
        print("--apply needs a token (HF_TOKEN or --token)", file=sys.stderr)
        return 2
    from huggingface_hub import CommitOperationDelete, HfApi

    api = HfApi(token=token)
    ops = [CommitOperationDelete(path_in_repo=p, repo_type="dataset") for p in deletable]
    try:
        api.create_commit(
            repo_id=REPO_ID,
            operations=ops,
            repo_type="dataset",
            commit_message=f"Phase 3.3 guarded pruning: {len(deletable)} unreferenced shards",
        )
    except Exception as exc:  # noqa: BLE001
        print(f"commit failed (nothing deleted): {exc}", file=sys.stderr)
        return 1
    print(f"deleted {len(deletable)} shard files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
