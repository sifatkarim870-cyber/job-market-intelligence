"""Integration tests for scripts/backfill_content_hash_duplicates.py (P1.4)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from datetime import date

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.requires_live_db

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "backfill_content_hash_duplicates.py"


@pytest.fixture
def mod():
    sys.modules.pop("backfill_content_hash_duplicates_under_test", None)
    spec = importlib.util.spec_from_file_location("backfill_content_hash_duplicates_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["backfill_content_hash_duplicates_under_test"] = module
    spec.loader.exec_module(module)
    return module


def _source(conn, source_id: int, code: str, trust: float) -> None:
    conn.execute(
        text(
            "INSERT INTO ref.sources (source_id, source_code, source_name, source_type, trust_score) "
            "OVERRIDING SYSTEM VALUE VALUES (:id, :code, :code, 'job_board', :trust)"
        ),
        {"id": source_id, "code": code, "trust": trust},
    )


def _company(conn) -> int:
    return int(
        conn.execute(
            text(
                "INSERT INTO core.companies (company_name, normalized_name) "
                "VALUES ('P14 Dedup Co', 'p14 dedup co') RETURNING company_id"
            )
        ).scalar_one()
    )


def _job(
    conn,
    *,
    source_id: int,
    company_id: int,
    source_job_id: str,
    content_hash: str,
    posting_date: date,
    flagged: int | None = None,
    status: str = "active",
) -> int:
    return int(
        conn.execute(
            text(
                """
                INSERT INTO core.jobs (
                    source_id, source_job_id, original_url, company_id, job_title,
                    posting_date, posting_date_source, first_scraped_at, last_scraped_at,
                    job_status, content_hash, is_duplicate_of
                ) VALUES (
                    :source_id, :source_job_id, :url, :company_id, 'P14 Test Job',
                    :posting_date, 'source', now(), now(), :status, :hash, :dup
                )
                RETURNING job_id
                """
            ),
            {
                "source_id": source_id,
                "source_job_id": source_job_id,
                "url": f"https://example.test/{source_job_id}",
                "company_id": company_id,
                "posting_date": posting_date,
                "status": status,
                "hash": content_hash,
                "dup": flagged,
            },
        ).scalar_one()
    )


def test_backfill_flags_content_duplicates_and_repairs_graph(db_session, mod, tmp_path) -> None:
    conn = db_session.connection()
    _source(conn, 32000, "p14_low_trust", 0.5)
    _source(conn, 32001, "p14_high_trust", 0.9)
    company_id = _company(conn)

    # Cross-source exact content duplicates: higher trust wins despite later date.
    a1 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="a1",
        content_hash="hA",
        posting_date=date(2026, 11, 10),
    )
    a2 = _job(
        conn,
        source_id=32001,
        company_id=company_id,
        source_job_id="a2",
        content_hash="hA",
        posting_date=date(2026, 11, 12),
    )
    # Same-source exact duplicates: earliest date then lowest job_id is canonical.
    b1 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="b1",
        content_hash="hB",
        posting_date=date(2026, 11, 3),
    )
    b2 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="b2",
        content_hash="hB",
        posting_date=date(2026, 11, 1),
    )
    b3 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="b3",
        content_hash="hB",
        posting_date=date(2026, 11, 1),
    )
    # Existing chain c1 -> c2 -> c3 (distinct hashes), same source/date/trust.
    c1 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="c1",
        content_hash="hC1",
        posting_date=date(2026, 10, 1),
    )
    c2 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="c2",
        content_hash="hC2",
        posting_date=date(2026, 10, 1),
    )
    c3 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="c3",
        content_hash="hC3",
        posting_date=date(2026, 10, 1),
    )
    conn.execute(text("UPDATE core.jobs SET is_duplicate_of = :t WHERE job_id = :j"), {"t": c2, "j": c1})
    conn.execute(text("UPDATE core.jobs SET is_duplicate_of = :t WHERE job_id = :j"), {"t": c3, "j": c2})
    # Dangling, self-reference and cycle rows.
    dangling = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="dangling",
        content_hash="hD",
        posting_date=date(2026, 9, 1),
        flagged=999999999,
    )
    self_ref = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="self",
        content_hash="hS",
        posting_date=date(2026, 9, 1),
        flagged=123,
    )
    conn.execute(text("UPDATE core.jobs SET is_duplicate_of = job_id WHERE job_id = :j"), {"j": self_ref})
    y1 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="y1",
        content_hash="hY1",
        posting_date=date(2026, 9, 1),
    )
    y2 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="y2",
        content_hash="hY2",
        posting_date=date(2026, 9, 1),
        flagged=y1,
    )
    conn.execute(text("UPDATE core.jobs SET is_duplicate_of = :y2 WHERE job_id = :y1"), {"y1": y1, "y2": y2})
    # Expired content duplicates are flagged too.
    e1 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="e1",
        content_hash="hE",
        posting_date=date(2026, 8, 1),
        status="expired",
    )
    e2 = _job(
        conn,
        source_id=32000,
        company_id=company_id,
        source_job_id="e2",
        content_hash="hE",
        posting_date=date(2026, 8, 2),
        status="expired",
    )

    plan = mod.build_plan(mod._fetch_relevant_rows(conn))
    assert plan.summary["hash_groups"] >= 3
    assert plan.summary["hash_extra_coverage"] >= 0.99
    assert plan.summary["existing_dangling_refs"] >= 1
    assert plan.summary["existing_self_refs"] >= 1

    report_path = tmp_path / "p14_plan.json"
    mod.write_report(report_path, plan, "dry-run")
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "dry-run"
    assert len(payload["changes"]) == len(plan.changes)

    applied = mod.apply_plan(conn, plan)
    assert applied == {"updated": len(plan.changes), "audit_rows": len(plan.changes)}

    rows = {
        r.job_id: r.is_duplicate_of for r in conn.execute(text("SELECT job_id, is_duplicate_of FROM core.jobs")).all()
    }
    assert rows[a1] == a2 and rows[a2] is None
    assert rows[b1] == b2 and rows[b2] is None and rows[b3] == b2
    # c1 is lowest id in the chain component -> canonical; c2/c3 point to c1.
    assert rows[c1] is None and rows[c2] == c1 and rows[c3] == c1
    assert rows[dangling] is None
    assert rows[self_ref] is None
    assert rows[y1] is None and rows[y2] == y1
    assert rows[e1] is None and rows[e2] == e1

    # No dangling, self, chain or cycle remains.
    assert (
        conn.execute(
            text(
                "SELECT count(*) FROM core.jobs j WHERE j.is_duplicate_of IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM core.jobs w WHERE w.job_id = j.is_duplicate_of)"
            )
        ).scalar_one()
        == 0
    )
    assert (
        conn.execute(
            text(
                "SELECT count(*) FROM core.jobs j JOIN core.jobs t ON t.job_id = j.is_duplicate_of "
                "WHERE t.is_duplicate_of IS NOT NULL"
            )
        ).scalar_one()
        == 0
    )
    assert (
        conn.execute(
            text(
                "WITH RECURSIVE walk AS ("
                " SELECT job_id AS start_id, is_duplicate_of AS cur, 1 AS depth FROM core.jobs "
                " WHERE is_duplicate_of IS NOT NULL"
                " UNION ALL"
                " SELECT w.start_id, j.is_duplicate_of, w.depth + 1 FROM walk w "
                " JOIN core.jobs j ON j.job_id = w.cur "
                " WHERE j.is_duplicate_of IS NOT NULL AND w.depth < 10"
                ") SELECT count(DISTINCT start_id) FROM walk WHERE cur = start_id"
            )
        ).scalar_one()
        == 0
    )
    audit_rows = conn.execute(
        text("SELECT count(*) FROM audit.change_log WHERE old_data->>'actor' = :actor"),
        {"actor": mod.ACTOR_LABEL},
    ).scalar_one()
    assert audit_rows == len(plan.changes)

    # Re-plan is a no-op (idempotent).
    second = mod.build_plan(mod._fetch_relevant_rows(conn))
    assert second.changes == []
    assert mod.apply_plan(conn, second) == {"updated": 0, "audit_rows": 0}
