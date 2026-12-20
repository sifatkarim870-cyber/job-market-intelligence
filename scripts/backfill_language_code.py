"""Fast parallel backfill for core.jobs.language_code where NULL.

Uses `normalization.translation.detect_language` (script-first + langdetect)
across a process pool and updates `core.jobs` in partition-pruned batches
keyed by `(job_id, posting_date)`.

Usage:
    python scripts/backfill_language_code.py --batch-size 10000 --workers 4
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from loguru import logger
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.db.engine import get_engine
from job_market_intel.normalization.translation import detect_language


def _detect_one(item: tuple[int, object, str, str]) -> tuple[int, object, str]:
    job_id, posting_date, title, desc = item
    probe = desc.strip() if desc and len(desc.strip()) >= 30 else f"{title or ''} {desc or ''}".strip()
    lang = detect_language(probe[:1000]) or "und"
    return (job_id, posting_date, lang)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=10000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-rows", type=int, default=0, help="0 = all remaining rows")
    args = parser.parse_args(argv)

    eng = get_engine()
    total_updated = 0
    t0 = time.monotonic()

    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        while True:
            limit = args.batch_size
            if args.max_rows > 0:
                remaining = args.max_rows - total_updated
                if remaining <= 0:
                    break
                limit = min(limit, remaining)

            with eng.connect() as conn:
                rows = conn.execute(
                    text(
                        """
                        SELECT j.job_id, j.posting_date, COALESCE(j.job_title, ''),
                               LEFT(COALESCE(d.description_clean, ''), 1000)
                        FROM core.jobs j
                        LEFT JOIN core.job_descriptions d
                          ON d.job_id = j.job_id AND d.posting_date = j.posting_date
                        WHERE j.language_code IS NULL
                        ORDER BY j.job_id
                        LIMIT :limit
                        """
                    ),
                    {"limit": limit},
                ).all()

            if not rows:
                break

            items = [(int(r[0]), r[1], str(r[2]), str(r[3])) for r in rows]
            detected = list(pool.map(_detect_one, items, chunksize=250))

            job_ids = [jid for jid, _, _ in detected]
            posting_dates = [pd for _, pd, _ in detected]
            langs = [lang for _, _, lang in detected]

            with eng.begin() as conn:
                conn.execute(
                    text(
                        """
                        UPDATE core.jobs j
                        SET language_code = v.lang
                        FROM unnest(
                            CAST(:job_ids AS bigint[]),
                            CAST(:posting_dates AS date[]),
                            CAST(:langs AS text[])
                        ) AS v(job_id, posting_date, lang)
                        WHERE j.job_id = v.job_id AND j.posting_date = v.posting_date
                        """
                    ),
                    {"job_ids": job_ids, "posting_dates": posting_dates, "langs": langs},
                )

            total_updated += len(detected)
            elapsed = time.monotonic() - t0
            rate = total_updated / elapsed if elapsed > 0 else 0
            logger.info("Updated {} rows ({:.1f} rows/s)", total_updated, rate)

    logger.info("language_code backfill complete: {} rows updated in {:.1f}s", total_updated, time.monotonic() - t0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
