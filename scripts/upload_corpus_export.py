"""Upload local corpus export bundles (from CI shard jobs) to Hugging Face in batched commits.

CI shard jobs write new-row Parquet shards + a ``manifest.jsonl`` locally
(``export_corpus_shards.py --local-out export_out``) and upload them as workflow
artifacts -- no Hugging Face credentials or API calls in the scrape jobs. This
script runs once in the workflow's ``export`` job:

* reads every ``manifest.jsonl`` under ``--export-dir``;
* reads ``_export_state.json`` from the dataset repo once (with 429 retry);
* commits the new shards **and** the updated ledger together in batches of
  ``--batch-files`` files. huggingface_hub sends preupload requests in batches of
  256 files, so a 9,000-file run costs a few dozen API calls instead of one
  preupload per source (which is what tripped the 1000-requests/5-minutes quota);
* retries 429/5xx responses with exponential backoff + jitter (honouring
  ``Retry-After`` when present) and exits non-zero if any batch still fails, so a
  lost export is visible and the workflow artifacts remain for a re-run.

Usage:
    python scripts/upload_corpus_export.py --export-dir export_bundles
"""

from __future__ import annotations

import argparse
import json
import pathlib
import random
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any, TypeVar

from loguru import logger

STATE_PATH = "_export_state.json"
DEFAULT_BATCH_FILES = 500
DEFAULT_MAX_ATTEMPTS = 8
INITIAL_WAIT_SECONDS = 5.0
MAX_WAIT_SECONDS = 180.0

T = TypeVar("T")


