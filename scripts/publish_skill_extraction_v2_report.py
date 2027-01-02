"""Phase 5.2: skill extraction v2 report vs the proxy gold (read-only).

Reproduces the deterministic 200-job sample from ``analyze_skill_extraction``
(smallest job_ids with skills) and, on that sample, compares three extractor
configurations against the same mention-based proxy gold:

* ``v1``: description-only keyword scan (all matches ``required``/1.0) --
  the live 2026-12-29 baseline (recall ~= 0.397);
* ``v2_description_only``: v2 scoring on description only (tier/requirement
  spread, identical match set to v1);
* ``v2_full``: v2 with the structured ``required_skills_text`` /
  ``preferred_skills_text`` tag-list columns added -- the Phase 5.2 recall
  lever (the gold counts mentions in all three columns; v1 only ever
  scanned one).

Outputs ``reports/skill_extraction_v2_report_<date>.json`` (and a short .md)
with per-configuration precision/recall/F1, per-tier metrics for v2_full,
the confidence-tier histogram, and the required/preferred split. Human gold
does not exist yet (5.1); this is the automated proxy signal.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session
from job_market_intel.normalization.skill_extraction import build_term_index, fetch_skill_vocabulary
from job_market_intel.normalization.skill_extraction_v2 import extract_skill_matches_v2

SAMPLE_SIZE = 200
OUT = Path(__file__).resolve().parents[1] / "reports"
TAG = date.today().isoformat()


def _mention_hits(blob: str, names: list[tuple[str, str]]) -> set[str]:
    blob = blob.lower()
    hits: set[str] = set()
    for alias, canon in names:
        if alias and alias in blob:
            hits.add(canon)
    return hits


def _metrics_link_level(preds_per_job: list[set[str]], golds_per_job: list[set[str]]) -> dict:
    """Link-level metrics (per job x skill), matching the P3.6 analyzer's unit."""
    pairs = list(zip(preds_per_job, golds_per_job, strict=True))
    tp = sum(len(p & g) for p, g in pairs)
    fp = sum(len(p - g) for p, g in pairs)
    fn = sum(len(g - p) for p, g in pairs)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return {
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "links": tp + fp,
    }


