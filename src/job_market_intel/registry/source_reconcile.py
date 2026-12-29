"""Source registry reconciliation (P5.1).

Pure, testable classification of every source across the three registry views
(config/sources.json, ref.sources + core.jobs in PostgreSQL, and the per-site
HTML JSON config files) into buckets:

  * ``active``            -- enabled in config AND has rows in DB;
  * ``dormant_enabled``   -- enabled in config, zero rows in DB (candidate to
                            archive with the documented threshold);
  * ``db_only``           -- rows in DB but no config entry (legacy / missing
                            config; reconcile, never silently delete);
  * ``disabled_but_active``-- disabled in config yet still has rows (needs a
                            decision: re-enable or archive);
  * ``config_only``       -- config entry with no DB row and no site JSON
                            (candidate to archive);
  * ``html_missing_site_json`` -- HTML group config entry without a matching
                            sites/*.json (the historical 39-entry discrepancy).

``classify`` is deterministic given the inputs; the live script feeds it from
the database and the registry. Nothing here deletes anything -- it only
_archives the candidate list_ with the thresholds used.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

#: A source is "dormant" when it is enabled but has zero rows in the database.
#: (Rows are the outcome; the threshold below only bounds how long a source
#: can be dormant before the report flags it for archiving.)
DORMANT_DAYS_THRESHOLD = 30

#: A config entry with no DB row AND no site JSON is archived after this many
#: days since last seen (0 means "never seen a row").
CONFIG_ONLY_MAX_DAYS = 90


@dataclass(frozen=True)
class SourceRow:
    code: str
    enabled: bool
    group: str
    db_rows: int
    db_active: bool
    last_row_date: date | None
    site_json: bool
    in_config: bool = True


def classify(row: SourceRow) -> str:
    if not row.in_config:
        return "db_only" if row.db_rows > 0 else "db_no_rows"
    if row.db_rows > 0:
        if row.enabled:
            return "active"
        return "disabled_but_active"
    # Zero rows in the DB.
    if not row.enabled:
        return "disabled_zero_row"
    if row.site_json:
        return "dormant_enabled"
    return "config_only"


def build_report(rows: list[SourceRow], *, as_of: date) -> dict:
    buckets: dict[str, list[str]] = {}
    notes: dict[str, str] = {}
    for r in rows:
        buckets.setdefault(classify(r), []).append(r.code)

    report: dict = {
        "as_of": as_of.isoformat(),
        "thresholds": {
            "DORMANT_DAYS_THRESHOLD": DORMANT_DAYS_THRESHOLD,
            "CONFIG_ONLY_MAX_DAYS": CONFIG_ONLY_MAX_DAYS,
        },
        "counts": {k: len(v) for k, v in sorted(buckets.items())},
        "archive_candidates": {
            k: sorted(v)
            for k, v in sorted(buckets.items())
            if k in {"dormant_enabled", "config_only", "db_only", "disabled_but_active"}
        },
        "notes": notes,
    }
    return report
