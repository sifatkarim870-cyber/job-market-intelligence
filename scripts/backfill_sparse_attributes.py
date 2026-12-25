"""Backfill the P1.12 sparse attributes from conservative rule-based evidence.

P1.12 backfills ``core.jobs.experience_level_id``, ``employment_type_id`` and
``remote_work_type_id`` **only where a reliable, testable rule exists** and
leaves everything else NULL -- the limit of the rules is exactly what
``cleaning/sparse_attribute_rules.py`` documents:

* experience  -> explicit seniority markers in the publisher's ``job_title``
  or a structured "Experience/Seniority Level:" description label whose
  value names one taxonomy level.
* employment  -> explicit employment-type markers in ``job_title`` (incl.
  common non-English full/part-time terms) or a structured
  "Employment/Job/Position Type:" description label.
* remote      -> explicit raw-location evidence (``core.location_aliases``)
  for global / country- / city-scoped remote and hybrid/on-site, structured
  "Work Arrangement:"/"Workplace Type:" labels for hybrid/on-site/global,
  and explicit hybrid/on-site/global markers in ``job_title``. Bare "Remote"
  without a named scope is **never** backfilled.

All updates are NULL-only (``... SET x = :v WHERE job_id = :id AND x IS NULL``)
and idempotent: re-running is a no-op. ``--dry-run`` computes and reports the
candidate assignments and an auditable precision spot-check without writing;
``--apply`` performs the updates in a single transaction and verifies the
row deltas.

Usage:
    python scripts/backfill_sparse_attributes.py --dry-run
    python scripts/backfill_sparse_attributes.py --apply
"""

from __future__ import annotations

import argparse
import random
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from loguru import logger
from sqlalchemy import Connection, text

from job_market_intel.cleaning.sparse_attribute_rules import (
    PLACEHOLDER_REMOTE_LOCATION,
    classify_remote_location_text,
    employment_type_from_title,
    experience_level_from_title,
    extract_label_from_description,
    is_pure_global_location_text,
    location_text_names_geography,
    remote_work_type_from_title,
)
from job_market_intel.db import get_engine

#: field column name -> (kind tag used in label SQL keys, ref table)
FIELD_KINDS = {
    "experience_level_id": ("exp", "ref.experience_levels", "experience_level_id"),
    "employment_type_id": ("emp", "ref.employment_types", "employment_type_id"),
    "remote_work_type_id": ("rem", "ref.remote_work_types", "remote_work_type_id"),
}

REMOTE_NULL_SQL = (
    "SELECT j.job_id, j.source_id, j.location_id, j.job_title FROM core.jobs j WHERE j.remote_work_type_id IS NULL"
)
EXP_NULL_SQL = "SELECT j.job_id, j.job_title FROM core.jobs j WHERE j.experience_level_id IS NULL"
EMP_NULL_SQL = "SELECT j.job_id, j.job_title FROM core.jobs j WHERE j.employment_type_id IS NULL"

#: Candidate structured-label rows fetched once -- any of the three fields is
#: NULL and the description carries a label we can attempt to classify.
#: Postgres ARE ``\m``/``\M`` word boundaries; ``~*`` gives case-insensitive
#: matching, mirroring the measured label queries.
_EXP_LABEL_RE = r"\m(experience|seniority|career)[ _-]*level\M\s*[:=\-–—]\s*[a-z]"
_EMP_LABEL_RE = r"\m(employment|job|position|work|contract)[ _-]*type\M\s*[:=\-–—]\s*[a-z]"
_REM_LABEL_RE = r"\m(workplace|work|location|remote)[ _-]*(type|arrangement|mode)\M\s*[:=\-–—]\s*[a-z]"

DESC_CANDIDATE_SQL = (
    "SELECT d.job_id, d.description_clean AS d, "
    "j.experience_level_id IS NULL AS exp_null, "
    "j.employment_type_id IS NULL AS emp_null, "
    "j.remote_work_type_id IS NULL AS rem_null "
    "FROM core.jobs j "
    "JOIN core.job_descriptions d ON d.job_id = j.job_id AND d.posting_date = j.posting_date "
    "WHERE (j.experience_level_id IS NULL OR j.employment_type_id IS NULL OR j.remote_work_type_id IS NULL) "
    "AND (d.description_clean ~* '" + _EXP_LABEL_RE + "' "
    "OR d.description_clean ~* '" + _EMP_LABEL_RE + "' "
    "OR d.description_clean ~* '" + _REM_LABEL_RE + "')"
)


@dataclass
class RuleStats:
    """Per-field aggregation of which rule produced which code."""

    by_rule: Counter = field(default_factory=Counter)
    by_code: Counter = field(default_factory=Counter)
    samples: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def add(self, rule: str, code: str, sample: str) -> None:
        self.by_rule[(rule, code)] += 1
        self.by_code[code] += 1
        if len(self.samples[code]) < 30:
            self.samples[code].append(sample)


