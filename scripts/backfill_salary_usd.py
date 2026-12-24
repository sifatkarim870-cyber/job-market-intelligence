"""Recompute ``normalized_annual_*_usd`` from dated FX rates (P1.6).

P1.6 retired the hand-maintained ``salary_standardization._USD_CONVERSION_RATES``
dict. Salary normalization now resolves the newest row in
``salary.currency_exchange_rates`` with ``rate_date <= posting_date`` (see
``normalization.salary_standardization.resolve_rate_to_usd``), and this script
backfills every bounded salary row with a resolved currency against those
dated rates.

Scope: **all** salary rows with at least one bound and a non-null
``currency_id`` -- not only rows whose normalized columns are currently NULL.
Recomputing every row matters for two reasons:

    - rows normalized under the old static table may carry a different rate
      than the dated table's rate for their posting date; and
    - IRT rows were normalized with the Rial/USD rate applied to whole-Toman
      figures, which understated them by 10x (1 Toman = 10 Rial). The dated
      table includes the derived ``IRT = 10 * IRR`` rate.

Rows whose currency has no rate at/before their posting date, rows without a
``pay_period``, and rows with a NULL ``currency_id`` (disclosed amounts whose
cleaner could not resolve a currency) are never guessed; they are counted in
the log and left as-is. Re-running is idempotent: rows whose values already
match are not rewritten.

Usage:
    python scripts/backfill_salary_usd.py --dry-run
    python scripts/backfill_salary_usd.py --apply
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.db import get_engine
from job_market_intel.normalization.salary_standardization import normalize_annual_salary

BATCH = 1000
_CENTS = Decimal("0.01")


def _same_value(current: object, new: float | None) -> bool:
    """True when the stored numeric(12,2) already equals the recomputed value."""
    if current is None and new is None:
        return True
    if current is None or new is None:
        return False
    return Decimal(str(current)).quantize(_CENTS) == Decimal(str(new)).quantize(_CENTS)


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
        null_currency_rows = int(
            session.execute(
                text(
                    "SELECT count(*) FROM salary.job_salaries "
                    "WHERE salary_disclosed "
                    "  AND (salary_min IS NOT NULL OR salary_max IS NOT NULL) "
                    "  AND currency_id IS NULL"
                )
            ).scalar_one()
        )
        rows = session.execute(
            text(
                """
                SELECT s.job_id, s.posting_date, s.salary_min, s.salary_max,
                       s.pay_period, cur.iso_code, r.rate_to_usd,
                       s.normalized_annual_min_usd, s.normalized_annual_max_usd
                  FROM salary.job_salaries s
                  JOIN ref.currencies cur ON cur.currency_id = s.currency_id
                  LEFT JOIN LATERAL (
                      SELECT r.rate_to_usd
                        FROM salary.currency_exchange_rates r
                       WHERE r.currency_id = s.currency_id
                         AND r.rate_date <= s.posting_date
                       ORDER BY r.rate_date DESC
                       LIMIT 1
                  ) r ON TRUE
                 WHERE (s.salary_min IS NOT NULL OR s.salary_max IS NOT NULL)
                   AND s.currency_id IS NOT NULL
                 ORDER BY s.job_id, s.posting_date
                """
            )
        ).all()
        if args.limit:
            rows = rows[: args.limit]

        updates: list[dict[str, object]] = []
        recomputed = unchanged = skipped_no_rate = skipped_no_period = 0
        for job_id, posting_date, salary_min, salary_max, pay_period, _iso, rate, cur_min, cur_max in rows:
            if pay_period is None:
                skipped_no_period += 1
                continue
            if rate is None or rate <= 0:
                skipped_no_rate += 1
                continue
            low, high = normalize_annual_salary(
                float(salary_min) if salary_min is not None else None,
                float(salary_max) if salary_max is not None else None,
                rate_to_usd=float(rate),
                pay_period=pay_period,
            )
            if low is None and high is None:
                skipped_no_rate += 1
                continue
            recomputed += 1
            if _same_value(cur_min, low) and _same_value(cur_max, high):
                unchanged += 1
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
            "candidates: {:,} bounded rows with non-null currency; re-normalized: {:,}; "
            "changed: {:,}; unchanged: {:,}; skipped (no rate at/before posting_date): {:,}; "
            "skipped (no pay_period): {:,}; disclosed bounded rows with NULL currency (unmatched, untouched): {:,}",
            len(rows),
            recomputed,
            len(updates),
            unchanged,
            skipped_no_rate,
            skipped_no_period,
            null_currency_rows,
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
