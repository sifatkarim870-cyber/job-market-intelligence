"""Integration tests for scripts/backfill_bridge_tables.py (P1.11).

Covers the idempotent reconcile of the two populated job-derived bridge
tables against ``core.jobs``: dry-run reports without writing; apply deletes
stale rows and inserts missing ones for both ``bridge.job_benefits`` and
``bridge.job_categories_map``; a second apply is a no-op; and the preflight
refuses to run when the P1.11 ``ref.benefits`` migration row is missing.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text

from job_market_intel.cleaning.qualification_mappers import BENEFIT_TAG_TO_NAMES

pytestmark = pytest.mark.requires_live_db

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "backfill_bridge_tables.py"


@pytest.fixture
def mod():
    sys.modules.pop("backfill_bridge_tables_under_test", None)
    spec = importlib.util.spec_from_file_location("backfill_bridge_tables_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["backfill_bridge_tables_under_test"] = module
    spec.loader.exec_module(module)
    return module


def _ensure_canonical_benefits(conn) -> dict[str, int]:
    names = sorted({name for names in BENEFIT_TAG_TO_NAMES.values() for name in names})
    for name in names:
        conn.execute(
            text(
                "INSERT INTO ref.benefits (benefit_name, benefit_category) VALUES (:n, 'other') "
                "ON CONFLICT (benefit_name) DO NOTHING"
            ),
            {"n": name},
        )
    rows = conn.execute(
        text("SELECT benefit_name, benefit_id FROM ref.benefits WHERE benefit_name = ANY(CAST(:names AS text[]))"),
        {"names": names},
    ).all()
    return {r.benefit_name: int(r.benefit_id) for r in rows}


def _stale_benefit(conn) -> tuple[int, str]:
    canonical = sorted({name for names in BENEFIT_TAG_TO_NAMES.values() for name in names})
    row = conn.execute(
        text(
            "SELECT benefit_name, benefit_id FROM ref.benefits "
            "WHERE benefit_name <> ALL(CAST(:names AS text[])) ORDER BY benefit_id LIMIT 1"
        ),
        {"names": canonical},
    ).first()
    if row is not None:
        return int(row.benefit_id), str(row.benefit_name)
    name = "P11 Stale Benefit"
    conn.execute(
        text("INSERT INTO ref.benefits (benefit_name, benefit_category) VALUES (:n, 'other')"),
        {"n": name},
    )
    benefit_id = conn.execute(
        text("SELECT benefit_id FROM ref.benefits WHERE benefit_name = :n"), {"n": name}
    ).scalar_one()
    return int(benefit_id), name


def _company(conn) -> int:
    return int(
        conn.execute(
            text(
                "INSERT INTO core.companies (company_name, normalized_name) "
                "VALUES ('P11 Bridge Backfill Co', 'p11 bridge backfill co') RETURNING company_id"
            )
        ).scalar_one()
    )


def _job(
    conn,
    *,
    source_id: int,
    company_id: int,
    slug: str,
    posting_date: date,
    job_category_id: int | None,
    benefits_normalized: str | None,
) -> int:
    stamp = datetime(2026, 12, 15, tzinfo=UTC)
    return int(
        conn.execute(
            text(
                """
                INSERT INTO core.jobs (
                    source_id, source_job_id, original_url, company_id, job_title,
                    posting_date, posting_date_source, first_scraped_at, last_scraped_at,
                    job_status, content_hash, job_category_id, benefits_normalized
                ) VALUES (
                    :source_id, :slug, :url, :company_id, 'P11 Bridge Backfill Job',
                    :posting_date, 'source', :ts, :ts, 'active', :hash, :cat, :benefits
                )
                RETURNING job_id
                """
            ),
            {
                "source_id": source_id,
                "slug": slug,
                "url": f"https://example.test/{slug}",
                "company_id": company_id,
                "posting_date": posting_date,
                "ts": stamp,
                "hash": f"p11-bridge-{slug}",
                "cat": job_category_id,
                "benefits": benefits_normalized,
            },
        ).scalar_one()
    )


def _benefit_names(conn, job_id: int) -> set[str]:
    return set(
        conn.execute(
            text(
                "SELECT b.benefit_name FROM bridge.job_benefits jb "
                "JOIN ref.benefits b ON b.benefit_id = jb.benefit_id "
                "WHERE jb.job_id = :j"
            ),
            {"j": job_id},
        )
        .scalars()
        .all()
    )


def _categories(conn, job_id: int) -> list[tuple[int, bool]]:
    rows = conn.execute(
        text(
            "SELECT job_category_id, is_primary FROM bridge.job_categories_map "
            "WHERE job_id = :j ORDER BY job_category_id"
        ),
        {"j": job_id},
    ).all()
    return [(int(r.job_category_id), bool(r.is_primary)) for r in rows]


def test_dry_run_then_apply_reconciles_and_is_idempotent(db_session, mod) -> None:
    conn = db_session.connection()
    benefits = _ensure_canonical_benefits(conn)
    stale_benefit_id, stale_benefit_name = _stale_benefit(conn)
    source_id = int(conn.execute(text("SELECT source_id FROM ref.sources WHERE source_code = 'remoteok'")).scalar_one())
    cat_ids = [
        int(r[0])
        for r in conn.execute(
            text("SELECT job_category_id FROM ref.job_categories ORDER BY job_category_id LIMIT 2")
        ).all()
    ]
    assert len(cat_ids) == 2
    cat1, cat2 = cat_ids
    company_id = _company(conn)
    day = date(2026, 12, 15)

    job_a = _job(
        conn,
        source_id=source_id,
        company_id=company_id,
        slug="p11-bridge-a",
        posting_date=day,
        job_category_id=cat1,
        benefits_normalized="health_insurance,dental_vision",
    )
    job_b = _job(
        conn,
        source_id=source_id,
        company_id=company_id,
        slug="p11-bridge-b",
        posting_date=day,
        job_category_id=None,
        benefits_normalized="wellness_perks",
    )
    job_c = _job(
        conn,
        source_id=source_id,
        company_id=company_id,
        slug="p11-bridge-c",
        posting_date=day,
        job_category_id=cat2,
        benefits_normalized=None,
    )

    # Pre-existing state to reconcile: one valid + one stale benefit row on
    # job_a, a wrong/inactive category mapping on job_a (should be cat1 +
    # is_primary), and a stale category row on job_c (should be cat2).
    conn.execute(
        text("INSERT INTO bridge.job_benefits (job_id, posting_date, benefit_id) VALUES (:j, :d, :b)"),
        [
            {"j": job_a, "d": day, "b": benefits["Health Insurance"]},
            {"j": job_a, "d": day, "b": stale_benefit_id},
        ],
    )
    conn.execute(
        text(
            "INSERT INTO bridge.job_categories_map (job_id, posting_date, job_category_id, is_primary) "
            "VALUES (:j, :d, :c, :p)"
        ),
        [
            {"j": job_a, "d": day, "c": cat2, "p": False},
            {"j": job_c, "d": day, "c": cat1, "p": True},
        ],
    )

    # Dry-run: reports, writes nothing.
    assert mod.backfill(conn, apply=False) == 0
    assert _benefit_names(conn, job_a) == {"Health Insurance", stale_benefit_name}
    assert _benefit_names(conn, job_b) == set()
    assert _benefit_names(conn, job_c) == set()
    assert _categories(conn, job_a) == [(cat2, False)]
    assert _categories(conn, job_b) == []
    assert _categories(conn, job_c) == [(cat1, True)]

    # Apply: stale rows removed, missing rows inserted.
    assert mod.backfill(conn, apply=True) == 0
    assert _benefit_names(conn, job_a) == {"Health Insurance", "Dental Insurance", "Vision Insurance"}
    assert _benefit_names(conn, job_b) == {"Wellness Perks"}
    assert _benefit_names(conn, job_c) == set()
    assert _categories(conn, job_a) == [(cat1, True)]
    assert _categories(conn, job_b) == []
    assert _categories(conn, job_c) == [(cat2, True)]

    # A second apply is a no-op (identical bridge state).
    before = (
        _benefit_names(conn, job_a),
        _benefit_names(conn, job_b),
        _categories(conn, job_a),
    )
    assert mod.backfill(conn, apply=True) == 0
    after = (
        _benefit_names(conn, job_a),
        _benefit_names(conn, job_b),
        _categories(conn, job_a),
    )
    assert after == before


def test_preflight_fails_when_canonical_benefit_row_missing(db_session, mod) -> None:
    conn = db_session.connection()
    _ensure_canonical_benefits(conn)
    conn.execute(text("DELETE FROM ref.benefits WHERE benefit_name = 'Wellness Perks'"))

    assert mod.backfill(conn, apply=False) == 1
    assert mod.backfill(conn, apply=True) == 1
