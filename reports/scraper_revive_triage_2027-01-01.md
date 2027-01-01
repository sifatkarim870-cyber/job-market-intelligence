# Phase 2A.6 — Quarantined-source revive triage (2027-01-01)

Live canary verdicts (`run_scraper_canary.py --only <code> --include-disabled`,
`--no-db`, read-only) for every source quarantined in Phase 0.5, plus the
earlier recovered `jobkorea_kr`/`pracuj_pl`. The purpose of 2A.6 is to fix or
revive what can be revived and keep the rest quarantined with a documented
reason — using the canary's real verdict, not the stale audit-window failures.

## Decision matrix

| Source | Group | Canary verdict | Decision | Note |
|---|---|---|---|---|
| jobkorea_kr | api | **OK** (n=3) | **REVIVED** | site recovered since 2026-12-28–30 failures; re-enabled 2027-01-01 |
| mojposao_hr | api | **OK** (n=3) | **REVIVED** | site recovered since 2026-12-31 "zero links" failure; re-enabled 2027-01-01 |
| reed | api | **OK** (n=3) | stayed enabled | Phase 0.4 fix (missing `ops.reed_search_queue` + CI seed) verified live |
| jobbkk_th | api | EMPTY (0 parsed) | stays QUARANTINED | site still not returning parseable jobs |
| emploi_ci | api | EMPTY | stays QUARANTINED | still yields an empty batch |
| jobnet_mm | api | TIMEOUT (45s) | stays QUARANTINED | fetch never completes — revisit client/backoff (2B.3) |
| maukerja_my | api | TIMEOUT (45s) | stays QUARANTINED | same — revisit client/backoff (2B.3) |
| jobvision | api | ERROR (404) | stays QUARANTINED | site endpoint restructure; update selectors/URLs before re-enabling |
| themuse | api | ERROR | stays QUARANTINED | (was already disabled pre-0.5) |
| fne_cm | browser | not probed (Needs Chrome) | stays QUARANTINED | browser canary pending local Chrome; CI-watch in 2A.7 |
| rozee_pk | browser | not probed (Needs Chrome) | stays QUARANTINED | same |

## Applies

- `config/sources.json`: `jobkorea_kr` and `mojposao_hr` set `enabled: true`
  with a `[REVIVED 2027-01-01 Phase 2A.6: first live canary OK]` note.
- Remaining disabled set: 8 Phase-0.5 sources still quarantined (list above)
  + ~259 pre-existing disabled entries (historical/`rabota_md`-style CI bot
  blocks, ATS configs disabled at registration).

## Tooling changes in this step

- Canary now resolves runner script paths against the repo root, so it works
  from any CWD (previously launched `scripts/run_x.py` relative and failed
  away from the repo).
- New `--include-disabled` (with `--only`) lets a reviver probe a quarantined
  source before re-enabling — the 2A.6 revive path.
- Automated revive decisions feed `scripts/auto_quarantine.py` (2A.5) as it
  tracks consecutive verdicts.

## Follow-ups

- Browser quarantines (`fne_cm`, `rozee_pk`) need a Chrome-enabled canary
  (2A.7 sweep) or a CI probe before a revive decision.
- TIMEOUT sources (`jobnet_mm`, `maukerja_my`) get client/backoff review in
  2B.3.
- `jobvision` needs a scraper update (new site DOM) before revive.