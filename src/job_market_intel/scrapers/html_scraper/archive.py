"""Content-addressed raw-payload archive (CHG-002 / Batch A).

Every fetched posting's raw payload is written once to
``corpus_backup/raw/YYYY/MM/<source>/<sha256>.<ext>.zst`` and the same
relative path is returned for ``core.jobs.raw_html_ref``. Because the name is
a hash of the bytes, an identical re-scrape reuses the existing file instead of
writing a duplicate.

Archiving is strictly best-effort: a disk/permission/compression failure logs a
warning and returns ``None``; it never fails a scrape. Set
``RAW_ARCHIVE_ENABLED=0`` to disable, or ``RAW_ARCHIVE_ROOT`` to move the tree.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
from datetime import UTC, datetime

from loguru import logger

_DEFAULT_ROOT = "corpus_backup/raw"


def archive_enabled() -> bool:
    return os.environ.get("RAW_ARCHIVE_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


def archive_raw_payload(raw: str | bytes, source_code: str, *, ext: str = "html") -> str | None:
    """Compress and store one raw payload; return its relative path (or ``None``).

    Args:
        raw: The raw body (HTML text, JSON text, or bytes).
        source_code: Used as the per-source directory.
        ext: File extension before ``.zst`` (``html`` or ``json``).

    Returns:
        ``corpus_backup/raw/YYYY/MM/<source>/<sha256>.<ext>.zst`` on success,
        ``None`` when disabled or on any error.
    """
    if not archive_enabled():
        return None
    try:
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        digest = hashlib.sha256(data).hexdigest()
        now = datetime.now(UTC)
        root = pathlib.Path(os.environ.get("RAW_ARCHIVE_ROOT", _DEFAULT_ROOT))
        rel = pathlib.Path(f"{now:%Y}") / f"{now:%m}" / source_code / f"{digest}.{ext}.zst"
        out = root / rel
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            import zstandard as zstd

            out.write_bytes(zstd.ZstdCompressor(level=10).compress(data))
        ref = (pathlib.Path(_DEFAULT_ROOT) / rel).as_posix()
        if os.environ.get("RAW_ARCHIVE_ROOT"):
            ref = out.as_posix()
        return ref
    except Exception as exc:  # noqa: BLE001 - archiving must never fail a scrape
        logger.warning("raw archive failed for {}: {}", source_code, exc)
        return None
