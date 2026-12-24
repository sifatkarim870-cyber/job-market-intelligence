"""Recompute ``normalized_annual_*_usd`` + apply the P1.7 outlier rule.

P1.6 retired the hand-maintained ``_USD_CONVERSION_RATES`` dict; salary
normalization now resolves the newest row in ``salary.currency_exchange_rates``
with ``rate_date <= posting_date`` (see
``normalization.salary_standardization.resolve_rate_to_usd``), and this script
backfills every bounded salary row with a resolved currency against those
dated rates. P1.7 extends it with two steps:

1. **Deterministic currency remediation.** The P1.7 Computrabajo audit
   (2026-12-24) found four boards whose every stored bounded row used one
   mislabelled currency, with values at the home-currency scale:

   - ``bo_computrabajo_com``: 201 rows stored USD (-values are bolivianos)
   - ``cr_computrabajo_com``: 297 rows stored USD (-values are colones; the
     site config itself wrongly said USD)
   - ``py_computrabajo_com``: 215 rows stored USD (-values are guaranies)
   - ``pe_computrabajo_com``: 369 rows stored NULL (-values are soles; PEN had
     no ref.currencies row, so the lookup returned NULL)

   Those rows' currency_id is rewritten to the board's home currency
   (``CURRENCY_REMEDIATION``) and they are re-normalized against the dated
   rates fetched by ``scripts/sync_fx_rates.py --extra-currencies BOB,PEN,PYG``.
   Boards with genuinely mixed stored currencies (JSON-LD sometimes really
   publishes USD) are NOT touched.

2. **Outlier flags.** After normalization, every row whose normalized bound
   exceeds $1,000,000 gets ``is_salary_outlier = true`` and a closed-set
   ``salary_outlier_reason``; a final parity pass refreshes the flag straight
   from the stored normalized columns so the schema invariant can never
   silently drift (see ``migrations/add_salary_outlier_flags.sql``).

Rows without a ``pay_period`` or without a rate at/before their posting date,
and rows with no resolvable currency at all, are never guessed; they are
counted in the log and left as-is. Re-running is idempotent: rows whose
target state (currency, normalized values, flags) already matches are not
rewritten.

Usage:
    python scripts/backfill_salary_usd.py --dry-run
    python scripts/backfill_salary_usd.py --apply
Run the FX sync before the apply so the remediated currencies have rates:
    python scripts/sync_fx_rates.py --extra-currencies BOB,PEN,PYG --dry-run
    python scripts/sync_fx_rates.py --extra-currencies BOB,PEN,PYG --apply
"""

from __future__ import annotations

import argparse
import sys
from bisect import bisect_right
from datetime import date
from decimal import Decimal

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.db import get_engine
from job_market_intel.normalization.salary_standardization import (
    OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL,
    OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL,
    classify_salary_outlier,
    normalize_annual_salary,
)

BATCH = 1000
_CENTS = Decimal("0.01")

# P1.7 deterministic currency remediation (see module docstring for evidence).
CURRENCY_REMEDIATION: dict[str, str] = {
    "bo_computrabajo_com": "BOB",
    "cr_computrabajo_com": "CRC",
    "py_computrabajo_com": "PYG",
    "pe_computrabajo_com": "PEN",
}

_COMPUTRABAJO_SOURCES = frozenset(
    {
        "ar_computrabajo_com",
        "bo_computrabajo_com",
        "co_computrabajo_com",
        "cr_computrabajo_com",
        "do_computrabajo_com",
        "ec_computrabajo_com",
        "gt_computrabajo_com",
        "hn_computrabajo_com",
        "mx_computrabajo_com",
        "ni_computrabajo_com",
        "pa_computrabajo_com",
        "pe_computrabajo_com",
        "py_computrabajo_com",
        "sv_computrabajo_com",
        "uy_computrabajo_com",
        "ve_computrabajo_com",
    }
)

#: Over-$1M rows whose P1.7 measurement identified a unit/period parse
#: error (annual-scale figures parsed as hourly, winter-scale amounts parsed
#: as a different period, a 100x Toman/Rial slip, etc.) rather than a
#: genuine claim. ``*_careers`` sites are the applytojob family, whose
#: annual values arrive stamped ``unitText: HOUR``.
_PERIOD_MISLABEL_SOURCES = frozenset(
    {
        "jobbank",
        "talent_com",
        "hcareers",
        "builtin",
        "glints",
        "jobindex_dk",
        "jobup_ch",
        "nationalevacaturebank",
        "cyprusjobs",
        "arbeitsagentur_de",
        "jobkorea_kr",
        "werk_nl",
        "51job",
        "empleate_es",
        "helloworld_rs",
        "irantalent",
        "olx_uz",
    }
)


def _reason_hint(source_code: str) -> str | None:
    """Documented reason for a residual over-$1M row from this source.

    ``None`` selects the classifier default ``annualized_over_1m_usd``,
    meaning the over-threshold figure is taken at face value (already in
    the right currency/period, just large -- priced as documented).
    """
    if source_code in _PERIOD_MISLABEL_SOURCES or source_code.endswith("_careers"):
        return OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL
    if source_code in _COMPUTRABAJO_SOURCES:
        return OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL
    return None