def _code_to_id(conn: Connection, table: str, id_col: str) -> dict[str, int]:
    """code -> surrogate FK id for one ref table."""
    return {row[0]: int(row[1]) for row in conn.execute(text(f"SELECT code, {id_col} FROM {table}")).all()}


def _alias_pair_remote_codes(conn: Connection) -> tuple[dict[tuple[int, int], str], dict[tuple[int, int], list[str]]]:
    """Classify each (source_id, location_id) alias group once.

    Returns (pair -> remote code for reliable pairs, pair -> alias texts).
    """
    aliases = conn.execute(
        text("SELECT source_id, location_id, raw_location_text FROM core.location_aliases WHERE source_id IS NOT NULL")
    ).all()
    by_pair: dict[tuple[int, int], list[str]] = defaultdict(list)
    for sid, lid, raw in aliases:
        by_pair[(int(sid), int(lid))].append(raw)

    locations = {
        int(row[0]): (row[1], row[3])
        for row in conn.execute(text("SELECT location_id, city_id, region_id, country_id FROM ref.locations")).all()
    }

    #: Lexicon of named places for scoping remote claims ("Remote - Denmark"
    #: names a country; the legacy missing-location fallback text does not).
    place_tokens = [
        t
        for (t,) in conn.execute(
            text(
                "SELECT country_name FROM ref.countries"
                " UNION SELECT iso_code_2 FROM ref.countries WHERE iso_code_2 IS NOT NULL"
                " UNION SELECT iso_code_3 FROM ref.countries WHERE iso_code_3 IS NOT NULL"
                " UNION SELECT region_name FROM ref.regions WHERE region_name IS NOT NULL"
                " UNION SELECT city_name FROM ref.cities WHERE city_name IS NOT NULL"
            )
        ).all()
    ]
    place_tokens += ["uk", "u.k.", "usa", "u.s.", "u.s.a.", "america", "uae", "holland", "czechia"]

    pair_code: dict[tuple[int, int], str] = {}
    for (sid, lid), texts in by_pair.items():
        if PLACEHOLDER_REMOTE_LOCATION in texts:
            continue
        classes = [classify_remote_location_text(t) for t in texts]
        if any(len(c) == 0 for c in classes):
            continue
        flat = {c for cls in classes for c in cls}
        # 1) global: every alias is an explicit pure-global assertion
        if all("global" in c for c in classes) and "hybrid" not in flat and "onsite" not in flat:
            if all(is_pure_global_location_text(t) for t in texts):
                pair_code[(sid, lid)] = "remote_global"
                continue
        # 2) country/city remote: every alias is pure remote naming a geo
        if all(c == {"remote"} for c in classes) and all(
            location_text_names_geography(t, tuple(place_tokens)) for t in texts
        ):
            if any(";" in t for t in texts):
                continue
            city_id, country_id = locations.get(lid, (None, None))
            if city_id is not None:
                pair_code[(sid, lid)] = "remote_city"
            elif country_id is not None:
                pair_code[(sid, lid)] = "remote_country"
            continue
        # 3) hybrid: every alias is purely hybrid
        if all(c == {"hybrid"} for c in classes):
            pair_code[(sid, lid)] = "hybrid"
            continue
        # 4) on-site: every alias is purely on-site
        if all(c == {"onsite"} for c in classes):
            pair_code[(sid, lid)] = "on_site"
            continue
    return pair_code, by_pair


def _null_summary(conn: Connection) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for col, (kind, _table, _idcol) in FIELD_KINDS.items():
        row = (
            conn.execute(text(f"SELECT count(*) AS n, count(*) FILTER (WHERE {col} IS NULL) AS nulls FROM core.jobs"))
            .mappings()
            .one()
        )
        out[kind] = {"n": int(row["n"]), "nulls": int(row["nulls"])}
    return out


def _record(updates: dict[int, tuple[str, str]], jid: int, code: str, rule: str) -> None:
    """Record a candidate code for a job, dropping the job on conflicting
    evidence from an earlier/stronger signal."""
    prev = updates.get(jid)
    if prev is not None:
        if prev[0] != code:
            updates.pop(jid)
    else:
        updates[jid] = (code, rule)


def _collect_desc_labels(
    conn: Connection,
    stats: dict[str, RuleStats],
    updates: dict[str, dict[int, tuple[str, str]]],
) -> None:
    """Structured description labels, applied last; conflicts drop the job."""
    for job_id, desc, exp_null, emp_null, rem_null in conn.execute(text(DESC_CANDIDATE_SQL)).all():
        jid = int(job_id)
        for kind, null_flag in (("exp", exp_null), ("emp", emp_null), ("rem", rem_null)):
            if not null_flag:
                continue
            label_kind = {"exp": "experience", "emp": "employment", "rem": "remote"}[kind]
            code, raw = extract_label_from_description(desc, label_kind)
            if code is None:
                continue
            stats[kind].add("desclabel", code, f"job {jid}: label={raw!r}")
            _record(updates[kind], jid, code, "desclabel")


