"""Phase 5.1: gold-set metrics report from human labels (read-only).

Consumes a filled gold file produced from ``pull_gold_label_sample.py``
(``data/gold/gold_<id>_filled.json``) and reports:

* skills: link-level precision/recall/F1 of the current v2 extractor
  against the human labels, overall and per confidence tier;
* titles: count + share of items marked non-job (the
  ``excluded_non_job`` sanity) and category coverage;
* translation: count + share of translations the labeler marked adequate.

Outputs ``reports/gold_metrics_<date>.json``. This is the CI metric report
for Phase 5.1 -- the recall figure it produces is the direct human-gold
successor to the 0.397/0.453 proxy numbers.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.db.session import get_session
from job_market_intel.normalization.skill_extraction import build_term_index, fetch_skill_vocabulary
from job_market_intel.normalization.skill_extraction_v2 import extract_skill_matches_v2

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"


def _skills_metrics(session, items: list[dict]) -> dict:
    vocabulary = fetch_skill_vocabulary(session)
    short_terms, long_terms = build_term_index(vocabulary)
    vocab_by_id = {e.skill_id: (e.normalized_skill_name, list(e.aliases or [])) for e in vocabulary}
    alias_to_canon = {
        a: e.normalized_skill_name for e in vocabulary for a in (e.normalized_skill_name, *(e.aliases or []))
    }

    golds: list[set[str]] = []
    preds: list[set[str]] = []
    tier_buckets: dict[str, list[set[str]]] = {t: [] for t in ("high", "medium", "low", "unknown")}
    n_labeled = 0

    for item in items:
        marks = item.get("labels") or {}
        req = marks.get("skills_required") or []
        pref = marks.get("skills_preferred") or []
        if not req and not pref:
            continue
        n_labeled += 1
        gold = {alias_to_canon.get(x, x) for x in [*req, *pref]}
        golds.append(gold)

        ev = extract_skill_matches_v2(
            item.get("description") or "",
            short_terms,
            long_terms,
            vocab_by_id,
            required_text=item.get("required_text") or "",
            preferred_text=item.get("preferred_text") or "",
        )
        pred_set: set[str] = set()
        buckets: dict[str, set[str]] = {t: set() for t in tier_buckets}
        for sid, m in ev.items():
            canon = vocab_by_id[sid][0]
            pred_set.add(canon)
            buckets.setdefault(m.confidence_tier, set()).add(canon)
        preds.append(pred_set)
        for t, s in buckets.items():
            tier_buckets.setdefault(t, []).append(s)

    def _link_metrics(p, g):
        pairs = list(zip(p, g, strict=True))
        tp = sum(len(a & b) for a, b in pairs)
        fp = sum(len(a - b) for a, b in pairs)
        fn = sum(len(b - a) for a, b in pairs)
        return {
            "true_positives": tp,
            "false_positives": fp,
            "false_negatives": fn,
            "precision": (tp / (tp + fp)) if (tp + fp) else None,
            "recall": (tp / (tp + fn)) if (tp + fn) else None,
            "f1": (2 * tp / (2 * tp + fp + fn)) if (tp or fp or fn) else None,
        }

    metrics = {"n_labeled_jobs": n_labeled, "overall": _link_metrics(preds, golds)}
    metrics["per_tier"] = {}
    for t, preds_t in tier_buckets.items():
        if any(preds_t):
            metrics["per_tier"][t] = _link_metrics(preds_t, golds)
        else:
            metrics["per_tier"][t] = None
    return metrics


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gold", required=True, help="filled gold JSON (from pull_gold_label_sample.py)")
    args = ap.parse_args(argv)

    gold = json.loads(pathlib.Path(args.gold).read_text(encoding="utf-8"))
    items = gold["items"]
    by_kind: dict[str, list[dict]] = {}
    for item in items:
        by_kind.setdefault(item["kind"], []).append(item)

    out: dict = {
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "gold_file": str(args.gold),
        "gold_schema_version": gold.get("schema_version"),
        "n_items": len(items),
        "counts_by_kind": {k: len(v) for k, v in by_kind.items()},
    }

    with get_session() as session:
        if by_kind.get("skills"):
            out["skills"] = _skills_metrics(session, by_kind["skills"])

        titles = by_kind.get("titles", [])
        if titles:
            labels = [i.get("labels") or {} for i in titles]
            real = sum(1 for lab in labels if lab.get("is_real_job"))
            out["titles"] = {
                "n_items": len(titles),
                "is_real_job_true": real,
                "is_real_job_false": len(titles) - real,
            }

        translations = by_kind.get("translation", [])
        if translations:
            marks = [i.get("labels") or {} for i in translations]
            marked = [m.get("translation_adequate") for m in marks if m.get("translation_adequate") is not None]
            out["translation"] = {
                "n_items": len(translations),
                "n_marked": len(marked),
                "adequate_share": (sum(1 for m in marked if m) / len(marked)) if marked else None,
            }

    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"gold_metrics_{_dt.date.today().isoformat()}.json"
    path.write_text(json.dumps(out, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(out, indent=2, sort_keys=True))
    print(f"wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
