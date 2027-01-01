"""Phase 5.1: pull a deterministic human-labelling sample (read-only).

Emits ``data/gold/gold_sample_<date>.json`` -- a versioned, label-ready
sample so the human gold-label step is turnkey. Three item kinds:

* ``skills`` (default ~200): jobs with a description; the labeler marks each
  required/preferred skill (canonical names from the vocabulary) to give a
  link-level gold for skill-extraction metrics.
* ``titles`` (default ~60): diverse titles; labeler marks whether the title
  is a real job posting (''excluded_non_job'' sanity) and a plausible
  normalized title.
* ``translation`` (default ~40): non-English jobs with an NLLB
  ``description_en``; labeler marks whether the translation is adequate.

Samples are deterministic (order by job_id; a fixed seed/offset is not
needed since job_id ordering is stable within a corpus snapshot). Each item
carries ``labels: null`` placeholders; ``scripts/publish_gold_metrics.py``
consumes a filled copy. Nothing here writes to the database.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session

ROOT = pathlib.Path(__file__).resolve().parents[1]
GOLD_DIR = ROOT / "data" / "gold"
DEFAULT_SIZES = {"skills": 200, "titles": 60, "translation": 40}
DESC_PREVIEW_CHARS = 2500

_SKILLS_SQL = text(
    """
    SELECT j.job_id, j.posting_date, j.job_title,
           COALESCE(d.description_en, d.description_clean) AS description,
           COALESCE(d.required_skills_text, '') AS required_text,
           COALESCE(d.preferred_skills_text, '') AS preferred_text
    FROM core.jobs j
    JOIN core.job_descriptions d ON d.job_id = j.job_id AND d.posting_date = j.posting_date
    WHERE d.description_clean IS NOT NULL
      AND j.is_duplicate_of IS NULL
    ORDER BY j.job_id
    LIMIT :n
    """
)
_TITLES_SQL = text(
    """
    SELECT DISTINCT j.job_id, j.posting_date, j.job_title, j.title_classification_status
    FROM core.jobs j
    LEFT JOIN core.job_descriptions d ON d.job_id = j.job_id AND d.posting_date = j.posting_date
    WHERE j.is_duplicate_of IS NULL AND COALESCE(NULLIF(j.job_title, ''), '') <> ''
    ORDER BY j.job_id
    LIMIT :n
    """
)
_TRANSLATION_SQL = text(
    """
    SELECT j.job_id, j.posting_date, j.job_title, j.language_code,
           LEFT(jd.description_en, :preview) AS description_en
    FROM core.jobs j
    JOIN core.job_descriptions jd ON jd.job_id = j.job_id AND jd.posting_date = j.posting_date
    WHERE jd.description_en IS NOT NULL AND jd.description_en <> ''
      AND COALESCE(j.language_code, '') NOT IN ('', 'en')
      AND j.is_duplicate_of IS NULL
    ORDER BY j.job_id
    LIMIT :n
    """
)


def main() -> int:
    sizes = dict(DEFAULT_SIZES)
    sample: list[dict] = []

    with get_session() as session:
        rows = session.execute(_SKILLS_SQL, {"n": sizes["skills"]}).all()
        for r in rows:
            sample.append(
                {
                    "item_id": f"skills-{len(sample) + 1:04d}",
                    "kind": "skills",
                    "job_id": r.job_id,
                    "posting_date": str(r.posting_date),
                    "title": r.job_title,
                    "description": (r.description or "")[:DESC_PREVIEW_CHARS],
                    "required_text": r.required_text or "",
                    "preferred_text": r.preferred_text or "",
                    "labels": {"skills_required": [], "skills_preferred": []},
                }
            )

        rows = session.execute(_TITLES_SQL, {"n": sizes["titles"]}).all()
        for r in rows:
            sample.append(
                {
                    "item_id": f"titles-{len([i for i in sample if i['kind'] == 'titles']) + 1:04d}",
                    "kind": "titles",
                    "job_id": r.job_id,
                    "posting_date": str(r.posting_date),
                    "title": r.job_title,
                    "labels": {"is_real_job": True, "title_category": None},
                }
            )

        rows = session.execute(_TRANSLATION_SQL, {"n": sizes["translation"], "preview": DESC_PREVIEW_CHARS}).all()
        for r in rows:
            sample.append(
                {
                    "item_id": f"translation-{len([i for i in sample if i['kind'] == 'translation']) + 1:04d}",
                    "kind": "translation",
                    "job_id": r.job_id,
                    "posting_date": str(r.posting_date),
                    "title": r.job_title,
                    "language_code": r.language_code,
                    "description_en": r.description_en or "",
                    "labels": {"translation_adequate": None},
                }
            )

    now = _dt.date.today().isoformat()
    payload = {
        "schema_version": 1,
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "purpose": "human gold labels for skills (link-level), titles, and EN translation adequacy",
        "n_items": len(sample),
        "labeling_instructions": (
            "skills: keep canonical vocabulary names in skills_required / skills_preferred "
            "that the posting genuinely requires/prefers; empty lists mean 'none marked'. "
            "titles: set is_real_job false for non-job listings; title_category is free-form. "
            "translation: translation_adequate = true/false/null(unsure). Save as "
            "data/gold/gold_<id>_filled.json and run publish_gold_metrics.py --gold <that file>."
        ),
        "items": sample,
    }

    GOLD_DIR.mkdir(parents=True, exist_ok=True)
    out = GOLD_DIR / f"gold_sample_{now}.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    readme = GOLD_DIR / "README.md"
    if not readme.exists():
        readme.write_text(
            "# Gold labels\n\n"
            f"Label `{out.name}` following `labeling_instructions`, save the copy as "
            "`gold_<id>_filled.json`, then run the metric report: "
            "`python scripts/publish_gold_metrics.py --gold data/gold/gold_<id>_filled.json`.\n",
            encoding="utf-8",
        )
    print(
        f"wrote {out.relative_to(ROOT)} ({len(sample)} items: "
        f"{sizes['skills']} skills, {sizes['titles']} titles, {sizes['translation']} translation)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