def _same_value(current: object, new: float | None) -> bool:
    """True when the stored numeric already equals the recomputed value."""
    if current is None and new is None:
        return True
    if current is None or new is None:
        return False
    return Decimal(str(current)).quantize(_CENTS) == Decimal(str(new)).quantize(_CENTS)


class _RateResolver:
    """Newest ``rate_date <= posting_date`` lookup over an in-memory index.

    Mirrors ``resolve_rate_to_usd``'s SQL exactly (newest on-or-before,
    carry-forward), but built once per run so the backfill does not execute
    a per-row query for ~150k rows.
    """

    def __init__(self, rate_rows: list[tuple[int, date, Decimal]]) -> None:
        self._by_currency: dict[int, list[tuple[int, Decimal]]] = {}
        for currency_id, rate_date, rate_to_usd in rate_rows:
            self._by_currency.setdefault(int(currency_id), []).append(
                (int(rate_date.toordinal()), Decimal(rate_to_usd))
            )
        for dates in self._by_currency.values():
            dates.sort()

    def resolve(self, currency_id: int, posting_date: date) -> Decimal | None:
        pairs = self._by_currency.get(currency_id)
        if not pairs:
            return None
        idx = bisect_right([o for o, _ in pairs], int(posting_date.toordinal())) - 1
        if idx < 0:
            return None
        return pairs[idx][1]


def _load_bounded_rows(session: Session) -> list[tuple]:
    return session.execute(
        text(
            """
            SELECT s.job_id, s.posting_date, s.salary_min, s.salary_max,
                   s.pay_period, src.source_code, s.currency_id,
                   s.normalized_annual_min_usd, s.normalized_annual_max_usd,
                   s.is_salary_outlier, s.salary_outlier_reason
              FROM salary.job_salaries s
              JOIN core.jobs j ON j.job_id = s.job_id AND j.posting_date = s.posting_date
              JOIN ref.sources src ON src.source_id = j.source_id
             WHERE s.salary_min IS NOT NULL OR s.salary_max IS NOT NULL
             ORDER BY s.job_id, s.posting_date
            """
        )
    ).all()


def _currency_ids(session: Session, iso_codes: set[str]) -> dict[str, int]:
    if not iso_codes:
        return {}
    return {
        str(iso): int(currency_id)
        for currency_id, iso in session.execute(
            text("SELECT currency_id, iso_code FROM ref.currencies WHERE UPPER(iso_code) = ANY(:codes)"),
            {"codes": sorted(iso_codes)},
        ).all()
    }


def _plan_updates(
    session: Session,
    remapping: dict[str, int],
    rows: list[tuple],
    rates: _RateResolver,
) -> tuple[list[dict[str, object]], dict[str, int]]:
    """Build one full target state per remediated/re-normalizable bounded row.

    Idempotent by construction: a row is only queued for an UPDATE when its
    target ``(currency_id, normalized bounds, flag, reason)`` differs from
    the stored state. Reason hints come from :func:`_reason_hint`.
    """
    updates: list[dict[str, object]] = []
    stats = {
        "remapped_currency": 0,
        "renormalized": 0,
        "flagged": 0,
        "changed": 0,
        "unchanged": 0,
        "skipped_no_period": 0,
        "skipped_no_rate": 0,
        "skipped_no_currency": 0,
    }
    for (
        job_id,
        posting_date,
        salary_min,
        salary_max,
        pay_period,
        source_code,
        stored_currency_id,
        cur_min,
        cur_max,
        cur_flag,
        cur_reason,
    ) in rows:
        keep_currency_id = stored_currency_id
        remapped = CURRENCY_REMEDIATION.get(source_code)
        if remapped is not None:
            new_id = remapping[remapped]
            if new_id != stored_currency_id:
                keep_currency_id = new_id
                stats["remapped_currency"] += 1

        if keep_currency_id is None:
            stats["skipped_no_currency"] += 1
            continue
        if pay_period is None:
            stats["skipped_no_period"] += 1
            continue

        rate = rates.resolve(int(keep_currency_id), posting_date)
        if rate is None or rate <= 0:
            stats["skipped_no_rate"] += 1
            continue

        low, high = normalize_annual_salary(
            float(salary_min) if salary_min is not None else None,
            float(salary_max) if salary_max is not None else None,
            rate_to_usd=float(rate),
            pay_period=pay_period,
        )
        if low is None and high is None:
            stats["skipped_no_rate"] += 1
            continue
        stats["renormalized"] += 1

        flag, reason = classify_salary_outlier(
            low,
            high,
            reason_hint=_reason_hint(source_code),
        )
        if flag:
            stats["flagged"] += 1

        if (
            keep_currency_id == stored_currency_id
            and _same_value(cur_min, low)
            and _same_value(cur_max, high)
            and bool(cur_flag) == flag
            and (cur_reason or None) == reason
        ):
            stats["unchanged"] += 1
            continue

        stats["changed"] += 1
        updates.append(
            {
                "job_id": job_id,
                "posting_date": posting_date,
                "currency_id": keep_currency_id,
                "low": low,
                "high": high,
                "flag": flag,
                "reason": reason,
            }
        )
    return updates, stats


