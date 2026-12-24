"""Sync dated free USD FX rates into ``salary.currency_exchange_rates`` (P1.6).

Why this exists
---------------
Salary normalization used to read a hand-maintained in-code dict
(``salary_standardization._USD_CONVERSION_RATES``). P1.6 moves every
conversion onto dated rows keyed by ``(currency_id, rate_date)``, and
``normalization.salary_standardization.resolve_rate_to_usd`` joins a salary
row to the newest ``rate_date <= posting_date``. This script populates those
rows from free public historical FX feeds:

    - ``fawazahmed0/currency-api`` (via jsDelivr CDN, ``usd.min.json``) for
      dates from 2024-03-02 onward: a daily USD-base table covering every
      currency used in the corpus, including VES.
    - ``fxratesapi.com/historical?base=USD`` for earlier dates and as the
      fallback on dates the first feed did not publish (verified gaps:
      2025-12-10, 2026-08-19, 2026-12-03).
    - USD is the identity (rate 1.0), source ``identity: USD=1``.
    - IRT is derived from IRR because Iranian boards store whole Toman
      (1 Toman = 10 Rial): ``rate_to_usd = 10 / IRR_per_USD``, with a
      ``derived: IRT=10*IRR (<feed>)`` source label. Direct provider quotes
      for IRT do not exist.

Provider convention: both feeds return *units of currency per 1 USD*
(``eur: 0.9358`` on 2026-12-22 means 1 USD = 0.9358 EUR), so
``rate_to_usd = 1 / quote``. Every quote is converted with Decimal and
quantized to 16 decimal places, matching ``rate_to_usd numeric(28,16)``
(see ``migrations/add_fx_rate_source_and_precision.sql``).

What is populated
-----------------
For every distinct postable salary date <= today (dates that actually carry a
salary bound with a currency in ``salary.job_salaries``) plus today itself,
the script writes rows for **every currency used anywhere in**
``salary.job_salaries`` (all 94 at P1.6; not just the 62 that currently have
disclosed bounds). A currency the provider does not quote on a given date
(e.g. VES before it existed, ZWG in the 2010s) is simply skipped for that
date; carry-forward covers it from the newest earlier row. Before writing,
the script checks that every ``(currency_id, posting_date)`` pair on a
bounded salary row has at least one rate row at or before its posting date.
Rows whose currency is NULL cannot be resolved by any FX table and are
reported separately for the P1.6 report.

Idempotent: existing ``(currency_id, rate_date)`` rows are updated in place;
identical rows are left untouched (and skipped in the write batch). Run after
the schema migration so the ``source`` column exists.

Usage:
    python scripts/sync_fx_rates.py --dry-run
    python scripts/sync_fx_rates.py --apply
    python scripts/sync_fx_rates.py --apply --workers 8
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.db import get_engine

#: First date the Fawazahmed0 currency-api publishes daily files for. Before
#: this the historical feed is the source (its archive reaches back to 2010,
#: the earliest posting date in the corpus).
FAWAZ_START = date(2024, 3, 2)

FAWAZ_URL = "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{d}/v1/currencies/usd.min.json"
FXRATES_URL = "https://api.fxratesapi.com/historical?date={d}&base=USD"

SOURCE_FAWAZ = "fawazahmed0/currency-api"
SOURCE_FXRATES = "fxratesapi.com/historical"
SOURCE_USD = "identity: USD=1"

#: Matches salary.currency_exchange_rates.rate_to_usd numeric(28,16).
RATE_QUANTUM = Decimal("0.0000000000000001")

#: Iranian boards store whole Toman: 1 Toman (IRT) = 10 Rial (IRR).
IRT_IRR_MULTIPLIER = Decimal(10)

#: Inserts/updates committed per database round-trip.
WRITE_BATCH = 5000


@dataclass(frozen=True)
class RateRow:
    """One dated FX row ready for ``salary.currency_exchange_rates``."""

    currency_id: int
    iso_code: str
    rate_date: date
    rate_to_usd: Decimal
    source: str


@dataclass(frozen=True)
class DayFetch:
    """Outcome of fetching one rate date from the provider chain."""

    rate_date: date
    source: str | None
    rates_per_usd: dict[str, Decimal]
    error: str | None = None


def fetch_json(url: str, *, attempts: int = 5, timeout: float = 30.0) -> Any:
    """GET ``url`` and decode JSON, retrying transient failures with backoff.

    HTTP 404 is raised immediately: both feeds use it to mean "no file for
    this date" (a weekend/holiday/provider gap), and retrying wastes time.
    429/5xx/network errors retry ``attempts`` times with exponential backoff.
    """
    delay = 1.0
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "job-market-intel-fx-sync/1.0"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 or attempt == attempts - 1:
                raise
        except Exception:
            if attempt == attempts - 1:
                raise
        time.sleep(delay)
        delay = min(delay * 2.0, 30.0)
    raise AssertionError("unreachable: retry loop must return or raise")


def _positive_decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except Exception:
        return None
    return number if number.is_finite() and number > 0 else None


def parse_fawaz(payload: Mapping[str, Any], expected_date: date) -> dict[str, Decimal] | None:
    """Parse a Fawaz USD-base JSON file into ``ISO -> units per USD``.

    Returns ``None`` if the payload is malformed, carries an unexpected date,
    or has no usable quotes. Keys are upper-cased for uniform consumption.
    """
    if not isinstance(payload, Mapping):
        return None
    payload_date = payload.get("date")
    if payload_date is not None and str(payload_date) != expected_date.isoformat():
        return None
    usd = payload.get("usd")
    if not isinstance(usd, Mapping):
        return None
    rates: dict[str, Decimal] = {}
    for code, raw in usd.items():
        number = _positive_decimal(raw)
        if number is not None:
            rates[str(code).upper()] = number
    if not rates:
        return None
    rates.setdefault("USD", Decimal(1))
    return rates


def parse_fxratesapi(payload: Mapping[str, Any], expected_date: date) -> dict[str, Decimal] | None:
    """Parse an fxratesapi USD-base historical response into ``ISO -> units per USD``."""
    if not isinstance(payload, Mapping) or payload.get("success") is False:
        return None
    if str(payload.get("base", "USD")).upper() != "USD":
        return None
    payload_date = payload.get("date")
    if payload_date is not None and str(payload_date)[:10] != expected_date.isoformat():
        return None
    rates_payload = payload.get("rates")
    if not isinstance(rates_payload, Mapping):
        return None
    rates: dict[str, Decimal] = {"USD": Decimal(1)}
    for code, raw in rates_payload.items():
        number = _positive_decimal(raw)
        if number is not None:
            rates[str(code).upper()] = number
    return rates if len(rates) > 1 else None


def fetch_day_rates(
    day: date,
    *,
    fetch_json_fn: Callable[[str], Any] = fetch_json,
) -> DayFetch:
    """Fetch one date's ``units per USD`` quotes from the provider chain.

    Dates >= ``FAWAZ_START`` try Fawaz first (CDN) and fall back to
    fxratesapi on a missing/invalid file or request failure. Earlier dates use
    fxratesapi directly. A failed day is returned with ``source=None`` and an
    error string; the caller decides whether coverage is still satisfied via
    carry-forward from earlier stored dates.
    """
    errors: list[str] = []
    if day >= FAWAZ_START:
        try:
            payload = fetch_json_fn(FAWAZ_URL.format(d=day.isoformat()))
            parsed = parse_fawaz(payload, day)
            if parsed:
                return DayFetch(day, SOURCE_FAWAZ, parsed)
            errors.append("fawaz: empty or mismatched payload")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                errors.append(f"fawaz: HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001 - fall back to the other feed
            errors.append(f"fawaz: {type(exc).__name__}: {exc}")

    try:
        payload = fetch_json_fn(FXRATES_URL.format(d=day.isoformat()))
        parsed = parse_fxratesapi(payload, day)
        if parsed:
            return DayFetch(day, SOURCE_FXRATES, parsed)
        errors.append("fxratesapi: empty or mismatched payload")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            errors.append(f"fxratesapi: HTTP {exc.code}")
        elif not errors:
            errors.append("fxratesapi: HTTP 404")
    except Exception as exc:  # noqa: BLE001 - recorded in the DayFetch error
        errors.append(f"fxratesapi: {type(exc).__name__}: {exc}")

    return DayFetch(day, None, {}, "; ".join(errors) or "no rates")


def quantize_rate(value: Decimal) -> Decimal:
    """Round a positive rate to the 16 decimal places the column stores."""
    return value.quantize(RATE_QUANTUM, rounding=ROUND_HALF_UP)


def build_rate_rows(
    day: date,
    source: str,
    rates_per_usd: Mapping[str, Decimal],
    currencies: Mapping[str, int],
) -> list[RateRow]:
    """Convert one day's ``units per USD`` quotes into rows for used currencies.

    ``currencies`` maps upper-case ISO code -> ``ref.currencies.currency_id``.
    Rules:
      - USD always gets rate 1.0 with source ``identity: USD=1``.
      - IRT is derived from the day's IRR quote: ``10 / IRR_per_USD`` (Iranian
        boards store whole Toman; 1 Toman = 10 Rial), source labelled derived.
      - Every other currency with a positive quote gets ``1 / quote``.
      - Currencies absent from the day's feed (e.g. VES before it existed)
        produce no row for that date; carry-forward covers later lookup.
    """
    rows: list[RateRow] = []
    irr_per_usd = rates_per_usd.get("IRR")
    for iso_code in sorted(currencies):
        currency_id = currencies[iso_code]
        if iso_code == "USD":
            rows.append(RateRow(currency_id, iso_code, day, Decimal("1.0000000000000000"), SOURCE_USD))
        elif iso_code == "IRT":
            if irr_per_usd is None or irr_per_usd <= 0:
                continue
            rate = quantize_rate(IRT_IRR_MULTIPLIER / irr_per_usd)
            if rate > 0:
                rows.append(RateRow(currency_id, iso_code, day, rate, f"derived: IRT=10*IRR ({source})"))
        else:
            quote = rates_per_usd.get(iso_code)
            if quote is None or quote <= 0:
                continue
            rate = quantize_rate(Decimal(1) / quote)
            if rate > 0:
                rows.append(RateRow(currency_id, iso_code, day, rate, source))
    return rows


def find_uncovered_pairs(
    rate_dates_by_currency: Mapping[int, Iterable[date]],
    required_pairs: Iterable[tuple[int, date]],
) -> list[tuple[int, date]]:
    """Return required ``(currency_id, posting_date)`` pairs with no rate <= date.

    With carry-forward lookup, a pair is covered iff at least one stored rate
    date for its currency is on or before the posting date -- equivalently,
    the currency's earliest stored rate date is <= posting_date.
    """
    earliest: dict[int, date] = {}
    for currency_id, dates in rate_dates_by_currency.items():
        dates_list = list(dates)
        if dates_list:
            earliest[currency_id] = min(dates_list)
    gaps: list[tuple[int, date]] = []
    for currency_id, posting_date in required_pairs:
        first = earliest.get(currency_id)
        if first is None or first > posting_date:
            gaps.append((currency_id, posting_date))
    return sorted(gaps)


def _load_targets(
    session: Session,
    extra_currencies: Sequence[str] = (),
) -> tuple[dict[str, int], list[date], list[tuple[int, date]], int]:
    """Read used currencies, target dates, required pairs and null-currency count.

    ``extra_currencies`` (ISO codes, e.g. BOB/PEN/PYG just added to
    ``ref.currencies`` by the P1.7 migration but not yet attached to any
    salary row) are included in the currency map so the sync writes dated
    rates for them too -- a remediation backfill that only relabels stored
    rows *after* rates exist needs the rates first. Pairs/dates still come
    from the salary rows that exist today, which already span every posting
    date in the corpus.
    """
    currencies = {
        str(iso): int(currency_id)
        for currency_id, iso in session.execute(
            text(
                "SELECT DISTINCT cur.currency_id, cur.iso_code "
                "FROM salary.job_salaries s "
                "JOIN ref.currencies cur ON cur.currency_id = s.currency_id "
                "WHERE s.currency_id IS NOT NULL ORDER BY cur.iso_code"
            )
        ).all()
    }
    if extra_currencies:
        extras = {
            str(iso): int(currency_id)
            for currency_id, iso in session.execute(
                text("SELECT currency_id, iso_code FROM ref.currencies WHERE UPPER(iso_code) = ANY(:codes)"),
                {"codes": [code.upper() for code in extra_currencies]},
            ).all()
        }
        missing = sorted({code.upper() for code in extra_currencies} - set(extras))
        if missing:
            raise SystemExit(
                f"—extra-currencies references codes with no ref.currencies row: {', '.join(missing)}; "
                "apply migrations/add_latam_currencies.sql first"
            )
        currencies.update(extras)
    required_pairs = [
        (int(currency_id), posting_date)
        for currency_id, posting_date in session.execute(
            text(
                "SELECT DISTINCT s.currency_id, s.posting_date "
                "FROM salary.job_salaries s "
                "WHERE s.currency_id IS NOT NULL "
                "  AND (s.salary_min IS NOT NULL OR s.salary_max IS NOT NULL)"
            )
        ).all()
    ]
    posting_dates = {posting_date for _, posting_date in required_pairs}
    today = date.today()
    target_dates = sorted(d for d in (posting_dates | {today}) if d <= today)
    null_currency_rows = int(
        session.execute(
            text(
                "SELECT count(*) FROM salary.job_salaries "
                "WHERE salary_disclosed AND (salary_min IS NOT NULL OR salary_max IS NOT NULL) "
                "  AND currency_id IS NULL"
            )
        ).scalar_one()
    )
    return currencies, target_dates, required_pairs, null_currency_rows


def _load_existing(session: Session) -> tuple[dict[tuple[int, date], tuple[Decimal, str]], dict[int, set[date]]]:
    """Load existing FX rows as a lookup keyed by (currency_id, rate_date)."""
    existing: dict[tuple[int, date], tuple[Decimal, str]] = {}
    dates_by_currency: dict[int, set[date]] = {}
    for currency_id, rate_date, rate_to_usd, source in session.execute(
        text("SELECT currency_id, rate_date, rate_to_usd, source FROM salary.currency_exchange_rates")
    ).all():
        key = (int(currency_id), rate_date)
        existing[key] = (Decimal(rate_to_usd), str(source))
        dates_by_currency.setdefault(int(currency_id), set()).add(rate_date)
    return existing, dates_by_currency


def _upsert_rows(session: Session, rows: Sequence[RateRow]) -> None:
    statement = text(
        "INSERT INTO salary.currency_exchange_rates (currency_id, rate_date, rate_to_usd, source) "
        "VALUES (:currency_id, :rate_date, :rate_to_usd, :source) "
        "ON CONFLICT (currency_id, rate_date) DO UPDATE SET "
        "rate_to_usd = EXCLUDED.rate_to_usd, source = EXCLUDED.source"
    )
    for start in range(0, len(rows), WRITE_BATCH):
        chunk = rows[start : start + WRITE_BATCH]
        session.execute(
            statement,
            [
                {
                    "currency_id": row.currency_id,
                    "rate_date": row.rate_date,
                    "rate_to_usd": row.rate_to_usd,
                    "source": row.source,
                }
                for row in chunk
            ],
        )
        session.commit()
        logger.info("committed {:,}/{:,} rate rows", min(start + WRITE_BATCH, len(rows)), len(rows))


def sync(currencies: Mapping[str, int], target_dates: Sequence[date], *, workers: int = 8) -> list[DayFetch]:
    """Fetch every target date concurrently; returns one DayFetch per date."""
    results: dict[date, DayFetch] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(fetch_day_rates, day): day for day in target_dates}
        done = 0
        for future in concurrent.futures.as_completed(futures):
            day = futures[future]
            results[day] = future.result()
            done += 1
            if done % 100 == 0 or done == len(target_dates):
                logger.info("fetched {}/{} target dates", done, len(target_dates))
    return [results[day] for day in sorted(results)]


def _build_rows_from_fetches(
    fetched: Sequence[DayFetch],
    failed: Sequence[DayFetch],
    currencies: Mapping[str, int],
) -> list[RateRow]:
    """Turn successful day fetches into quantized RateRow objects."""
    rows: list[RateRow] = []
    for day in fetched:
        if day.source is not None:
            rows.extend(build_rate_rows(day.rate_date, day.source, day.rates_per_usd, currencies))
    logger.info(
        "fetched {} / {} dates successfully; built {:,} rate rows across {} currencies",
        len(fetched) - len(failed),
        len(fetched),
        len(rows),
        len({row.currency_id for row in rows}),
    )
    return rows


def _merge_dates(
    existing_dates: Mapping[int, Iterable[date]],
    rows: Sequence[RateRow],
) -> dict[int, set[date]]:
    """Union stored rate dates with the dates present in newly built rows."""
    combined = {cid: set(dates) for cid, dates in existing_dates.items()}
    for row in rows:
        combined.setdefault(row.currency_id, set()).add(row.rate_date)
    return combined


def _classify_changes(
    rows: Sequence[RateRow],
    existing: Mapping[tuple[int, date], tuple[Decimal, str]],
) -> tuple[list[RateRow], int, int, int, dict[str, int]]:
    """Split proposed rows into insert/update (to write) and unchanged."""
    inserts = updates = unchanged = 0
    changed: list[RateRow] = []
    sources: dict[str, int] = {}
    for row in rows:
        prior = existing.get((row.currency_id, row.rate_date))
        if prior is None:
            inserts += 1
            changed.append(row)
        elif prior != (row.rate_to_usd, row.source):
            updates += 1
            changed.append(row)
        else:
            unchanged += 1
        sources[row.source] = sources.get(row.source, 0) + 1
    return changed, inserts, updates, unchanged, sources


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="fetch and verify coverage, write nothing")
    parser.add_argument("--apply", action="store_true", help="upsert the fetched rate rows")
    parser.add_argument("--workers", type=int, default=8, help="concurrent date fetches (default 8)")
    parser.add_argument(
        "--extra-currencies",
        default="",
        help="comma-separated ISO codes to rate even when no salary row uses them yet "
        "(P1.7: BOB,PEN,PYG for the Computrabajo currency remediation)",
    )
    args = parser.parse_args(argv)
    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")
    if args.dry_run and args.apply:
        parser.error("pass only one of --dry-run / --apply")
    extra_currencies = tuple(code.strip().upper() for code in args.extra_currencies.split(",") if code.strip())

    engine = get_engine()
    with Session(engine) as session:
        currencies, target_dates, required_pairs, null_currency_rows = _load_targets(session, extra_currencies)
        existing, existing_dates = _load_existing(session)

    logger.info(
        "targets: {} used currencies{}, {} rate dates <= {}, {:,} required (currency, posting_date) pairs; "
        "{:,} disclosed bounded rows with NULL currency are out of FX reach",
        len(currencies),
        f" (incl. extras {', '.join(extra_currencies)})" if extra_currencies else "",
        len(target_dates),
        date.today(),
        len(required_pairs),
        null_currency_rows,
    )
    if not target_dates:
        logger.warning("no target dates to fetch")
        return 0

    fetched = sync(currencies, target_dates, workers=args.workers)
    failed = [day for day in fetched if day.source is None]
    for day in failed:
        logger.warning("no rates fetched for {}: {}", day.rate_date, day.error)
    rows = _build_rows_from_fetches(fetched, failed, currencies)

    combined_dates = _merge_dates(existing_dates, rows)
    gaps = find_uncovered_pairs(combined_dates, required_pairs)
    if gaps:
        iso_by_id = {cid: iso for iso, cid in currencies.items()}
        sample = ", ".join(f"{iso_by_id.get(cid, cid)}@{d}" for cid, d in gaps[:20])
        logger.error(
            "coverage gaps: {:,} required (currency, posting_date) pairs have no rate on/before date: {}",
            len(gaps),
            sample,
        )
        return 1
    logger.info("coverage OK: every required (currency, posting_date) pair has a dated rate at or before it")

    changed, inserts, updates, unchanged, sources = _classify_changes(rows, existing)
    logger.info(
        "plan: {:,} inserts, {:,} updates, {:,} unchanged; existing rows in table {:,}",
        inserts,
        updates,
        unchanged,
        len(existing),
    )
    logger.info("sources: {}", dict(sorted(sources.items())))
    if rows:
        logger.info(
            "date range in built rows: {} .. {}", min(r.rate_date for r in rows), max(r.rate_date for r in rows)
        )

    if args.dry_run:
        logger.info("--dry-run: nothing written")
        return 0

    if changed:
        with Session(engine) as session:
            _upsert_rows(session, changed)
    logger.info("applied: {:,} rows inserted/updated ({:,} unchanged left alone)", len(changed), unchanged)
    return 0


if __name__ == "__main__":
    sys.exit(main())
