"""Fill ``normalized_annual_*_usd`` for rows whose currency has a known rate.

The rates in ``salary_standardization._USD_CONVERSION_RATES`` were added over
time, but rows written before a currency's rate existed kept NULL normalized
columns -- most visibly 36,965 Iranian IRT rows and 1,707 GEL rows. This is a
pure recomputation against the current table; currencies without a rate are
left NULL rather than guessed.

Usage:
    python scripts/backfill_salary_usd.py --dry-run
    python scripts/backfill_salary_usd.py --apply
"""

from __future__ import annotations

import argparse
import sys

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.db import get_engine
from job_market_intel.normalization.salary_standardization import (
    _USD_CONVERSION_RATES,
    normalize_annual_salary,
)

BATCH = 1000


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)
    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")

    engine = get_engine()
    with Session(engine) as session:
        rows = session.execute(
            text(
                """
                SELECT s.job_id, s.posting_date, s.salary_min, s.salary_max,
                       s.pay_period, cur.iso_code
                  FROM salary.job_salaries s
                  JOIN ref.currencies cur ON cur.currency_id = s.currency_id
                 WHERE (s.salary_min IS NOT NULL OR s.salary_max IS NOT NULL)
                   AND s.normalized_annual_min_usd IS NULL
                   AND s.normalized_annual_max_usd IS NULL
                   AND s.pay_period IS NOT NULL
                   AND cur.iso_code = ANY(:codes)
                 ORDER BY s.job_id
                """
            ),
            {"codes": sorted(_USD_CONVERSION_RATES)},
        ).all()
        if args.limit:
            rows = rows[: args.limit]

        updates = []
        for job_id, posting_date, salary_min, salary_max, pay_period, iso in rows:
            low, high = normalize_annual_salary(
                float(salary_min) if salary_min is not None else None,
                float(salary_max) if salary_max is not None else None,
                currency_iso_code=iso,
                pay_period=pay_period,
            )
            if low is None and high is None:
                continue
            updates.append(
                {
                    "job_id": job_id,
                    "posting_date": posting_date,
                    "low": low,
                    "high": high,
                }
            )

        logger.info(
            "candidates: {:,}; convertible: {:,}; skipped (no rate/period): {:,}",
            len(rows),
            len(updates),
            len(rows) - len(updates),
        )
        if args.dry_run:
            logger.info("--dry-run: nothing written")
            return 0

        for start in range(0, len(updates), BATCH):
            chunk = updates[start : start + BATCH]
            session.execute(
                text(
                    "UPDATE salary.job_salaries SET "
                    "normalized_annual_min_usd = :low, "
                    "normalized_annual_max_usd = :high, updated_at = now() "
                    "WHERE job_id = :job_id AND posting_date = :posting_date"
                ),
                chunk,
            )
            session.commit()
            logger.info("committed {:,}/{:,}", min(start + BATCH, len(updates)), len(updates))
    return 0


if __name__ == "__main__":
    sys.exit(main())
