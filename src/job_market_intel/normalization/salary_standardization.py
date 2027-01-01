"""Salary/currency normalization (Step 27; dated FX in P1.6; outliers in P1.7).

Where this fits: the design doc's own words on ``salary.job_salaries`` --
"``normalized_annual_min_usd``/``normalized_annual_max_usd``: computed --
converted + annualized, for cross-job comparison." Confirmed against the
real codebase before writing a line of this (same discipline Step 25/26
started with): unlike company resolution and skill extraction,
``db.job_repository.save_cleaned_job`` was *already* writing
``salary_min``/``salary_max``/``salary_disclosed``/``currency_id``/``pay_period``
into ``salary.job_salaries`` on both insert and update. What was actually
missing, confirmed by reading that function directly rather than assuming
either way:

    - ``normalized_annual_min_usd``/``max_usd`` were never computed --
      always left NULL.
    - ``salary.salary_history`` was never written to at all, on insert or
      update -- a re-scrape that changed a job's salary silently
      overwrote the only record of the previous value, with no audit
      trail. This cuts against the design doc's own stated principle
      ("immutable history everywhere it matters ... is what makes any
      time-series or causal claim ... reproducible") for exactly this
      table.

Dated exchange rates (P1.6)
---------------------------
Originally this module carried a hand-maintained static
``_USD_CONVERSION_RATES`` dict (one mid-market rate per currency, dated only
by comment). That dict is retired. Rates now live in
``salary.currency_exchange_rates`` as dated rows ``(currency_id, rate_date,
rate_to_usd, source)``, populated by ``scripts/sync_fx_rates.py`` from free
public daily feeds:

    - ``fawazahmed0/currency-api`` for dates from 2024-03-02 onward (direct
      USD quotes for every used currency, including VES);
    - ``fxratesapi.com/historical`` for earlier dates (and as fallback on the
      few dates the first feed did not publish);
    - USD is the identity (``rate_to_usd = 1.0``);
    - IRT (Iranian Toman, stored whole by the Iranian boards; 1 Toman = 10
      Rial) is derived from the provider's IRR quote as
      ``rate_to_usd = 10 / IRR_per_USD`` and labelled as derived in
      ``source``.

``resolve_rate_to_usd`` performs the date-aware lookup against the table:

    SELECT rate_to_usd
      FROM salary.currency_exchange_rates
     WHERE currency_id = :currency_id
       AND rate_date <= :posting_date
     ORDER BY rate_date DESC
     LIMIT 1

i.e. the newest rate on or before the posting date. Carry-forward covers
weekends, holidays, the few source gaps, and future-dated postings whose date
has no published rate yet; a posting older than every stored rate for its
currency resolves to no rate and stays unnormalized with a logged warning --
never a guessed conversion. ``normalize_annual_salary`` itself stays a pure
function: the caller resolves the dated rate and passes ``rate_to_usd``.

Pay-period annualization
------------------------
None of the three original feed sources captures pay period explicitly
(when this module was written: no ``pay_period`` field existed on
``CleanedJob`` or on any raw model), so ``job_repository`` defaulted those
sources' ``salary.job_salaries.pay_period`` to ``'yearly'`` on the
assumption that all three report full-time-equivalent annual figures.
That assumption is reasonable for these three sources specifically
(RemoteOK's own docs describe its salary fields as annual; Remotive's
free-text parser only matches whole-dollar range strings typical of
annual tech-salary postings; WWR has no salary at all) but it is an
assumption, not a fact this module can verify.

Sources that know their own cadence populate ``CleanedJob.pay_period``
for real (MyJob.mu: monthly MUR ranges; Reed: ``salaryType``), and
``job_repository`` passes that value straight through -- the earlier
``_ASSUMED_PAY_PERIOD`` literal no longer exists (see job_repository.py's
module docstring).

This module's annualization table covers every ``pay_period`` value the
schema's own CHECK constraint allows (``hourly``, ``daily``, ``weekly``,
``monthly``, ``yearly``) using standard full-time-equivalent multipliers,
so the day a source that reports a different pay period arrives, only
that source's cleaner needs to start populating a real pay-period value --
this function already handles it correctly.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

#: Full-time-equivalent multipliers to annualize a salary figure, keyed by
#: every ``pay_period`` value the schema's CHECK constraint
#: (``ck_job_salaries_pay_period`` / ``ck_salary_history_pay_period``)
#: allows. Standard FTE assumptions: 2,080 hours/year (40hr week x 52),
#: 260 working days/year (5-day week x 52), 52 weeks/year, 12 months/year.
_ANNUALIZATION_MULTIPLIERS: dict[str, float] = {
    "hourly": 2080.0,
    "daily": 260.0,
    "weekly": 52.0,
    "monthly": 12.0,
    "yearly": 1.0,
}

# P1.7 salary-outlier rule
# ------------------------
# A salary row is an outlier when either normalized annual bound exceeds
# this threshold. Persisted on ``salary.job_salaries`` as
# ``is_salary_outlier`` + ``salary_outlier_reason`` (see
# ``migrations/add_salary_outlier_flags.sql``); the schema also enforces the
# same rule in SQL (``ck_job_salaries_outlier_flagged_above_1m``), so a row
# above the threshold can never be silently unflagged. Reasons are
# constrained to the closed set below; ``suspected_currency_mislabel`` /
# ``suspected_period_mislabel`` are assigned only by the P1.7 remediation
# backfill (``scripts/backfill_salary_usd.py``) where source-level evidence
# shows a board's values are local-currency/hourly-scale but were stored as
# USD/yearly -- flagging rather than silently capping preserves the raw
# figure for review.
SALARY_OUTLIER_THRESHOLD_USD = Decimal("1_000_000")

OUTLIER_REASON_ANNUALIZED_OVER_1M = "annualized_over_1m_usd"
OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL = "suspected_currency_mislabel"
OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL = "suspected_period_mislabel"

_SALARY_OUTLIER_REASONS = frozenset(
    {
        OUTLIER_REASON_ANNUALIZED_OVER_1M,
        OUTLIER_REASON_SUSPECTED_CURRENCY_MISLABEL,
        OUTLIER_REASON_SUSPECTED_PERIOD_MISLABEL,
    }
)


def classify_salary_outlier(
    normalized_min_usd: int | float | Decimal | None,
    normalized_max_usd: int | float | Decimal | None,
    *,
    reason_hint: str | None = None,
) -> tuple[bool, str | None]:
    """Classify normalized salary bounds against the P1.7 $1M threshold.

    Rule (also enforced by the schema):
        ``max(normalized_min_usd, normalized_max_usd) > 1,000,000``
        ``   => is_salary_outlier`` with a documented reason.

    The reason defaults to ``annualized_over_1m_usd``; the remediation
    backfill passes ``suspected_currency_mislabel``/``suspected_period_mislabel``
    where source-level evidence identified the over-threshold value as a
    currency/period labelling bug rather than a genuine claim. Unknown hints
    fall back to the default so the flag still satisfies the schema
    flag/reason consistency constraint. Rows with no normalized bounds are
    never outliers.

    Returns:
        ``(is_salary_outlier, salary_outlier_reason)``.
    """
    if normalized_min_usd is None and normalized_max_usd is None:
        return False, None
    highest = max(float(v) for v in (normalized_min_usd, normalized_max_usd) if v is not None)
    if highest <= float(SALARY_OUTLIER_THRESHOLD_USD):
        return False, None
    reason = reason_hint if reason_hint in _SALARY_OUTLIER_REASONS else OUTLIER_REASON_ANNUALIZED_OVER_1M
    return True, reason


def salary_is_valid(
    *,
    salary_disclosed: bool,
    normalized_min_usd: int | float | Decimal | None,
    normalized_max_usd: int | float | Decimal | None,
    is_salary_outlier: bool,
) -> bool:
    """Phase 1.1 quarantine predicate: is this salary part of the usable kernel?

    ``True`` only for a disclosed salary whose normalized USD bounds are BOTH
    strictly positive and which is not outlier-flagged. This must mirror
    ``migrations/add_salary_validity_flag.sql`` and the ``is_salary_valid``
    CHECK constraint exactly; every write path stores the flag so consumers can
    filter ``WHERE is_salary_valid`` without re-checking the predicate.
    """
    return bool(
        salary_disclosed
        and normalized_min_usd is not None
        and normalized_max_usd is not None
        and normalized_min_usd > 0
        and normalized_max_usd > 0
        and not is_salary_outlier
    )


def resolve_rate_to_usd(
    session: Session,
    currency_id: int | None,
    posting_date: date | None,
) -> float | None:
    """Resolve the newest dated USD conversion rate on or before ``posting_date``.

    Reads ``salary.currency_exchange_rates`` keyed by ``(currency_id, rate_date)``.
    The lookup is a carry-forward join: a posting dated on a weekend, holiday,
    provider gap or future date uses the most recent published rate dated on or
    before that posting date.

    Args:
        session: Active SQLAlchemy session.
        currency_id: ``ref.currencies.currency_id`` for the salary row, or
            ``None`` when the cleaner could not resolve a currency.
        posting_date: The salary row's posting date (partition key), or
            ``None`` if unavailable.

    Returns:
        ``rate_to_usd`` as a float, or ``None`` when the currency is unknown or
        no rate row exists at or before ``posting_date``. A ``None`` return is
        an honest missing rate, not an error: the caller leaves the normalized
        columns NULL rather than guessing.
    """
    if currency_id is None or posting_date is None:
        return None
    row = session.execute(
        text(
            "SELECT rate_to_usd FROM salary.currency_exchange_rates "
            "WHERE currency_id = :currency_id AND rate_date <= :posting_date "
            "ORDER BY rate_date DESC LIMIT 1"
        ),
        {"currency_id": currency_id, "posting_date": posting_date},
    ).scalar()
    if row is None:
        return None
    return float(row)


def normalize_annual_salary(
    salary_min: int | float | Decimal | None,
    salary_max: int | float | Decimal | None,
    *,
    rate_to_usd: int | float | Decimal | None,
    pay_period: str,
) -> tuple[float | None, float | None]:
    """Convert a raw (min, max) salary pair into annualized USD figures.

    Maps onto ``salary.job_salaries.normalized_annual_min_usd`` /
    ``normalized_annual_max_usd`` in the schema.

    Args:
        salary_min: Raw minimum salary bound, in the posting currency, at
            ``pay_period`` cadence. ``None`` if undisclosed.
        salary_max: Raw maximum salary bound. Same units/cadence as
            ``salary_min``. ``None`` if undisclosed.
        rate_to_usd: The posting currency's dated USD conversion rate for the
            posting date, as resolved from ``salary.currency_exchange_rates``
            by :func:`resolve_rate_to_usd` (or supplied directly by tests).
            ``None`` means no dated rate was available.
        pay_period: One of ``"hourly"``, ``"daily"``, ``"weekly"``,
            ``"monthly"``, ``"yearly"`` -- must match the schema's
            ``pay_period`` CHECK constraint values.

    Returns:
        ``(normalized_annual_min_usd, normalized_annual_max_usd)``. Either
        or both may be ``None`` if the corresponding input was ``None``, if
        ``rate_to_usd`` is missing or non-positive (logged as a warning, not
        an error -- an unconvertible salary is an honest gap, not a failure),
        or if ``pay_period`` is not a recognized value (logged as an error --
        this indicates a caller bug, since every caller in this codebase
        controls its own ``pay_period`` value).
    """
    multiplier = _ANNUALIZATION_MULTIPLIERS.get(pay_period)
    if multiplier is None:
        logger.error(
            "normalize_annual_salary: unrecognized pay_period {!r}; expected one of {}. Returning (None, None).",
            pay_period,
            sorted(_ANNUALIZATION_MULTIPLIERS),
        )
        return None, None

    # Nothing to annualize: with no salary bounds the conversion rate is
    # irrelevant, so return before the rate check. Otherwise every
    # no-salary job whose currency has no dated rate logs a misleading
    # "no USD conversion rate" warning per row -- observed on Job.am's
    # first real run (2026-10-05): 94 warnings, one per job, for a
    # source whose payloads carry no salary at all. A *real* salary in
    # an unrated currency still falls through to the warning below.
    if salary_min is None and salary_max is None:
        return None, None

    if rate_to_usd is None or float(rate_to_usd) <= 0:
        logger.warning(
            "normalize_annual_salary: no positive dated USD conversion rate supplied "
            "(rate_to_usd={!r}); returning (None, None) rather than guessing. "
            "See scripts/sync_fx_rates.py and salary.currency_exchange_rates.",
            rate_to_usd,
        )
        return None, None

    rate = float(rate_to_usd)

    def _normalize(value: int | float | Decimal | None) -> float | None:
        if value is None:
            return None
        return round(float(value) * multiplier * rate, 2)

    return _normalize(salary_min), _normalize(salary_max)
