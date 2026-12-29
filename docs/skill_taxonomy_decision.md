# Skill taxonomy decision (P3.6)

**Status:** Recorded 2026-12-29.

## Decision: keep the curated `ref.skills` vocabulary (do not adopt ESCO as the matching vocabulary)

`ref.skills` remains the single controlled vocabulary for extraction and
`bridge.job_skills`. ESCO is **not** adopted as the enforcement vocabulary
now; `ref.skills.esco_uri` stays an optional, currently-unpopulated enrichment
column for a future mapping layer.

Rationale:

- **Granularity/market fit.** ESCO is a broad multilingual occupational-skill
  framework; job-posting text uses marketplace-specific vocabulary ("C++",
  "Node.js", "Tableau", board-specific aliases) that does not map 1:1 onto ESCO
  concepts. Matching against a curated 524-term vocabulary is what gives the
  extractor its measured precision (0.972 on the P3.6 200-job sample).
- **Renormalization cost.** Re-keying `bridge.job_skills` (2,129,196 links) to
  new skill ids would ripple into `analytics.skill_demand_daily`,
  `analytics.job_facts.top_skills`, and every ML feature; nothing upstream
  needs ESCO today.
- **Path is open.** The schema already carries `ref.skills.esco_uri` and
  `taxonomy_version`; a later enrichment pass can populate URIs where curated
  terms have an ESCO match, without changing what the extractor matches on.

## Confidence tiers (P3.6)

`bridge.job_skills.confidence_tier` is a generated column derived from
`confidence_score`:

| tier | rule |
|---|---|
| `unknown` | `confidence_score IS NULL` |
| `high` | `>= 0.9` |
| `medium` | `>= 0.7` |
| `low` | `< 0.7` |

The current extractor records `confidence_score = 1.0` for every exact
vocabulary match, so today all 2,129,196 links are `high`. The tier column (and
`derive_confidence_tier` in `normalization/skill_extraction.py`) is ready for a
probabilistic extractor that exercises the full range.

## Required vs preferred split

`bridge.job_skills.requirement_type` is CHECK-constrained to
`('required', 'preferred')`, but the extractor stamps every match `required`:
free-text keyword matching gives no reliable required-vs-preferred signal
(document in `skill_extraction.py`). The split will be populated **where
derivable** — i.e., from a future parser that can separate sections with a
discriminating evidence source; none currently exists, so the conservative
`required` label stands. Note: `core.job_descriptions.preferred_skills_text`
(section extraction) is populated for less than 0.1% of rows and is not used
as a trigger.

## Evidence

- `reports/skill_extraction_report_2026-12-29.json` / `.md` — 200-job sample:
  precision 0.972, recall 0.397, F1 0.564 (gold = vocabulary/alias mention in
  text; automated proxy, not human labels); purity checks all 0.
- `migrations/p36_skill_confidence_tier.sql` — generated tier column + index.