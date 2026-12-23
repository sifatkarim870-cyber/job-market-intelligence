"""Integration tests for scripts/dedup_source_natural_keys.py (P1.1).

Covers the exact dry-run report and every child/FK table the script re-points
or migrates: core.jobs.is_duplicate_of, salary.salary_history,
audit.job_status_history, audit.job_field_changes, bridge.job_skills,
bridge.job_benefits, bridge.job_languages, bridge.job_categories_map, plus
salary/description preservation and loser deletion.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.requires_live_db

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "dedup_source_natural_keys.py"


@pytest.fixture
def mod():
    sys.modules.pop("dedup_source_natural_keys_under_test", None)
    spec = importlib.util.spec_from_file_location("dedup_source_natural_keys_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["dedup_source_natural_keys_under_test"] = module
    spec.loader.exec_module(module)
    return module


def _ensure_refs(conn) -> dict[str, int]:
    """Pick (or create) the two skills and one row in each bridge lookup table."""
    category_id = conn.execute(text("SELECT skill_category_id FROM ref.skill_categories ORDER BY 1 LIMIT 1")).scalar()
    if category_id is None:
        category_id = conn.execute(
            text(
                "INSERT INTO ref.skill_categories (category_name) "
                "VALUES ('P11 test category') RETURNING skill_category_id"
            )
        ).scalar_one()
    skill_ids = [int(r[0]) for r in conn.execute(text("SELECT skill_id FROM ref.skills ORDER BY 1 LIMIT 2")).all()]
    while len(skill_ids) < 2:
        index = len(skill_ids) + 1
        skill_ids.append(
            int(
                conn.execute(
                    text(
                        "INSERT INTO ref.skills (skill_name, normalized_skill_name, skill_category_id) "
                        "VALUES (:name, :name, :cat) RETURNING skill_id"
                    ),
                    {"name": f"p11-test-skill-{index}", "cat": category_id},
                ).scalar_one()
            )
        )
    benefit_id = conn.execute(text("SELECT benefit_id FROM ref.benefits ORDER BY 1 LIMIT 1")).scalar()
    if benefit_id is None:
        benefit_id = conn.execute(
            text("INSERT INTO ref.benefits (benefit_name) VALUES ('P11 Benefit') RETURNING benefit_id")
        ).scalar_one()
    language_id = conn.execute(text("SELECT language_id FROM ref.languages ORDER BY 1 LIMIT 1")).scalar()
    if language_id is None:
        language_id = conn.execute(
            text(
                "INSERT INTO ref.languages (iso_code, language_name) "
                "VALUES ('p11', 'P11 Language') RETURNING language_id"
            )
        ).scalar_one()
    job_category_id = conn.execute(text("SELECT job_category_id FROM ref.job_categories ORDER BY 1 LIMIT 1")).scalar()
    if job_category_id is None:
        job_category_id = conn.execute(
            text(
                "INSERT INTO ref.job_categories (code, label) "
                "VALUES ('P11_CAT', 'P11 Category') RETURNING job_category_id"
            )
        ).scalar_one()
    return {
        "skill_a": skill_ids[0],
        "skill_b": skill_ids[1],
        "benefit_id": int(benefit_id),
        "language_id": int(language_id),
        "job_category_id": int(job_category_id),
    }


def _company(conn) -> int:
    return int(
        conn.execute(
            text(
                "INSERT INTO core.companies (company_name, normalized_name) "
                "VALUES ('P11 Dedup Co', 'p11 dedup co') RETURNING company_id"
            )
        ).scalar_one()
    )


def _job(
    conn,
    *,
    source_id: int,
    company_id: int,
    source_job_id: str,
    posting_date: date,
    last_scraped_at: datetime,
    is_duplicate_of: int | None = None,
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
                    :source_id, :source_job_id, :url, :company_id, 'P11 Test Job',
                    :posting_date, 'source', :ts, :ts, 'active', :hash, :dup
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
                "ts": last_scraped_at,
                "hash": f"p11-hash-{source_job_id}-{posting_date}",
                "dup": is_duplicate_of,
            },
        ).scalar_one()
    )


def _description(conn, job_id: int, posting_date: date) -> None:
    conn.execute(
        text(
            "INSERT INTO core.job_descriptions (job_id, posting_date, description_clean) "
            "VALUES (:job_id, :posting_date, 'P11 description')"
        ),
        {"job_id": job_id, "posting_date": posting_date},
    )


def _salary(conn, job_id: int, posting_date: date, *, min_amount=None, max_amount=None) -> None:
    conn.execute(
        text(
            "INSERT INTO salary.job_salaries "
            "(job_id, posting_date, salary_min, salary_max, salary_disclosed) "
            "VALUES (:job_id, :posting_date, :min_amount, :max_amount, :disclosed)"
        ),
        {
            "job_id": job_id,
            "posting_date": posting_date,
            "min_amount": min_amount,
            "max_amount": max_amount,
            "disclosed": min_amount is not None or max_amount is not None,
        },
    )


def _child_rows(conn, job_id: int, posting_date: date, refs: dict[str, int]) -> dict[str, int]:
    """Insert one row in every re-pointed/migrated child table for a job."""
    ids: dict[str, int] = {}
    ids["salary_history_id"] = int(
        conn.execute(
            text(
                "INSERT INTO salary.salary_history "
                "(job_id, posting_date, observed_at, salary_min, salary_max) "
                "VALUES (:job_id, :posting_date, now(), 100000, 120000) "
                "RETURNING salary_history_id"
            ),
            {"job_id": job_id, "posting_date": posting_date},
        ).scalar_one()
    )
    ids["history_id"] = int(
        conn.execute(
            text(
                "INSERT INTO audit.job_status_history "
                "(job_id, posting_date, old_status, new_status) "
                "VALUES (:job_id, :posting_date, 'active', 'closed') "
                "RETURNING history_id"
            ),
            {"job_id": job_id, "posting_date": posting_date},
        ).scalar_one()
    )
    ids["change_id"] = int(
        conn.execute(
            text(
                "INSERT INTO audit.job_field_changes "
                "(job_id, posting_date, field_name, old_value, new_value) "
                "VALUES (:job_id, :posting_date, 'job_title', 'old', 'new') "
                "RETURNING change_id"
            ),
            {"job_id": job_id, "posting_date": posting_date},
        ).scalar_one()
    )
    conn.execute(
        text(
            "INSERT INTO bridge.job_skills "
            "(job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by) "
            "VALUES (:job_id, :posting_date, :skill_id, 'required', 1.0, 'p11_test')"
        ),
        {"job_id": job_id, "posting_date": posting_date, "skill_id": refs["skill_a"]},
    )
    conn.execute(
        text(
            "INSERT INTO bridge.job_benefits (job_id, posting_date, benefit_id) "
            "VALUES (:job_id, :posting_date, :benefit_id)"
        ),
        {"job_id": job_id, "posting_date": posting_date, "benefit_id": refs["benefit_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO bridge.job_languages "
            "(job_id, posting_date, language_id, proficiency_level, is_required) "
            "VALUES (:job_id, :posting_date, :language_id, 'fluent', true)"
        ),
        {"job_id": job_id, "posting_date": posting_date, "language_id": refs["language_id"]},
    )
    conn.execute(
        text(
            "INSERT INTO bridge.job_categories_map "
            "(job_id, posting_date, job_category_id, is_primary) "
            "VALUES (:job_id, :posting_date, :category_id, true)"
        ),
        {"job_id": job_id, "posting_date": posting_date, "category_id": refs["job_category_id"]},
    )
    return ids


class TestDedupSourceNaturalKeys:
    def test_dry_run_report_lists_exact_rows_and_changes_nothing(self, db_session, mod, tmp_path) -> None:
        conn = db_session.connection()
        refs = _ensure_refs(conn)
        source_id = int(
            conn.execute(text("SELECT source_id FROM ref.sources WHERE source_code = 'remoteok'")).scalar_one()
        )
        company_id = _company(conn)
        winner_date = date(2026, 12, 15)
        loser_date = date(2026, 11, 15)
        winner_id = _job(
            conn,
            source_id=source_id,
            company_id=company_id,
            source_job_id="p11-dry-run-1",
            posting_date=winner_date,
            last_scraped_at=datetime(2026, 12, 20, tzinfo=UTC),
        )
        loser_id = _job(
            conn,
            source_id=source_id,
            company_id=company_id,
            source_job_id="p11-dry-run-1",
            posting_date=loser_date,
            last_scraped_at=datetime(2026, 11, 20, tzinfo=UTC),
        )
        pointer_id = _job(
            conn,
            source_id=source_id,
            company_id=company_id,
            source_job_id="p11-dry-run-pointer",
            posting_date=date(2026, 12, 1),
            last_scraped_at=datetime(2026, 12, 1, tzinfo=UTC),
            is_duplicate_of=loser_id,
        )
        _description(conn, winner_id, winner_date)
        _description(conn, loser_id, loser_date)
        _salary(conn, winner_id, winner_date, min_amount=None, max_amount=None)
        _salary(conn, loser_id, loser_date, min_amount=100000, max_amount=120000)
        child_ids = _child_rows(conn, loser_id, loser_date, refs)
        # Colliding winner skill row: loser also has refs['skill_a']/'required' in _child_rows.
        conn.execute(
            text(
                "INSERT INTO bridge.job_skills "
                "(job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by) "
                "VALUES (:job_id, :posting_date, :skill_id, 'required', 1.0, 'p11_test')"
            ),
            {"job_id": winner_id, "posting_date": winner_date, "skill_id": refs["skill_a"]},
        )
        report_path = tmp_path / "p11_dry_run.json"

        summary = mod.deduplicate_source_keys(conn, dry_run=True, report_path=report_path)

        payload = json.loads(report_path.read_text(encoding="utf-8"))
        assert payload["mode"] == "dry-run"
        assert payload["summary"]["groups"] >= 1
        pair = next(
            row
            for row in payload["duplicate_map"]
            if row["source_job_id"] == "p11-dry-run-1" and row["loser_id"] == loser_id
        )
        assert pair["winner_id"] == winner_id
        assert str(pair["winner_date"]) == str(winner_date)
        assert str(pair["loser_date"]) == str(loser_date)
        affected = payload["affected_rows"]
        assert any(
            row["job_id"] == pointer_id and row["new_target"] == winner_id
            for row in affected["core.jobs.is_duplicate_of"]
        )
        assert any(
            row["salary_history_id"] == child_ids["salary_history_id"] for row in affected["salary.salary_history"]
        )
        assert any(row["history_id"] == child_ids["history_id"] for row in affected["audit.job_status_history"])
        assert any(row["change_id"] == child_ids["change_id"] for row in affected["audit.job_field_changes"])
        assert any(row["skill_id"] == refs["skill_a"] and row["collides"] for row in affected["bridge.job_skills"])
        assert any(row["benefit_id"] == refs["benefit_id"] for row in affected["bridge.job_benefits"])
        assert any(row["language_id"] == refs["language_id"] for row in affected["bridge.job_languages"])
        assert any(row["job_category_id"] == refs["job_category_id"] for row in affected["bridge.job_categories_map"])
        assert any(row["loser_id"] == loser_id for row in affected["salary.job_salaries"])
        assert any(row["loser_id"] == loser_id for row in affected["core.job_descriptions"])
        assert summary["loser_salary_amounts_merged_into_winner"] >= 1

        # Dry run must not mutate any row.
        assert (
            conn.execute(text("SELECT count(*) FROM core.jobs WHERE job_id = :id"), {"id": loser_id}).scalar_one() == 1
        )
        assert (
            conn.execute(
                text("SELECT is_duplicate_of FROM core.jobs WHERE job_id = :id"), {"id": pointer_id}
            ).scalar_one()
            == loser_id
        )
        assert (
            conn.execute(
                text("SELECT job_id FROM salary.salary_history WHERE salary_history_id = :id"),
                {"id": child_ids["salary_history_id"]},
            ).scalar_one()
            == loser_id
        )

    def test_apply_repoints_all_children_and_deletes_loser(self, db_session, mod) -> None:
        conn = db_session.connection()
        refs = _ensure_refs(conn)
        source_id = int(
            conn.execute(text("SELECT source_id FROM ref.sources WHERE source_code = 'remoteok'")).scalar_one()
        )
        company_id = _company(conn)
        winner_date = date(2026, 12, 15)
        loser_date = date(2026, 11, 15)
        winner_id = _job(
            conn,
            source_id=source_id,
            company_id=company_id,
            source_job_id="p11-apply-1",
            posting_date=winner_date,
            last_scraped_at=datetime(2026, 12, 20, tzinfo=UTC),
        )
        loser_id = _job(
            conn,
            source_id=source_id,
            company_id=company_id,
            source_job_id="p11-apply-1",
            posting_date=loser_date,
            last_scraped_at=datetime(2026, 11, 20, tzinfo=UTC),
        )
        pointer_id = _job(
            conn,
            source_id=source_id,
            company_id=company_id,
            source_job_id="p11-apply-pointer",
            posting_date=date(2026, 12, 1),
            last_scraped_at=datetime(2026, 12, 1, tzinfo=UTC),
            is_duplicate_of=loser_id,
        )
        _description(conn, winner_id, winner_date)
        _description(conn, loser_id, loser_date)
        _salary(conn, winner_id, winner_date, min_amount=None, max_amount=None)
        _salary(conn, loser_id, loser_date, min_amount=100000, max_amount=120000)
        child_ids = _child_rows(conn, loser_id, loser_date, refs)
        # Winner already has skill_a/'required' (collides) and skill_b/'preferred' (kept).
        for skill_id, requirement in ((refs["skill_a"], "required"), (refs["skill_b"], "preferred")):
            conn.execute(
                text(
                    "INSERT INTO bridge.job_skills "
                    "(job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by) "
                    "VALUES (:job_id, :posting_date, :skill_id, :req, 1.0, 'p11_test')"
                ),
                {"job_id": winner_id, "posting_date": winner_date, "skill_id": skill_id, "req": requirement},
            )
        # Loser also has a non-colliding skill_b/'required' plus skill_a/'required'.
        conn.execute(
            text(
                "INSERT INTO bridge.job_skills "
                "(job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by) "
                "VALUES (:job_id, :posting_date, :skill_id, 'required', 0.8, 'p11_test')"
            ),
            {"job_id": loser_id, "posting_date": loser_date, "skill_id": refs["skill_b"]},
        )

        summary = mod.deduplicate_source_keys(conn, dry_run=False)

        assert summary["repointed_is_duplicate_of"] >= 1
        assert summary["repointed_salary_history"] >= 1
        assert summary["repointed_status_history"] >= 1
        assert summary["repointed_field_changes"] >= 1
        assert summary["migrated_skills"] >= 1
        assert summary["migrated_benefits"] >= 1
        assert summary["migrated_languages"] >= 1
        assert summary["migrated_categories"] >= 1
        assert summary["losers_deleted"] >= 1

        # Loser is gone; pointer now targets the winner.
        assert (
            conn.execute(text("SELECT count(*) FROM core.jobs WHERE job_id = :id"), {"id": loser_id}).scalar_one() == 0
        )
        assert (
            conn.execute(
                text("SELECT is_duplicate_of FROM core.jobs WHERE job_id = :id"), {"id": pointer_id}
            ).scalar_one()
            == winner_id
        )
        # History/audit rows survived and point at the winner + winner_date.
        for table, id_column, id_value in (
            ("salary.salary_history", "salary_history_id", child_ids["salary_history_id"]),
            ("audit.job_status_history", "history_id", child_ids["history_id"]),
            ("audit.job_field_changes", "change_id", child_ids["change_id"]),
        ):
            row = conn.execute(
                text(f"SELECT job_id, posting_date FROM {table} WHERE {id_column} = :id"),
                {"id": id_value},
            ).one()
            assert row.job_id == winner_id
            assert row.posting_date == winner_date
        # Bridge rows were migrated with winner_date; colliding skill not duplicated.
        for table, id_column, id_value in (
            ("bridge.job_benefits", "benefit_id", refs["benefit_id"]),
            ("bridge.job_languages", "language_id", refs["language_id"]),
            ("bridge.job_categories_map", "job_category_id", refs["job_category_id"]),
        ):
            rows = conn.execute(
                text(f"SELECT job_id, posting_date FROM {table} WHERE {id_column} = :id ORDER BY job_id"),
                {"id": id_value},
            ).all()
            assert [(r.job_id, r.posting_date) for r in rows] == [(winner_id, winner_date)]
        skills = conn.execute(
            text(
                "SELECT skill_id, requirement_type FROM bridge.job_skills "
                "WHERE job_id = :winner ORDER BY skill_id, requirement_type"
            ),
            {"winner": winner_id},
        ).all()
        assert {(r.skill_id, r.requirement_type) for r in skills} == {
            (refs["skill_a"], "required"),
            (refs["skill_b"], "required"),
            (refs["skill_b"], "preferred"),
        }
        # Winner's missing salary amount was filled from the loser before deletion.
        salary = conn.execute(
            text("SELECT job_id, salary_min, salary_max FROM salary.job_salaries WHERE job_id IN (:w, :l)"),
            {"w": winner_id, "l": loser_id},
        ).all()
        assert len(salary) == 1
        assert salary[0].job_id == winner_id
        assert float(salary[0].salary_min) == 100000.0
        assert float(salary[0].salary_max) == 120000.0
        # Only the winner's description remains.
        assert (
            conn.execute(
                text("SELECT count(*) FROM core.job_descriptions WHERE job_id IN (:w, :l)"),
                {"w": winner_id, "l": loser_id},
            ).scalar_one()
            == 1
        )
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM ("
                    "  SELECT 1 FROM core.jobs WHERE source_id = :s AND source_job_id = 'p11-apply-1' "
                    "  GROUP BY source_id, source_job_id HAVING count(*) > 1"
                    ") t"
                ),
                {"s": source_id},
            ).scalar_one()
            == 0
        )