def main() -> int:
    with get_session() as session:
        sample_jobs = session.execute(
            text(
                """
                SELECT DISTINCT j.job_id,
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

        counts = session.execute(
            text(
                """
                SELECT
                  (SELECT count(*) FROM bridge.job_skills) AS links,
                  (SELECT count(DISTINCT bjs.skill_id) FROM bridge.job_skills bjs
                     WHERE bjs.extracted_by LIKE 'rule_based:description_keyword_scan_v2%') AS v2_skills_used,
                  (SELECT count(*) FROM ref.skills) AS vocabulary,
                  (SELECT count(*) FILTER (WHERE extracted_by LIKE 'rule_based:description_keyword_scan_v2%')
                     FROM bridge.job_skills) AS links_v2,
                  (SELECT count(*) FILTER (WHERE extracted_by LIKE 'rule_based:description_keyword_scan_v1%')
                     FROM bridge.job_skills) AS links_v1,
                  (SELECT count(DISTINCT job_id) FROM bridge.job_skills
                     WHERE extracted_by LIKE 'rule_based:description_keyword_scan_v2%') AS v2_jobs
                """
            )
        ).one()

    vocabulary = fetch_skill_vocabulary(session)
    short_terms, long_terms = build_term_index(vocabulary)
    vocab_by_id = {e.skill_id: (e.normalized_skill_name, list(e.aliases or [])) for e in vocabulary}
    names: list[tuple[str, str]] = []
    for e in vocabulary:
        names.append((e.normalized_skill_name, e.normalized_skill_name))
        for alias in e.aliases or []:
            names.append((alias, e.normalized_skill_name))

    sample_ids = [r.job_id for r in sample_jobs]
    live_rows = session.execute(
        text(
            """
            SELECT bjs.job_id, sk.normalized_skill_name, bjs.requirement_type, bjs.confidence_tier
            FROM bridge.job_skills bjs
            JOIN ref.skills sk ON sk.skill_id = bjs.skill_id
            WHERE bjs.job_id = ANY(CAST(:ids AS bigint[]))
              AND bjs.extracted_by LIKE 'rule_based:description_keyword_scan_v1%'
            """
        ),
        {"ids": sample_ids},
    ).all()

    golds: list[set[str]] = []
    v1_sets: list[set[str]] = []
    v2_sets: list[set[str]] = []
    live_sets: list[set[str]] = []
    tier_preds: dict[str, list[set[str]]] = {"high": [], "medium": [], "low": [], "unknown": []}
    v2_all_links = 0
    req_counts = {"required": 0, "preferred": 0}
    live_by_job: dict[int, set[str]] = {}
    for job_id, canon, _req, _tier in live_rows:
        live_by_job.setdefault(job_id, set()).add(canon)

    for job_id, descr, req_txt, pref_txt in sample_jobs:
        gold = _mention_hits(f"{descr}\n{req_txt}\n{pref_txt}", names)
        ev_full = extract_skill_matches_v2(
            descr, short_terms, long_terms, vocab_by_id, required_text=req_txt, preferred_text=pref_txt
        )
        ev_desc = extract_skill_matches_v2(descr, short_terms, long_terms, vocab_by_id)
        golds.append(gold)
        v1_sets.append({vocab_by_id[sid][0] for sid in ev_desc})
        live_sets.append(live_by_job.get(job_id, set()))

        v2_set: set[str] = set()
        tier_buckets: dict[str, set[str]] = {t: set() for t in tier_preds}
        for sid, m in ev_full.items():
            canon = vocab_by_id[sid][0]
            v2_set.add(canon)
            v2_all_links += 1
            req_counts[m.requirement_type] = req_counts.get(m.requirement_type, 0) + 1
            tier_buckets.setdefault(m.confidence_tier, set()).add(canon)
        v2_sets.append(v2_set)
        for t, s in tier_buckets.items():
            tier_preds.setdefault(t, []).append(s)

    tier_metrics = {}
    for tier, preds in tier_preds.items():
        if not any(preds):
            tier_metrics[tier] = {"precision": None, "recall": None, "f1": None, "links": 0}
            continue
        tm = _metrics_link_level(preds, golds)
        tier_metrics[tier] = tm

    report: dict[str, Any] = {
        "as_of": TAG,
        "sample_method": "deterministic 200-job sample (smallest job_id with skills); gold = "
        "vocabulary/alias mention in description+required+preferred text (automated proxy, not human labels)",
        "cardinality": {
            "links_total": counts.links,
            "links_v1": counts.links_v1,
            "links_v2": counts.links_v2,
            "v2_jobs": counts.v2_jobs,
            "v2_skills_used": counts.v2_skills_used,
            "vocabulary": counts.vocabulary,
        },
        "configurations": {
            # v1_live_rows = the persisted bridge.job_skills (what the 0.397
            # baseline measured); v1_inprocess = the same keyword logic run on
            # the sample now (extractor ceiling); v2_full = + structured columns.
            "v1_live_rows": _metrics_link_level(live_sets, golds),
            "v1_inprocess": _metrics_link_level(v1_sets, golds),
            "v2_full": _metrics_link_level(v2_sets, golds),
        },
        "tier_metrics_v2_full": tier_metrics,
        "distribution_v2_full": {
            "links": v2_all_links,
            "requirement_split": req_counts,
            "tier_histogram": {t: sum(len(s) for s in preds) for t, preds in tier_preds.items()},
        },
    }

    OUT.mkdir(parents=True, exist_ok=True)
    jp = OUT / f"skill_extraction_v2_report_{TAG}.json"
    jp.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    mp = OUT / f"skill_extraction_v2_report_{TAG}.md"
    mp.write_text(_markdown(report), encoding="utf-8")

    cfg = report["configurations"]
    live, v1, v2 = cfg["v1_live_rows"], cfg["v1_inprocess"], cfg["v2_full"]
    print(f"v1_live_rows: precision={live['precision']:.3f} recall={live['recall']:.3f} f1={live['f1']:.3f}")
    print(f"v1_inprocess: precision={v1['precision']:.3f} recall={v1['recall']:.3f} f1={v1['f1']:.3f}")
    print(f"v2_full:      precision={v2['precision']:.3f} recall={v2['recall']:.3f} f1={v2['f1']:.3f}")
    print(
        f"split: {report['distribution_v2_full']['requirement_split']} "
        f"tiers: {report['distribution_v2_full']['tier_histogram']}"
    )
    print(f"wrote {jp.name} and {mp.name}")
    return 0


def _markdown(report: dict) -> str:
    c = report["configurations"]
    lines = [
        f"# Skill extraction v2 report ({report['as_of']})",
        "",
        "Automated proxy gold (mention-based, not human labels). Per-tier metrics = "
        "each tier's match set vs the full gold set.",
        "",
        "| configuration | precision | recall | F1 |",
        "|---|---|---|---|",
    ]
    for name in ("v1_live_rows", "v1_inprocess", "v2_full"):
        m = c[name]
        lines.append(f"| {name} | {m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} |")
    lines.append("")
    lines.append("## v2_full tier metrics")
    lines.append("| tier | links | precision | recall | F1 |")
    lines.append("|---|---|---|---|---|")
    for tier, m in report["tier_metrics_v2_full"].items():
        if m.get("precision") is None:
            lines.append(f"| {tier} | 0 | - | - | - |")
        else:
            lines.append(f"| {tier} | {m['links']} | {m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} |")
    d = report["distribution_v2_full"]
    lines += [
        "",
        "## Distribution (v2_full)",
        f"- requirement split: {d['requirement_split']}",
        f"- tier histogram: {d['tier_histogram']}",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
