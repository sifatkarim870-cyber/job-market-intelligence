"""Attribute a country to null-location jobs from single-country boards.

``CleanedJob.location_cleaned`` is not persisted, so a job whose location text
was absent at ingestion has no raw text left to resolve. For a board that only
operates in one country, the source's home country is the same honest fallback
``resolve_location_text`` already applies when a location string is present but
unmatchable (``match_method='source_default_country'``). Multi-country and
global boards are deliberately excluded -- guessing a country there would be
fabrication.

The created ``ref.locations`` row uses ``remote_country`` and a NULL city, the
same shape the resolver's home-country fallback produces.

Usage:
    python scripts/backfill_null_locations.py --dry-run
    python scripts/backfill_null_locations.py --apply
"""

from __future__ import annotations

import argparse
import sys

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from job_market_intel.db import get_engine
from job_market_intel.normalization.geographic_resolution import get_or_create_location

#: Only sources that operate in exactly one country. ``arbeitnow`` (DE/FR/CH/UK),
#: ``glints``, ``greenhouse``, ``wellfound`` and ``remoteok`` are intentionally
#: absent. ``emploitic`` is Algeria (DZ); the resolver's map says FR, which is a
#: known bug, so the correct country is used here rather than that map.
SINGLE_COUNTRY_SOURCES = {
    "51job": "CN",
    "jobinja": "IR",
    "irantalent": "IR",
    "jobbank": "CA",
    "jobmaster": "IL",
    "builtin": "US",
    "hrge": "GE",
    "myjob": "MU",
    "emploitic": "DZ",
    "jobam": "AM",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--apply", action="store_true", help="write the changes (default is dry-run-like)"
    )
    args = parser.parse_args(argv)

    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")

    engine = get_engine()
    total = 0
    with Session(engine) as session:
        remote_id = session.execute(
            text("SELECT remote_work_type_id FROM ref.remote_work_types WHERE code = :c"),
            {"c": "remote_country"},
        ).scalar_one()
        country_ids = {
            iso: int(cid)
            for iso, cid in session.execute(
                text(
                    "SELECT iso_code_2, country_id FROM ref.countries "
                    "WHERE iso_code_2 = ANY(:codes)"
                ),
                {"codes": sorted(set(SINGLE_COUNTRY_SOURCES.values()))},
            ).all()
        }

        for source_code, iso in SINGLE_COUNTRY_SOURCES.items():
            country_id = country_ids.get(iso)
            if country_id is None:
                logger.warning("{}: country {} not seeded; skipping", source_code, iso)
                continue

            source_id = session.execute(
                text("SELECT source_id FROM ref.sources WHERE source_code = :c"),
                {"c": source_code},
            ).scalar_one_or_none()
            if source_id is None:
                logger.warning("{}: source not registered; skipping", source_code)
                continue

            null_count = session.execute(
                text(
                    "SELECT count(*) FROM core.jobs "
                    "WHERE source_id = :s AND location_id IS NULL"
                ),
                {"s": source_id},
            ).scalar_one()
            if not null_count:
                continue

            if args.dry_run:
                logger.info("{}: {} rows would get {} (country only)", source_code, null_count, iso)
                total += null_count
                continue

            location_id = get_or_create_location(
                session,
                city_id=None,
                region_id=None,
                country_id=country_id,
                remote_work_type_id=int(remote_id),
                raw_location_text=f"{iso} (source home country; location absent at ingest)",
                is_global_remote=False,
            )
            updated = session.execute(
                text(
                    "UPDATE core.jobs SET location_id = :l, updated_at = now() "
                    "WHERE source_id = :s AND location_id IS NULL"
                ),
                {"l": location_id, "s": source_id},
            ).rowcount
            session.commit()
            logger.info("{}: {} rows -> country {} (location_id={})", source_code, updated, iso, location_id)
            total += int(updated or 0)

        if args.dry_run:
            logger.info("--dry-run: {} rows would be attributed", total)
        else:
            logger.info("attributed {} rows to a source home country", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
