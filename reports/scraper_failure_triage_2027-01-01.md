# Scraper Failure Triage — 2027-01-01 (Phase 0.5, automation master plan)

Source of truth: latest GitHub Actions runs at triage time —
**API run 52980152203** (2026-12-31, 43/50 jobs OK, 7 failed) and
**browser run 52973111065** (2026-12-31, 2 failed). HTML run 53029034847 was
still `in_progress` at freeze (export step), see Phase 2/6.

Each entry records the verified failing step, the failure class, root cause
where determinable from CI logs, and the decision (FIXED / QUARANTINE / RETRY).
Quarantine = `"enabled": false` in `config/sources.json`; no source is deleted,
and quarantine is reversible.

## API jobs (run 52980152203)

| Source | Verified failure (step "Run <code> scraper") | Failure class | Decision |
|---|---|---|---|
| reed | `relation "ops.reed_search_queue" does not exist` (Postgres catalog error; 0 queries searched) — *same cause as the audit* | schema drift | **FIXED (0.4)** — migration applied to live DB. Remaining: republish `state/` to HF so CI seeds carry the table, then seed the Reed query queue (`scripts/seed_reed_queries.py`). Do **not** quarantine. |
| jobvision | ERROR in `__main__.main`; response title **"صفحه مورد نظر یافت نشد"** ("The requested page was not found") | site restructure / dead endpoint | **QUARANTINE** — update selectors/URLs in `scrapers/jobvision/`, re-run canary before re-enabling |
| mojposao_hr | "Raw records fetched: 0 … **Zero raw links fetched from MojPosao search listing**" | site/listing changed | **QUARANTINE** |
| jobbkk_th | fetch_job WARNING(s); "Successfully parsed: 0"; **Batch validation: FAILED** | site changed | **QUARANTINE** |
| jobnet_mm | repeated `client` WARNINGs; "**Zero job items discovered from JobNet search directory**" | site directory changed | **QUARANTINE** |
| emploi_ci | "Batch validation: **FAILED**" (0 rows) | site changed | **QUARANTINE** |
| maukerja_my | repeated client WARNINGs; **job timed out after 60 minutes** (GitHub action timeout, not a code exit) | rate-limit/perf loop | **QUARANTINE** — investigate client backoff/stop conditions before re-enabling |

## Browser jobs (run 52973111065)

| Source | Verified failure | Failure class | Decision |
|---|---|---|---|
| fne_cm | "**Skip rate 100.0% exceeds the configured maximum of 50.0%.** HTML scraper's field names or required fields…" | selector/schema mismatch with live site | **QUARANTINE** |
| rozee_pk | "**Zero raw records received from HTML scraper.** The feed may be down, rate-limiting this client…" | feed down / blocked | **QUARANTINE** |

Both browser failures also logged
`ERROR: new row for relation "scraping_sessions" violates check constraint`
(`ck_scraping_sessions_finished_after_started`) on the session-close path —
i.e. a failed run cannot record its own telemetry. That is tracked as a
separate bug under Phase 2B (telemetry) and explains part of the stale
`ops.scraping_sessions` picture (sessions end 2026-12-20 while CI kept
running).

## Cross-cutting observations

1. All 7 API + 2 browser failures are in `Run <code> scraper` steps, not in
   dependency install — confirmed by the step-level log evidence.
2. `jobkorea_kr` and `pracuj_pl` (failing 2026-12-28..30) were **NOT** in the
   failing set on 2026-12-31 — consistent with transient site flakiness, so
   they are left enabled with a canary watch.
3. Zero-row runs are correctly treated as breakage by the pipeline
   (batch validation FAILED → job fails) rather than silent success — good.
4. The quarantine list can move back: fix the scraper (fresh site DOM), then
   re-enable after a green local run and a green canary job.

## Applied changes

- `config/sources.json`: `"enabled": false` for
  `jobvision, mojposao_hr, jobbkk_th, jobnet_mm, emploi_ci, maukerja_my`
  (API) and `fne_cm, rozee_pk` (browser). `reed` stays **enabled** (fixed;
  blocked on HF state republish + queue seeding).
- See `docs/AUTOMATION_MASTER_PLAN.md` Phase 0.5 for status tracking.