"""Resolve placeholder-employer rows of ``*_careers`` ATS boards to real companies.

P1.9 acceptance, resolve half: a posting's employer is genuinely unknown when
the cleaner fell back to "Unknown employer" or the board withheld one
("Confidential employer"), BUT for a ``*_careers`` source the board itself is
a single employer's ATS jobs site, so the board's registered name IS the
employer. `ref.sources` names follow a consistent shape::

    Cvshealth Careers (Workday)   -> employer token "Cvshealth"
    Hitachi Careers (Greenhouse)  -> "Hitachi"
    Acme Careers (applytojob)     -> "Acme"

For each such source we upsert a ``core.companies`` row keyed by the parsed
token's normalized name (reusing an existing row when the employer is already
present -- e.g. "Boeing" created earlier) and re-point every placeholder job
of that source to it. Website/domain are backfilled "where available": only
when the source's ``base_url`` host is employer-specific (an ATS subdomain
such as ``cvshealth.wd1.myworkdayjobs.com``); shared ATS hosts
(``job-boards.greenhouse.io``, ``jobs.ashbyhq.com``, ``jobs.lever.co``, ...)
carry no employer identity and are left NULL, documented rather than guessed.

The ``(unknown -- merged from CI shard)`` sentinel and non-ATS board rows are
NOT touched; they remain on the flagged placeholder companies
(migrations/add_company_placeholder_flag.sql).

Usage:
    python scripts/backfill_placeholder_careers_companies.py --dry-run
    python scripts/backfill_placeholder_careers_companies.py --apply
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.db import get_engine

BATCH = 1000

PLACEHOLDER_NAMES = (
    "Unknown employer",
    "(unknown -- merged from CI shard)",
    "Confidential employer",
)

#: suffix words that leave no employer signal on their own
_SKIP_TOKENS = {"", "careers", "career", "jobs", "job", "corp", "corporation", "group", "inc", "llc"}
_ATS_PAREN_RE = re.compile(r"\([^()]*\)")


def employer_token_from_source_name(source_name: str) -> str | None:
    """The employer token embedded in a ``*_careers`` board's registered name.

    "Cvshealth Careers (Workday)" -> "Cvshealth"; "Boeing Careers
    (Greenhouse)" -> "Boeing". Returns None for names that carry no employer
    signal (an empty/residual string, a generic suffix word, or a bare ATS).
    """
    if not source_name:
        return None
    token = _ATS_PAREN_RE.sub("", source_name).strip()
    token = re.sub(r"\s*[-–—]\s*Careers?.*$", "", token, flags=re.I).strip()
    token = re.sub(r"\s+[Cc]areers?\s*$", "", token).strip()
    token = token.strip()
    if token.lower() in _SKIP_TOKENS or len(token) < 2:
        return None
    return token


#: Shared ATS hosts carry no employer identity (the company is a path
#: segment, not a host); an employer-specific subdomain (e.g.
#: ``cvshealth.wd1.myworkdayjobs.com`` or ``acme.applytojob.com``) does.
_SHARED_ATS_HOST_SUFFIXES = (
    # suffix-matching on host.lower(): shared multi-employer hosts
    ".greenhouse.io",
    "jobs.ashbyhq.com",
    "careers.ashbyhq.com",
    "jobs.lever.co",
    "jobs.smartrecruiters.com",
    "apply.workable.com",
    "jobs.workable.com",
    "jobs.recruitee.com",
    "jobs.teamtailor.com",
    "boards.greenhouse.io",
)


def employer_website_domain(base_url: str | None) -> tuple[str | None, str | None]:
    """``(website, domain)`` for an employer-specific ``base_url``, else (None, None).

    A shared ATS host is not the employer's own site, so no website/domain is
    claimed for it ("where available" in the P1.9 acceptance).
    """
    if not base_url:
        return None, None
    url = base_url.strip()
    if "://" not in url:
        url = "https://" + url
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return None, None
    if any(host.endswith(s) for s in _SHARED_ATS_HOST_SUFFIXES):
        return None, None
    return url, host


@dataclass
class _Resolution:
    source_code: str
    token: str
    jobs: int
    website: str | None
    domain: str | None


def _planned_resolutions(session: Session) -> list[_Resolution]:
    rows = session.execute(
        text(
            """
            SELECT s.source_code, s.source_name, s.base_url, count(*) AS n
              FROM core.jobs j
              JOIN core.companies co ON co.company_id = j.company_id
              JOIN ref.sources s ON s.source_id = j.source_id
             WHERE co.company_name = ANY(:placeholders)
               AND RIGHT(s.source_code, 8) = '_careers'
             GROUP BY s.source_code, s.source_name, s.base_url
             ORDER BY n DESC
            """
        ),
        {"placeholders": list(PLACEHOLDER_NAMES)},
    ).all()
    resolutions: list[_Resolution] = []
    skipped = 0
    for source_code, source_name, base_url, n in rows:
        token = employer_token_from_source_name(source_name)
        if token is None:
            skipped += int(n)
            continue
        website, domain = employer_website_domain(base_url)
        resolutions.append(_Resolution(source_code, token, int(n), website, domain))
    if skipped:
        logger.warning("skipped {:,} placeholder rows whose source_name carries no employer token", skipped)
    return resolutions


def _company_id(session: Session, token: str) -> tuple[int, bool]:
    """(company_id, created_now) for ``token``, upserting on normalized name."""
    normalized = token.lower()
    existing = session.execute(
        text("SELECT company_id FROM core.companies WHERE normalized_name = :n ORDER BY company_id LIMIT 1"),
        {"n": normalized},
    ).scalar()
    if existing is not None:
        return int(existing), False
    company_id = int(
        session.execute(
            text("INSERT INTO core.companies (company_name, normalized_name) VALUES (:name, :n) RETURNING company_id"),
            {"name": token, "n": normalized},
        ).scalar_one()
    )
    return company_id, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")

    engine = get_engine()
    with Session(engine) as session:
        resolutions = _planned_resolutions(session)
        total_rows = sum(r.jobs for r in resolutions)
        logger.info(
            "planned: {:,} placeholder rows across {:,} *_careers sources -> real companies",
            total_rows,
            len(resolutions),
        )
        if args.dry_run:
            logger.info("--dry-run: nothing written")
            return 0

        rows_updated = 0
        created = 0
        for resolution in resolutions:
            company_id, was_created = _company_id(session, resolution.token)
            if was_created:
                created += 1
            if resolution.website:
                session.execute(
                    text(
                        "UPDATE core.companies SET website = :w, domain = :d, updated_at = now() "
                        "WHERE company_id = :cid "
                        "  AND (website IS NULL OR domain IS NULL) "
                        "  AND NOT EXISTS (SELECT 1 FROM core.companies c2 "
                        "                   WHERE c2.domain = :d AND c2.company_id <> :cid)"
                    ),
                    {"w": resolution.website, "d": resolution.domain, "cid": company_id},
                )
            result = session.execute(
                text(
                    "UPDATE core.jobs SET company_id = :cid, updated_at = now() "
                    "WHERE source_id = (SELECT source_id FROM ref.sources WHERE source_code = :sc) "
                    "  AND company_id IN (SELECT company_id FROM core.companies "
                    "                     WHERE company_name = ANY(:placeholders))"
                ),
                {
                    "cid": company_id,
                    "sc": resolution.source_code,
                    "placeholders": list(PLACEHOLDER_NAMES),
                },
            )
            rows_updated += result.rowcount
            if rows_updated and rows_updated % 100000 == 0:
                session.commit()
                logger.info("committed {:,} job re-points", rows_updated)
        session.commit()
        logger.info(
            "applied: {:,} job rows re-pointed to {:,} employer companies ({:,} newly created); "
            "website/domain backfilled where employer-specific",
            rows_updated,
            len(resolutions),
            created,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
