"""Recover employer names for sentinel-company rows from their source URL.

Why this exists
---------------
``merge_incoming_shards.py`` used to assign every CI-merged row the sentinel
``(unknown -- merged from CI shard)`` company. That was 62,059 postings. The
shards at the time did **not** carry ``company_name`` (it was only added to
``SHARD_SELECT`` on 2026-11-04), so the employer was never exported and cannot
be recovered from Hugging Face -- not even from the dataset's git history.

A useful slice still carries the employer in the URL:

    arbeitnow   /jobs/companies/<slug>/...
    jobinja     /companies/<slug>/...
    himalayas   /companies/<slug>/...
    greenhouse  job-boards.greenhouse.io/<board>/jobs/<id>

This script recovers exactly those rows, creating the company when it does not
already exist by normalized name. It does **not** guess: a URL with no employer
segment is left on the sentinel for a later source-specific pass or an explicit
unknown-employer decision.

Usage:
    python scripts/backfill_company_from_url.py --dry-run
    python scripts/backfill_company_from_url.py --batch 500
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from urllib.parse import unquote

from loguru import logger
from sqlalchemy import create_engine, text

LOCAL_DSN = "postgresql+psycopg://app_user:changeme@localhost:5432/job_market_intelligence"
SENTINEL = "(unknown -- merged from CI shard)"

#: Ordered: first match wins. Only patterns where the captured segment is the
#: employer, verified against real URLs from the corpus on 2026-11-08.
URL_PATTERNS = (
    # arbeitnow (.com/.fr/.ch/.co.uk), jobinja, himalayas
    re.compile(r"/companies/([^/?#]+)/"),
    # Greenhouse-hosted boards. Custom-domain Greenhouse URLs carry only
    # ?gh_jid= and no board token, so they are deliberately not matched.
    re.compile(r"greenhouse\.io/([^/?#]+)/jobs/"),
)


def employer_slug(url: str) -> str | None:
    """The employer segment of ``url``, lower-cased, or None when absent."""
    for pattern in URL_PATTERNS:
        match = pattern.search(url)
        if match:
            slug = unquote(match.group(1)).strip().lower()
            if slug and slug not in {"jobs", "job", "companies"}:
                return slug
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=LOCAL_DSN)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--limit", type=int, default=0, help="0 = all rows")
    args = parser.parse_args(argv)

    engine = create_engine(args.dsn)
    with engine.connect() as conn:
        sentinel_id = conn.execute(
            text("SELECT company_id FROM core.companies WHERE company_name = :n LIMIT 1"),
            {"n": SENTINEL},
        ).scalar_one_or_none()
        rows = conn.execute(
            text(
                """
                SELECT j.job_id, s.source_code, j.original_url
                  FROM core.jobs j
                  JOIN core.companies c ON c.company_id = j.company_id
                  JOIN ref.sources s ON s.source_id = j.source_id
                 WHERE c.company_name = :sentinel
                   AND j.original_url IS NOT NULL
                   AND j.original_url <> ''
                 ORDER BY j.job_id
                """
            ),
            {"sentinel": SENTINEL},
        ).all()

    if sentinel_id is None:
        logger.error("sentinel company not found; nothing to do")
        return 0
    if args.limit:
        rows = rows[: args.limit]

    jobs_by_slug: dict[str, list[int]] = defaultdict(list)
    by_source: Counter = Counter()
    skipped = 0
    for job_id, source_code, url in rows:
        slug = employer_slug(url)
        if slug is None:
            skipped += 1
            continue
        jobs_by_slug[slug].append(int(job_id))
        by_source[source_code] += 1

    recoverable = sum(len(ids) for ids in jobs_by_slug.values())
    logger.info(
        "sentinel rows: {:,}; URL-recoverable: {:,}; no employer in URL: {:,}",
        len(rows),
        recoverable,
        skipped,
    )
    if not jobs_by_slug:
        return 0
    for source, count in by_source.most_common():
        logger.info("  {:<18} {:>7,} rows", source, count)

    slugs = sorted(jobs_by_slug)
    existing: dict[str, int] = {}
    with engine.connect() as conn:
        for slug in slugs:
            row = conn.execute(
                text(
                    "SELECT company_id FROM core.companies "
                    "WHERE normalized_name = :n ORDER BY company_id LIMIT 1"
                ),
                {"n": slug},
            ).first()
            if row:
                existing[slug] = int(row[0])

    if args.dry_run:
        logger.info(
            "would recover {:,} rows across {:,} distinct employers "
            "({:,} already exist by normalized name, {:,} would be created)",
            recoverable,
            len(slugs),
            len(existing),
            len(slugs) - len(existing),
        )
        return 0

    created = updated = 0
    with engine.begin() as conn:
        for slug in slugs:
            company_id = existing.get(slug)
            if company_id is None:
                company_id = int(
                    conn.execute(
                        text(
                            "INSERT INTO core.companies "
                            "(company_name, normalized_name, is_verified, metadata) "
                            "VALUES (:n, :norm, false, "
                            "jsonb_build_object('backfilled_from', 'url')) "
                            "RETURNING company_id"
                        ),
                        {"n": slug, "norm": slug},
                    ).scalar_one()
                )
                created += 1

            ids = jobs_by_slug[slug]
            for start in range(0, len(ids), args.batch):
                chunk = ids[start : start + args.batch]
                result = conn.execute(
                    text(
                        "UPDATE core.jobs SET company_id = :cid, updated_at = now() "
                        "WHERE company_id = :sentinel AND job_id = ANY(:ids)"
                    ),
                    {"cid": company_id, "sentinel": sentinel_id, "ids": chunk},
                )
                updated += result.rowcount or 0
            logger.info("{:<32} {:>7,} rows -> company_id={}", slug, len(ids), company_id)

    logger.info(
        "recovered {:,} rows; created {:,} companies; {:,} rows remain on the sentinel",
        updated,
        created,
        skipped,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