def _is_retryable(exc: BaseException) -> bool:
    """True for HF 429s and transient 5xx responses."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 429:
        return True
    if isinstance(status, int) and 500 <= status < 600:
        return True
    text = str(exc)
    return "429" in text and "Too Many Requests" in text


def _retry_delay(exc: BaseException, attempt: int) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), MAX_WAIT_SECONDS))
        except (TypeError, ValueError):
            pass
    backoff = min(MAX_WAIT_SECONDS, INITIAL_WAIT_SECONDS * (2 ** (attempt - 1)))
    return backoff * (1 + random.random() * 0.4)


def _with_retry(operation: Callable[[], T], description: str, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> T:
    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except Exception as exc:  # noqa: BLE001 - re-raised unless retryable
            if attempt >= max_attempts or not _is_retryable(exc):
                raise
            pause = _retry_delay(exc, attempt)
            logger.warning(
                "{}: Hugging Face rate limited (attempt {}/{}), retrying in {:.1f}s: {}",
                description,
                attempt,
                max_attempts,
                pause,
                exc,
            )
            time.sleep(pause)
    raise AssertionError("unreachable: retry loop must return or raise")


def read_state_strict(api: Any, repo_id: str) -> dict:
    """Read ``_export_state.json`` from the repo; only a missing file yields ``{}``.

    Unlike :func:`job_market_intel.corpus.read_state`, a transient failure is
    retried and then raised instead of silently returning an empty ledger that
    would overwrite every existing watermark on commit.
    """
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError

    def _download() -> str:
        return hf_hub_download(
            repo_id=repo_id,
            filename=STATE_PATH,
            repo_type="dataset",
            token=api.token,
            revision="main",
        )

    try:
        path = _with_retry(_download, "read _export_state.json")
    except EntryNotFoundError:
        return {}
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def collect_entries(export_root: pathlib.Path) -> list[dict[str, Any]]:
    """Read every manifest.jsonl under ``export_root`` and resolve each shard file."""
    entries: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for manifest in sorted(export_root.rglob("manifest.jsonl")):
        base = manifest.parent
        for lineno, line in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            rows = int(entry.get("rows") or 0)
            if rows <= 0:
                continue
            rel = entry.get("path")
            source = entry.get("source")
            state = entry.get("state")
            if not rel or not source or not isinstance(state, dict):
                raise ValueError(f"{manifest}:{lineno}: malformed manifest entry")
            local = base / rel
            if not local.is_file():
                raise FileNotFoundError(f"{manifest}:{lineno}: shard file missing: {local}")
            if source in seen:
                raise ValueError(f"duplicate source {source!r} in {manifest} and {seen[source]}")
            seen[source] = str(manifest)
            entry = dict(entry)
            entry["_local"] = str(local)
            entries.append(entry)
    return entries


def upload_entries(
    api: Any,
    repo_id: str,
    entries: list[dict[str, Any]],
    state: dict,
    tmp_dir: pathlib.Path,
    *,
    batch_files: int = DEFAULT_BATCH_FILES,
) -> dict[str, Any]:
    """Commit ``entries`` + updated ledger in batches; returns a summary dict.

    Each batch updates ``state`` for its own sources only after the commit that
    contains those shards succeeds, so the ledger never points at a shard that is
    not on the Hub.
    """
    from huggingface_hub import CommitOperationAdd

    summary: dict[str, Any] = {
        "sources": len(entries),
        "rows": sum(int(e["rows"]) for e in entries),
        "files": len(entries),
        "commits": 0,
        "errors": [],
    }
    batch_files = max(1, batch_files)
    chunks = [entries[i : i + batch_files] for i in range(0, len(entries), batch_files)]
    for idx, chunk in enumerate(chunks, 1):
        tentative = dict(state)
        for entry in chunk:
            tentative[entry["source"]] = entry["state"]
        state_file = tmp_dir / f"_export_state_chunk{idx}.json"
        state_file.write_text(json.dumps(tentative, indent=2, sort_keys=True), encoding="utf-8")
        message = (
            f"ci corpus export: {len(chunk)} source(s), {sum(int(e['rows']) for e in chunk):,} rows "
            f"(batch {idx}/{len(chunks)})"
        )

        def _commit(
            chunk: list[dict[str, Any]] = chunk,
            state_file: pathlib.Path = state_file,
            message: str = message,
        ) -> None:
            operations: list[Any] = [
                CommitOperationAdd(path_in_repo=e["path"], path_or_fileobj=e["_local"]) for e in chunk
            ]
            operations.append(CommitOperationAdd(path_in_repo=STATE_PATH, path_or_fileobj=str(state_file)))
            api.create_commit(repo_id=repo_id, repo_type="dataset", operations=operations, commit_message=message)

        try:
            _with_retry(_commit, f"commit batch {idx}/{len(chunks)} ({len(chunk)} files)")
        except Exception as exc:  # noqa: BLE001 - reported, caller exits non-zero
            summary["errors"].append(
                {"batch": idx, "sources": [e["source"] for e in chunk][:10], "error": f"{type(exc).__name__}: {exc}"}
            )
            logger.error("export batch {}/{} failed: {}", idx, len(chunks), exc)
            break
        state.clear()
        state.update(tentative)
        summary["commits"] += 1
        logger.info(
            "export batch {}/{} committed: {} source(s), {:,} rows",
            idx,
            len(chunks),
            len(chunk),
            sum(int(e["rows"]) for e in chunk),
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    from huggingface_hub import HfApi

    from job_market_intel.common.config import get_settings
    from job_market_intel.common.logger import configure_logging
    from job_market_intel.corpus import CorpusSettings, resolve_token

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-dir", default="export_bundles", help="directory containing shard bundles")
    parser.add_argument("--repo", help="override CORPUS_HF_REPO")
    parser.add_argument("--batch-files", type=int, default=DEFAULT_BATCH_FILES)
    parser.add_argument("--dry-run", action="store_true", help="list what would be committed, upload nothing")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(log_dir="logs", console_level=settings.log_level, file_level="DEBUG")

    export_root = pathlib.Path(args.export_dir)
    entries = collect_entries(export_root) if export_root.exists() else []
    total_rows = sum(int(e["rows"]) for e in entries)
    print(json.dumps({"found_sources": len(entries), "found_rows": total_rows}, indent=2), flush=True)
    if args.dry_run or not entries:
        print(json.dumps({"sources": len(entries), "rows": total_rows, "commits": 0, "errors": []}, indent=2))
        return 0

    corpus = CorpusSettings(**({"hf_repo": args.repo} if args.repo else {}))
    token = resolve_token(corpus)
    if not token:
        print("no HF token: set HF_TOKEN or CORPUS_HF_TOKEN", file=sys.stderr)
        return 1

    api = HfApi(token=token)
    state = read_state_strict(api, corpus.hf_repo)
    with tempfile.TemporaryDirectory(prefix="jmi_upload_") as tmp:
        summary = upload_entries(
            api,
            corpus.hf_repo,
            entries,
            state,
            pathlib.Path(tmp),
            batch_files=args.batch_files,
        )
    print(json.dumps(summary, indent=2))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
