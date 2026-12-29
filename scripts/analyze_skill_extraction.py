"""P3.6: skill-extraction validation report (read-only).

Produces ``reports/skill_extraction_report_2026-12-29.{json,md}`` with:

  * cardinality: links, jobs with skills, skills used, coverage;
  * requirement-type split (required/preferred -- currently all ``required``);
  * confidence-tier histogram (generated column from P3.6);
  * a deterministic 200-job skills-level precision/recall sample;
  * SQL purity checks (constraint violations that should be impossible).

Method caveat (documented, not hidden): the "gold" for the sample is an
automated proxy -- a skills-vocabulary term counts as expected when its name
(or an alias) appears in the job's description / required / preferred text.
This measures extraction agreement with the *text*, not human labelling.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session

SAMPLE_SIZE = 200
OUT = Path(__file__).resolve().parents[1] / "reports"
TAG = "2026-12-29"


def _mention_hits(blob: str, names: list[tuple[str, str]]) -> set[str]:
    blob = blob.lower()
    hits: set[str] = set()
    for alias, canon in names:
        if alias and alias in blob:
            hits.add(canon)
    return hits


def main() -> int:
    with get_session() as session:
        counts = session.execute(
            text(
                """
                SELECT
                  (SELECT count(*) FROM bridge.job_skills) AS links,
                  (SELECT count(*) FILTER (WHERE j.is_duplicate_of IS NULL) FROM core.jobs j) AS total_jobs,
                  (SELECT count(DISTINCT bjs.job_id) FROM bridge.job_skills bjs
                     JOIN core.jobs j ON j.job_id=bjs.job_id AND j.posting_date=bjs.posting_date
                    WHERE j.is_duplicate_of IS NULL) AS jobs_with_skills,
                  (SELECT count(DISTINCT bjs.skill_id) FROM bridge.job_skills bjs) AS skills_used,
                  (SELECT count(*) FROM ref.skills) AS vocabulary
                """
            )
        ).one()

        req_split = session.execute(
            text("SELECT requirement_type, count(*) FROM bridge.job_skills GROUP BY requirement_type ORDER BY 1")
        ).all()

        tiers = session.execute(
            text("SELECT COALESCE(confidence_tier, 'unknown'), count(*) FROM bridge.job_skills GROUP BY 1 ORDER BY 1")
        ).all()

        purity = session.execute(
            text(
                """
                SELECT
                  count(*) FILTER (
                    WHERE confidence_score IS NOT NULL
                      AND (confidence_score < 0 OR confidence_score > 1)
                  ) AS bad_conf,
                  count(*) FILTER (WHERE requirement_type NOT IN ('required','preferred')) AS bad_req,
                  count(*) FILTER (
                    WHERE confidence_tier IS NULL
                      OR confidence_tier NOT IN ('unknown','low','medium','high')
                  ) AS bad_tier
                FROM bridge.job_skills
                """
            )
        ).one()

        # Deterministic sample: 200 jobs that have skills, smallest job_id first.
        sample_jobs = session.execute(
            text(
                """
                SELECT DISTINCT j.job_id, j.job_title,
                       COALESCE(d.description_clean, '') AS descr,
                       COALESCE(d.required_skills_text, '') AS required_txt,
                       COALESCE(d.preferred_skills_text, '') AS preferred_txt
                FROM bridge.job_skills bjs
                JOIN core.jobs j ON j.job_id=bjs.job_id AND j.posting_date=bjs.posting_date
                LEFT JOIN core.job_descriptions d ON d.job_id=j.job_id AND d.posting_date=j.posting_date
                WHERE j.is_duplicate_of IS NULL
                ORDER BY j.job_id
                LIMIT :n
                """
            ),
            {"n": SAMPLE_SIZE},
        ).all()

        vocab = session.execute(
            text("SELECT normalized_skill_name, aliases FROM ref.skills WHERE normalized_skill_name IS NOT NULL")
        ).all()

        extracted_rows = session.execute(
            text(
                """
                SELECT bjs.job_id, sk.normalized_skill_name
                FROM bridge.job_skills bjs
                JOIN ref.skills sk ON sk.skill_id = bjs.skill_id
                WHERE bjs.job_id = ANY(CAST(:ids AS bigint[]))
                """
            ),
            {"ids": [r.job_id for r in sample_jobs]},
        ).all()

    # Build job_id -> canonical extracted skill names.
    extracted: dict[int, set[str]] = {}
    for row in extracted_rows:
        extracted.setdefault(row.job_id, set()).add(row.normalized_skill_name)

    # Build alias -> canonical name for mention matching.
    names: list[tuple[str, str]] = []
    for row in vocab:
        for alias in [row.normalized_skill_name, *(row.aliases or [])]:
            if isinstance(alias, str) and alias.strip():
                names.append((alias.strip().lower(), row.normalized_skill_name))

    tp = fp = fn = 0
    per_job: list[dict] = []
    for r in sample_jobs:
        blob = " ".join([r.job_title or "", r.descr, r.required_txt, r.preferred_txt])
        mentions = _mention_hits(blob, names)
        got = extracted.get(r.job_id, set())
        j_tp = len(got & mentions)
        j_fp = len(got - mentions)
        j_fn = len(mentions - got)
        tp += j_tp
        fp += j_fp
        fn += j_fn
        per_job.append(
            {
                "job_id": r.job_id,
                "extracted": sorted(got),
                "expected": sorted(mentions),
                "tp": j_tp,
                "fp": j_fp,
                "fn": j_fn,
            }
        )

    precision = tp / (tp + fp) if (tp + fp) else None
    recall = tp / (tp + fn) if (tp + fn) else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else None

    report = {
        "as_of": date(2026, 12, 29).isoformat(),
        "sample_method": (
            "skills-level precision/recall over a deterministic 200-job sample (smallest job_id "
            "with skills); gold = vocabulary/alias mention in title+description+required+preferred "
            "text (automated proxy, not human labels)"
        ),
        "cardinality": dict(counts._mapping),
        "requirement_split": {k: int(v) for k, v in req_split},
        "confidence_tiers": {k: int(v) for k, v in tiers},
        "purity_checks": dict(purity._mapping),
        "sample": {
            "n_jobs": len(sample_jobs),
            "true_positives": tp,
            "false_positives": fp,
            "false_negatives": fn,
            "precision": precision,
            "recall": recall,
            "f1": f1,
        },
    }

    OUT.mkdir(exist_ok=True)
    (OUT / f"skill_extraction_report_{TAG}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    lines = [
        "# Skill extraction validation report (P3.6)",
        "",
        f"- **As of:** {report['as_of']}",
        f"- **Method:** {report['sample_method']}",
        "",
        "## Cardinality",
        "| metric | value |",
        "|---|---:|",
    ]
    lines += [f"| {k} | {v:,} |" for k, v in sorted(report["cardinality"].items())]
    lines += ["", "## Requirement split", "| type | links |", "|---|---:|"]
    lines += [f"| {k} | {v:,} |" for k, v in sorted(report["requirement_split"].items())]
    lines += ["", "## Confidence tiers", "| tier | links |", "|---|---:|"]
    lines += [f"| {k} | {v:,} |" for k, v in sorted(report["confidence_tiers"].items())]
    lines += ["", "## Sample precision / recall (skills level)", "| metric | value |", "|---|---:|"]
    lines += [
        f"| {k} | {v if v is None else round(v, 4)} |"
        for k, v in [
            ("jobs", report["sample"]["n_jobs"]),
            ("TP", report["sample"]["true_positives"]),
            ("FP", report["sample"]["false_positives"]),
            ("FN", report["sample"]["false_negatives"]),
            ("precision", report["sample"]["precision"]),
            ("recall", report["sample"]["recall"]),
            ("f1", report["sample"]["f1"]),
        ]
    ]
    lines += ["", "## Purity checks (must be 0)", "| check | violations |", "|---|---:|"]
    lines += [f"| {k} | {v:,} |" for k, v in sorted(report["purity_checks"].items())]
    (OUT / f"skill_extraction_report_{TAG}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(
        f"skill extraction report: {len(sample_jobs)} sampled jobs, "
        f"precision={report['sample']['precision']}, recall={report['sample']['recall']}, "
        f"f1={report['sample']['f1']}"
    )
    print(f"wrote {OUT / f'skill_extraction_report_{TAG}.json'} and .md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