def _plan_parity(session: Session) -> list[dict[str, object]]:
    """Refresh flags straight from stored normalized columns.

    Independent of whether the main pass re-normalized a row, so the schema
    invariant (never an unflagged >$1M bound) cannot silently drift.
    """
    parity = session.execute(
        text(
            """
            SELECT s.job_id, s.posting_date, s.normalized_annual_min_usd,
                   s.normalized_annual_max_usd, s.is_salary_outlier,
                   s.salary_outlier_reason, src.source_code
              FROM salary.job_salaries s
              JOIN core.jobs j ON j.job_id = s.job_id AND j.posting_date = s.posting_date
              JOIN ref.sources src ON src.source_id = j.source_id
             WHERE s.normalized_annual_min_usd IS NOT NULL
                OR s.normalized_annual_max_usd IS NOT NULL
            """
        )
    ).all()
    parity_updates: list[dict[str, object]] = []
    for job_id, posting_date, n_min, n_max, cur_flag, cur_reason, source_code in parity:
        flag, reason = classify_salary_outlier(
            n_min,
            n_max,
            reason_hint=_reason_hint(source_code),
        )
        if bool(cur_flag) == flag and (cur_reason or None) == reason:
            continue
        parity_updates.append({"job_id": job_id, "posting_date": posting_date, "flag": flag, "reason": reason})
    logger.info(
        "parity pass: {:,} normalized rows checked; {:,} flag refreshes needed",
        len(parity),
        len(parity_updates),
    )
    return parity_updates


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
        remapping = _currency_ids(session, set(CURRENCY_REMEDIATION.values()))
        missing_currencies = set(CURRENCY_REMEDIATION.values()) - set(remapping)
        if missing_currencies:
            logger.error(
                "ref.currencies missing required remediation codes {}; apply the P1.7 migration first",
                sorted(missing_currencies),
            )
            return 1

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
        rows = _load_bounded_rows(session)
        if args.limit:
            rows = rows[: args.limit]

        rates = _RateResolver(
            session.execute(
                text(
                    "SELECT currency_id, rate_date, rate_to_usd "
                    "FROM salary.currency_exchange_rates ORDER BY currency_id, rate_date"
                )
            ).all()
        )

        updates, stats = _plan_updates(session, remapping, rows, rates)

        logger.info(
            "bounded rows: {:,}; remapped currency: {:,}; re-normalized: {:,}; flagged >$1M: {:,}; "
            "changed: {:,}; unchanged: {:,}; skipped no-period: {:,}; skipped no-rate: {:,}; "
            "skipped no-currency: {:,}; disclosed bounded NULL-currency rows (unmatched, untouched): {:,}",
            len(rows),
            stats["remapped_currency"],
            stats["renormalized"],
            stats["flagged"],
            stats["changed"],
            stats["unchanged"],
            stats["skipped_no_period"],
            stats["skipped_no_rate"],
            stats["skipped_no_currency"],
            null_currency_rows,
        )

        parity_updates = _plan_parity(session)

        if args.dry_run:
            logger.info("--dry-run: nothing written")
            return 0

        if parity_updates:
            for start in range(0, len(parity_updates), BATCH):
                chunk = parity_updates[start : start + BATCH]
                session.execute(
                    text(
                        "UPDATE salary.job_salaries SET "
                        "is_salary_outlier = :flag, salary_outlier_reason = :reason, updated_at = now() "
                        "WHERE job_id = :job_id AND posting_date = :posting_date"
                    ),
                    chunk,
                )
                session.commit()
            logger.info("parity: committed {:,} flag refreshes", len(parity_updates))

        for start in range(0, len(updates), BATCH):
            chunk = updates[start : start + BATCH]
            session.execute(
                text(
                    "UPDATE salary.job_salaries SET "
                    "currency_id = :currency_id, "
                    "normalized_annual_min_usd = :low, "
                    "normalized_annual_max_usd = :high, "
                    "is_salary_outlier = :flag, salary_outlier_reason = :reason, "
                    "updated_at = now() "
                    "WHERE job_id = :job_id AND posting_date = :posting_date"
                ),
                chunk,
            )
            session.commit()
            logger.info("committed {:,}/{:,} salary updates", min(start + BATCH, len(updates)), len(updates))

        violated = int(
            session.execute(
                text(
                    "SELECT count(*) FROM salary.job_salaries "
                    "WHERE GREATEST(COALESCE(normalized_annual_min_usd,0), "
                    "               COALESCE(normalized_annual_max_usd,0)) > 1000000 "
                    "  AND NOT is_salary_outlier"
                )
            ).scalar_one()
        )
        logger.info(
            "post-apply verification: {:,} rows with a normalized bound > $1,000,000 that are NOT flagged "
            "(schema CHECK would have rejected these writes if the rule were violated)",
            violated,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
