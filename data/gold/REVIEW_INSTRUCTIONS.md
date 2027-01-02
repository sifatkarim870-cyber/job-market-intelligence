# How to review the 89 flagged gold items

Open `data/gold/review_sheet_2027-01-03.csv` in Excel or Google Sheets (it's UTF-8 with BOM, so accents are fine).

## What to do per row
1. Read `title` + `description` (full text; the earlier quick pass read only the first ~900 chars — that's why it missed things).
2. Decide what skills the posting **genuinely requires** vs **prefers** (best-effort, from the text).
3. Keep the canonical skill names — the full 524-term vocabulary is in `reports/gold_label_quality_2027-01-03.md`? no — see below.
4. Fill `decision` (keep / override), and if overriding put the canonical names in `new_required` / `new_preferred` separated by ` | `. Optional `note`.

## Canonical vocabulary (names you may use)
The vocabulary lives in the DB (`ref.skills.normalized_skill_name`). Ask me to print any slice, or just use the names that appear in `current_required/current_preferred` and add/remove from those.

## Two ways to hand it back
- **A (easiest):** reply with only the changes, one per line:
  `item_id | required: comm. driving license | preferred: -`
  I'll merge, re-run `publish_gold_metrics.py --gold ..._human.json`, and update the plan.
- **B:** edit the CSV (fill `new_required`/`new_preferred` only for rows you change), save, and tell me the path; I'll merge.

## Scope tips
- You don't have to do all 89. The ~32 low/medium-confidence rows matter most; the rest are mostly
  'quick pass forgot an explicit skill in the tail' — quick to confirm or adjust.
- Items with `decision = keep` need no label edits.
