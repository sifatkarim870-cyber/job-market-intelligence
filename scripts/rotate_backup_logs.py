"""Bound the corpus sync log (P5.2).

``run_corpus_sync.cmd`` appends every stage's output to
``corpus_backup/logs/sync.log``, which had grown to 161 MB. This script is
called at the start of the wrapper: when the log exceeds ``max_bytes`` it
shifts ``sync.log.N`` archives (keeping the newest ``keep``) and starts a
fresh log for the current run.
"""

from __future__ import annotations

import os
import pathlib

NAME = "sync.log"
MAX_BYTES = 10 * 1024 * 1024
KEEP = 3

LOGDIR = pathlib.Path(os.environ.get("CORPUS_BACKUP_LOGS")) if os.environ.get("CORPUS_BACKUP_LOGS") else None
if LOGDIR is None:
    LOGDIR = pathlib.Path(r"D:\Research_Project\JobMarketAnalysisPlatform\DataBase\corpus_backup\logs")


def rotate(log_path: pathlib.Path, *, max_bytes: int = MAX_BYTES, keep: int = KEEP) -> bool:
    """Rotate ``log_path`` if it exceeds ``max_bytes``; True when rotated."""
    if not log_path.exists() or log_path.stat().st_size <= max_bytes:
        return False
    pathlib.Path(f"{log_path}.{keep}").unlink(missing_ok=True)  # drop the oldest archive
    for i in range(keep - 1, 0, -1):
        src = log_path if i == 1 else pathlib.Path(f"{log_path}.{i - 1}")
        if src.exists():
            src.replace(pathlib.Path(f"{log_path}.{i}"))
    log_path.write_text("", encoding="utf-8")
    return True


def main() -> int:
    log = LOGDIR / NAME
    rotated = rotate(log)
    print(f"sync.log rotation: rotated={rotated} size={log.stat().st_size if log.exists() else 0}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
