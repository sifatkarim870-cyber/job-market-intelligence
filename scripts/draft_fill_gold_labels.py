"""Phase 5.1: mechanical DRAFT gold fill for harness validation (read-only).

This is NOT human gold. It fills the sample's labels from the same machine
signals the pipeline already produces (required/preferred tag-list columns
for skills, title_classification_status for titles), so the only thing
being validated is the gold-set *machinery* end-to-end: sample -> filled
file -> publish_gold_metrics --gold -> report. Numbers it produces are
circular by construction and must NEVER be reported as human metrics;
the authoritative report requires a human-reviewed copy
(``gold_<id>_filled.json``).

Writes ``data/gold/gold_draft_<date>_filled.json`` (``is_draft: true``).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session

ROOT = pathlib.Path(__file__).resolve().parents[1]
GOLD_DIR = ROOT / "data" / "gold"


def _vocab_terms(session) -> tuple[list[dict], dict[str, str]]:
    rows = session.execute(text("SELECT normalized_skill_name, aliases FROM ref.skills")).all()
    terms: list[dict] = []
    alias_to_canon: dict[str, str] = {}
    for name, aliases in rows:
        if name:
            terms.append({"name": name, "aliases": list(aliases or [])})
            alias_to_canon[name] = name
            for a in aliases or []:
                alias_to_canon[a] = name
    return terms, alias_to_canon


def _tag_list_hits(tag_text: str, terms: list[dict]) -> list[str]:
    hits: list[str] = []
    low = (tag_text or "").lower()
    for t in terms:
        if not t["name"]:
            continue
        matched = t["name"].lower() in low or any((a or "").lower() in low for a in t["aliases"])
        if matched:
            hits.append(t["name"])
    return sorted(set(hits))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sample", required=True, help="sample JSON from pull_gold_label_sample.py")
    args = ap.parse_args(argv)

    payload = json.loads(pathlib.Path(args.sample).read_text(encoding="utf-8"))
    items = payload["items"]
    with get_session() as session:
        terms, alias_to_canon = _vocab_terms(session)
        title_status_rows = session.execute(
            text(
                "SELECT job_id, title_classification_status FROM core.jobs WHERE job_id = ANY(CAST(:ids AS bigint[]))"
            ),
            {"ids": [i["job_id"] for i in items if i["kind"] == "titles"]},
        ).all()
        title_status: dict[int, str] = {int(r.job_id): str(r[1] or "") for r in title_status_rows}

    filled = 0
    for item in items:
        if item["kind"] == "skills":
            item["labels"] = {
                "skills_required": _tag_list_hits(item.get("required_text", ""), terms),
                "skills_preferred": _tag_list_hits(item.get("preferred_text", ""), terms),
            }
            filled += 1
        elif item["kind"] == "titles":
            status = title_status.get(item["job_id"]) or ""
            item["labels"] = {"is_real_job": status != "excluded_non_job", "title_category": None}
            filled += 1
        # translation items stay unlabelled (mechanical signals cannot judge adequacy)

    payload["is_draft"] = True
    payload["draft_note"] = (
        "Mechanical draft from structured signals ONLY -- not human gold. "
        "For harness validation; never report as human metrics."
    )
    out = GOLD_DIR / f"gold_draft_{_dt.date.today().isoformat()}_filled.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"draft fill: {filled}/{len(items)} items labelled; translations left unlabelled")
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
