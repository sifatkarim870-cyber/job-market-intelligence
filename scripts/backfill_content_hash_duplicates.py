"""Backfill ``core.jobs.is_duplicate_of`` for content-hash duplicates (P1.4).

Semantics
---------
``is_duplicate_of`` points from a duplicate row to the **canonical** ``job_id``
of its duplicate component. A canonical row has ``is_duplicate_of IS NULL`` and
every non-canonical row in the component points directly to it in one hop (no
chains, no cycles, no dangling targets).

Two equivalence signals define components:

1. exact ``content_hash`` equality (all rows with the same stored 64-char hash);
2. existing valid ``is_duplicate_of`` edges (e.g. the conservative cross-source
   title+company+date-window flags from ``normalization/dedup.py``).

Canonical winning rule (highest trust first, then earliest posting, then lowest
job_id)::

    highest ref.sources.trust_score  (NULL sorts last)
    earliest posting_date
    lowest job_id

Cross-source policy: exact content-hash duplicates are flagged regardless of
source -- same-source re-listings and cross-source syndication both count.
Existing cross-source edges are merged into the same components so the final
graph has one canonical per component; stale dangling targets and chains are
repaired in the same pass.

Usage:
    python scripts/backfill_content_hash_duplicates.py --dry-run --report plan.json
    python scripts/backfill_content_hash_duplicates.py --apply --report plan.json
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import pathlib
import sys
from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.db.engine import get_engine

ACTOR_LABEL = "backfill_content_hash_duplicates"


@dataclass(frozen=True)
class JobRow:
    job_id: int
    posting_date: dt.date
    content_hash: str
    source_id: int
    trust_score: float | None
    is_duplicate_of: int | None
    job_status: str


@dataclass(frozen=True)
class FlagChange:
    job_id: int
    posting_date: dt.date
    old_target: int | None
    new_target: int | None


@dataclass
class Plan:
    changes: list[FlagChange]
    summary: dict[str, Any]


def _canonical_key(row: JobRow) -> tuple[float, dt.date, int]:
    trust = float(row.trust_score) if row.trust_score is not None else float("-inf")
    return (-trust, row.posting_date, row.job_id)


class _UnionFind:
    def __init__(self, ids: list[int]) -> None:
        self.parent = {job_id: job_id for job_id in ids}
        self.rank = {job_id: 0 for job_id in ids}

    def find(self, value: int) -> int:
        parent = self.parent
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(self, left: int, right: int) -> None:
        root_left, root_right = self.find(left), self.find(right)
        if root_left == root_right:
            return
        if self.rank[root_left] < self.rank[root_right]:
            root_left, root_right = root_right, root_left
        self.parent[root_right] = root_left
        if self.rank[root_left] == self.rank[root_right]:
            self.rank[root_left] += 1


def _fetch_relevant_rows(conn: Connection) -> list[JobRow]:
    """Rows in any multi-row content_hash group, plus every flagged row and its target."""
    rows = (
        conn.execute(
            text(
                """
            WITH hash_groups AS (
                SELECT content_hash
                FROM core.jobs
                WHERE content_hash IS NOT NULL AND btrim(content_hash) <> ''
                GROUP BY content_hash
                HAVING count(*) > 1
            ),
            relevant AS (
                SELECT j.job_id
                FROM core.jobs j
                JOIN hash_groups hg ON hg.content_hash = j.content_hash
                UNION
                SELECT j.job_id FROM core.jobs j WHERE j.is_duplicate_of IS NOT NULL
                UNION
                SELECT t.job_id
                FROM core.jobs j
                JOIN core.jobs t ON t.job_id = j.is_duplicate_of
                WHERE j.is_duplicate_of IS NOT NULL
            )
            SELECT j.job_id, j.posting_date, COALESCE(j.content_hash, '') AS content_hash, j.source_id,
                   s.trust_score, j.is_duplicate_of, j.job_status
            FROM core.jobs j
            JOIN ref.sources s ON s.source_id = j.source_id
            JOIN relevant r ON r.job_id = j.job_id
            ORDER BY j.job_id
            """
            )
        )
        .mappings()
        .all()
    )
    return [
        JobRow(
            job_id=int(r["job_id"]),
            posting_date=r["posting_date"],
            content_hash=str(r["content_hash"]),
            source_id=int(r["source_id"]),
            trust_score=float(r["trust_score"]) if r["trust_score"] is not None else None,
            is_duplicate_of=int(r["is_duplicate_of"]) if r["is_duplicate_of"] is not None else None,
            job_status=str(r["job_status"]),
        )
        for r in rows
    ]


def build_plan(rows: list[JobRow]) -> Plan:  # noqa: C901 - single linear planning pass
    """Compute the exact one-hop duplicate plan from fetched job rows (pure)."""
    by_id = {row.job_id: row for row in rows}
    hash_groups: dict[str, list[int]] = collections.defaultdict(list)
    for row in rows:
        if row.content_hash.strip():
            hash_groups[row.content_hash].append(row.job_id)
    multi_hash_groups = {h: ids for h, ids in hash_groups.items() if len(ids) > 1}

    uf = _UnionFind(list(by_id))
    for ids in multi_hash_groups.values():
        first = ids[0]
        for job_id in ids[1:]:
            uf.union(first, job_id)

    dangling_refs = 0
    self_refs = 0
    for row in rows:
        target = row.is_duplicate_of
        if target is None:
            continue
        if target == row.job_id:
            self_refs += 1
        elif target in by_id:
            uf.union(row.job_id, target)
        else:
            dangling_refs += 1

    components: dict[int, list[int]] = collections.defaultdict(list)
    for row in rows:
        components[uf.find(row.job_id)].append(row.job_id)
    multi_components = {root: ids for root, ids in components.items() if len(ids) > 1}

    new_targets: dict[int, int | None] = {}
    for ids in multi_components.values():
        canonical = min(ids, key=lambda job_id: _canonical_key(by_id[job_id]))
        for job_id in ids:
            new_targets[job_id] = None if job_id == canonical else canonical

    # A flagged row in a singleton component has a self or dangling reference:
    # clear it so no dangling/self pointers survive. (Rows in multi components
    # already got a valid canonical target above.)
    for row in rows:
        if row.job_id not in new_targets and row.is_duplicate_of is not None:
            new_targets[row.job_id] = None

    changes: list[FlagChange] = []
    for job_id, new_target in sorted(new_targets.items()):
        old_target = by_id[job_id].is_duplicate_of
        if new_target != old_target:
            changes.append(
                FlagChange(
                    job_id=job_id,
                    posting_date=by_id[job_id].posting_date,
                    old_target=old_target,
                    new_target=new_target,
                )
            )

    final_target = {job_id: row.is_duplicate_of for job_id, row in by_id.items()}
    final_target.update(new_targets)

    hash_rows = {job_id for ids in multi_hash_groups.values() for job_id in ids}
    extras = sum(len(ids) - 1 for ids in multi_hash_groups.values())
    hash_extras_flagged = 0
    multi_unflagged_groups = 0
    for ids in multi_hash_groups.values():
        flagged_in_group = sum(1 for job_id in ids if final_target[job_id] is not None)
        hash_extras_flagged += min(len(ids) - 1, flagged_in_group)
        if sum(1 for job_id in ids if final_target[job_id] is None) > 1:
            multi_unflagged_groups += 1

    newly_flagged = sum(1 for c in changes if c.old_target is None and c.new_target is not None)
    repointed = sum(1 for c in changes if c.old_target is not None and c.new_target is not None)
    cleared = sum(1 for c in changes if c.new_target is None)
    cleared_dangling = sum(
        1 for c in changes if c.new_target is None and c.old_target is not None and c.old_target not in by_id
    )

    cross_groups = 0
    same_groups = 0
    cross_components = 0
    same_components = 0
    spanning_hashes = 0
    for ids in multi_hash_groups.values():
        if len({by_id[job_id].source_id for job_id in ids}) > 1:
            cross_groups += 1
        else:
            same_groups += 1
    for ids in multi_components.values():
        if len({by_id[job_id].source_id for job_id in ids}) > 1:
            cross_components += 1
        else:
            same_components += 1
        if len({by_id[job_id].content_hash for job_id in ids}) > 1:
            spanning_hashes += 1

    summary: dict[str, Any] = {
        "actor": ACTOR_LABEL,
        "relevant_rows": len(rows),
        "before_flagged": sum(1 for row in rows if row.is_duplicate_of is not None),
        "hash_groups": len(multi_hash_groups),
        "hash_rows": len(hash_rows),
        "hash_extras": extras,
        "hash_extras_flagged": hash_extras_flagged,
        "hash_extra_coverage": round(hash_extras_flagged / extras, 6) if extras else 1.0,
        "cross_source_hash_groups": cross_groups,
        "same_source_hash_groups": same_groups,
        "multi_unflagged_hash_groups": multi_unflagged_groups,
        "components": len(components),
        "multi_components": len(multi_components),
        "max_component_size": max((len(ids) for ids in multi_components.values()), default=0),
        "cross_source_components": cross_components,
        "same_source_components": same_components,
        "components_spanning_multiple_hashes": spanning_hashes,
        "existing_dangling_refs": dangling_refs,
        "existing_self_refs": self_refs,
        "changed_rows": len(changes),
        "newly_flagged": newly_flagged,
        "repointed": repointed,
        "cleared": cleared,
        "cleared_dangling_refs": cleared_dangling,
        "after_flagged": sum(1 for value in final_target.values() if value is not None),
        "hash_rows_after_flagged": sum(1 for job_id in hash_rows if final_target[job_id] is not None),
    }
    return Plan(changes=changes, summary=summary)


def write_report(path: pathlib.Path, plan: Plan, mode: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "mode": mode,
        "summary": plan.summary,
        "changes": [
            {
                "job_id": change.job_id,
                "posting_date": str(change.posting_date),
                "old_target": change.old_target,
                "new_target": change.new_target,
            }
            for change in plan.changes
        ],
    }
    path.write_text(json.dumps(payload, indent=1, default=str), encoding="utf-8")


def apply_plan(connection: Connection, plan: Plan) -> dict[str, int]:
    """Apply the plan atomically and write one audit.change_log row per change."""
    if not plan.changes:
        return {"updated": 0, "audit_rows": 0}
    connection.execute(text("DROP TABLE IF EXISTS _content_dup_plan"))
    connection.execute(
        text(
            "CREATE TEMP TABLE _content_dup_plan ("
            "job_id bigint, posting_date date, old_target bigint, new_target bigint"
            ") ON COMMIT DROP"
        )
    )
    payload = [
        {
            "job_id": change.job_id,
            "posting_date": change.posting_date,
            "old_target": change.old_target,
            "new_target": change.new_target,
        }
        for change in plan.changes
    ]
    for start in range(0, len(payload), 5000):
        connection.execute(
            text(
                "INSERT INTO _content_dup_plan (job_id, posting_date, old_target, new_target) "
                "VALUES (:job_id, :posting_date, :old_target, :new_target)"
            ),
            payload[start : start + 5000],
        )
    updated = connection.execute(
        text(
            """
            UPDATE core.jobs j
            SET is_duplicate_of = p.new_target, updated_at = now()
            FROM _content_dup_plan p
            WHERE j.job_id = p.job_id
              AND j.posting_date = p.posting_date
              AND j.is_duplicate_of IS NOT DISTINCT FROM p.old_target
            """
        )
    ).rowcount
    audit_rows = connection.execute(
        text(
            """
            INSERT INTO audit.change_log
                (table_name, record_id, operation, old_data, new_data, actor_user_id)
            SELECT 'core.jobs', p.job_id, 'update',
                   jsonb_build_object('is_duplicate_of', p.old_target, 'actor', CAST(:actor AS text)),
                   jsonb_build_object('is_duplicate_of', p.new_target, 'actor', CAST(:actor AS text),
                                      'rule', 'content_hash_backfill'),
                   NULL
            FROM _content_dup_plan p
            """
        ),
        {"actor": ACTOR_LABEL},
    ).rowcount
    return {"updated": int(updated or 0), "audit_rows": int(audit_rows or 0)}


def run(dsn: str | None, *, apply: bool, report_path: pathlib.Path | None = None) -> Plan:
    engine = create_engine(dsn) if dsn else get_engine()
    if apply:
        with engine.begin() as conn:
            plan = build_plan(_fetch_relevant_rows(conn))
            applied = apply_plan(conn, plan)
            if applied["updated"] != len(plan.changes):
                raise RuntimeError(
                    f"content-hash backfill updated {applied['updated']} rows "
                    f"but planned {len(plan.changes)}; rolled back"
                )
        plan.summary.update(applied)
        if report_path is not None:
            write_report(report_path, plan, "apply")
    else:
        with engine.connect() as conn:
            plan = build_plan(_fetch_relevant_rows(conn))
        if report_path is not None:
            write_report(report_path, plan, "dry-run")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--dsn", default=None, help="override database DSN (default: get_engine())")
    parser.add_argument("--report", type=pathlib.Path, default=None, help="write exact JSON plan/changes report")
    args = parser.parse_args(argv)
    plan = run(args.dsn, apply=args.apply, report_path=args.report)
    logger.info("content_hash_duplicates summary: {}", json.dumps(plan.summary, default=str, sort_keys=True))
    if args.report:
        logger.info("report written to {}", args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