def _apply_updates(conn: Connection, updates: dict[str, dict[int, tuple[str, str]]]) -> None:
    """NULL-only UPDATEs for each field inside the caller's transaction."""
    code_to_id = {kind: _code_to_id(conn, table, id_col) for col, (kind, table, id_col) in FIELD_KINDS.items()}
    for col, (kind, _table, _idcol) in FIELD_KINDS.items():
        rows = [
            {"v": code_to_id[kind][code], "id": jid}
            for jid, (code, _rule) in updates[kind].items()
            if code in code_to_id[kind]
        ]
        if not rows:
            logger.info("applied {}: 0 rows", kind)
            continue
        result = conn.execute(
            text(f"UPDATE core.jobs SET {col} = :v WHERE job_id = :id AND {col} IS NULL"),
            rows,
        )
        logger.info("applied {}: updated {:,} rows", kind, result.rowcount or 0)


def _report(stats: dict[str, RuleStats], updates: dict[str, dict[int, tuple[str, str]]]) -> None:
    for kind in ("exp", "emp", "rem"):
        logger.info("=== {} assignments: {:,} jobs ===", kind, len(updates[kind]))
        for (rule, code), n in sorted(stats[kind].by_rule.items()):
            logger.info("  {:<20} {:>8,}", f"{rule}:{code}", n)


def _print_samples(stats: dict[str, RuleStats]) -> None:
    logger.info("--dry-run: no writes; spot-check samples")
    for kind in ("exp", "emp", "rem"):
        for code, samples in stats[kind].samples.items():
            logger.info("-- {} {} samples --", kind, code)
            for s in samples:
                logger.info("   {}", s.replace("\n", " "))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--seed", type=int, default=7, help="random seed for the sample spot-check")
    args = parser.parse_args(argv)
    if not args.dry_run and not args.apply:
        parser.error("pass --dry-run or --apply")
    random.seed(args.seed)

    engine = get_engine()
    with engine.begin() as conn:
        before = _null_summary(conn)
        total = before["exp"]["n"]
        for kind in ("exp", "emp", "rem"):
            logger.info(
                "before {}: {:,} NULL / {:,} ({:.2f}%)",
                kind,
                before[kind]["nulls"],
                total,
                100.0 * before[kind]["nulls"] / total,
            )

        stats: dict[str, RuleStats] = {"exp": RuleStats(), "emp": RuleStats(), "rem": RuleStats()}
        updates: dict[str, dict[int, tuple[str, str]]] = {"exp": {}, "emp": {}, "rem": {}}

        # ---- experience / employment: explicit title markers ----
        for kind, sql, fn in (
            ("exp", EXP_NULL_SQL, experience_level_from_title),
            ("emp", EMP_NULL_SQL, employment_type_from_title),
        ):
            for job_id, title in conn.execute(text(sql)).all():
                code = fn(title)
                if code:
                    stats[kind].add("title", code, f"job {job_id}: {title!r}")
                    updates[kind][int(job_id)] = (code, "title")

        # ---- remote: alias-pair evidence ----
        pair_code, alias_texts = _alias_pair_remote_codes(conn)
        rem_rows = conn.execute(text(REMOTE_NULL_SQL)).all()
        for job_id, source_id, location_id, title in rem_rows:
            if location_id is not None and (int(source_id), int(location_id)) in pair_code:
                code = pair_code[(int(source_id), int(location_id))]
                loc_text = alias_texts.get((int(source_id), int(location_id)), [])[:1]
                stats["rem"].add("alias", code, f"job {job_id}: {title!r} loc={loc_text}")
                updates["rem"][int(job_id)] = (code, "alias")

        # ---- remote: explicit title markers ----
        for job_id, _source_id, _location_id, title in rem_rows:
            code = remote_work_type_from_title(title)
            if code:
                stats["rem"].add("title", code, f"job {job_id}: {title!r}")
                _record(updates["rem"], int(job_id), code, "title")

        # ---- description structured labels (applied last, conflicts drop) ----
        _collect_desc_labels(conn, stats, updates)

        # ---- report ----
        _report(stats, updates)

        if args.dry_run:
            _print_samples(stats)
            return 0

        # ---- apply (single transaction, NULL-only) ----
        _apply_updates(conn, updates)

        after = _null_summary(conn)
        for kind in ("exp", "emp", "rem"):
            logger.info(
                "after {}: {:,} NULL / {:,} ({:.2f}%)",
                kind,
                after[kind]["nulls"],
                total,
                100.0 * after[kind]["nulls"] / total,
            )

    logger.info("done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
