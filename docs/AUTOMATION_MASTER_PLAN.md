# Automation Master Plan — Job Market Intelligence Platform

**Created:** 2027-01-01 · **Baseline audit:** 2026-12-31 (independent re-audit)
**Status legend:** `[ ]` not started · `[~]` in progress · `[x]` done · `[!]` blocked

> Canonical, checklist-style tracking for the phased plan to make the project
> tidy, fully automated, with every scraper verified and an open door for
> adding any future source. Derived from the 2026-12-31 re-audit; update this
> file as phases complete. Never let this plan and the audit report disagree.

---

## Baseline (verified 2026-12-31)

- Corpus **938,311 rows** / **11,074 boards with data** / `ref.sources` 11,269 (11,128 active) / registry 11,119 (10,858 enabled).
- **93 bespoke scraper packages** + 3 generic engines (HTML 10,994 configs / browser 35 configs / `builtin`).
- 25 migrations · 10 schemas · 122 tables · 1,419 indexes (all valid) · `core.jobs` 60 monthly partitions + default.
- Tests: 264 files / 5,509 tests (5,392 unit + 117 integration) · full suite 5,410 passed / 99 skipped / 0 failed · integration 114 passed / 3 skipped / 0 failed · ruff/mypy clean.
- Known failures at audit: last 6 API + last 5 browser workflow runs failed; HF remote 32,261 shard files vs ledger `sum(last_rows)` 488,796 (21,187 unreferenced files / 3.75 GB); no verified restore drill; telemetry stale (sessions end 2026-12-20).
- Git HEAD `ea31490f` (main); dirty files at audit: `reports/hf_export_monitor_2026-12-30.{json,md}` + 5 untracked scratch scripts.

### Live drift noted during Phase 0.1 (2027-01-01)

- **Corpus has grown since the audit:** `core.jobs` = **966,615** on 2027-01-01 (audit snapshot 2026-12-31: 938,311). Canonical 929,542 / dup-flagged 37,073; `job_descriptions` 966,615; `job_salaries` 963,048; `job_skills` 2,129,196; `job_benefits` 186,372; `job_categories_map` 237,677; `ci_merged_shards` 252,839.
- **Last nightly sync terminated unexpectedly** (Scheduled Task result `0x8007042B` = 1067, run 2026-12-31 03:20; next run 2027-01-01 03:20 returned final rc 267009) — same HF-429-retry period as the audit. This is an automation-reliability item for Phase 2/6.
- **`analytics.job_facts` was stale:** 938,311 vs `core.jobs` — the sync exited before (or after) the matview refresh. **Fixed 2027-01-01 during Phase 0.1/0.3 work** (`REFRESH MATERIALIZED VIEW CONCURRENTLY`; now 966,615 = `core.jobs`). Matview==jobs must become a Phase 6 orchestrator invariant.

---

## Automation Gap Matrix

| # | Operation | Before | After | Phase |
|---|---|---|---|---|
| 1 | Scheduled scraping | Partial (6/5 runs failing) | Self-healing + auto-quarantine | 2 |
| 2 | Nightly sync | Automated (`run_corpus_sync.cmd`) | Full orchestrator + alerting | 0/6 |
| 3 | HF export + watchdog | Automated | Manifest-based atomic release | 3 |
| 4 | Metrics publication | Manual / stale | Auto after every merge | 6 |
| 5 | Docs figures | Manual / stale | Generated + CI accuracy check | 6 |
| 6 | Fresh full backup | Manual (2.5 GB dumps) | Auto `pg_dump -Fc` post-sync + retention | 0 |
| 7 | Restore drill | Never done | Scheduled restore test | 0 |
| 8 | DB maintenance | Manual | Auto vacuum/analyze + scorecard | 6 |
| 9 | DQ scorecards | Not built | Auto per source/day | 1 |
| 10 | Scraper verification | None (fixtures only) | Weekly canary all scrapers + engine samples | 2 |
| 11 | Per-source telemetry | Stale | CI → `ops` tables → status board | 2 |
| 12 | Alerts | Partial | Central notifier + thresholds | 6 |
| 13 | Dep/security audit | Manual | `pip-audit` + secret scan in CI | 6 |
| 14 | Quality gates | quality.yml | + DB tests + canaries | 2/6 |
| 15 | Adding a source | Mostly manual | Scaffold CLI + one-command register | 7 |

---

## Phase 0 — Protect & Stabilize the Critical Path

**Goal:** proven-recoverable, secured, schema-correct baseline. Nothing later starts until this is green.

- [x] **0.1 Verified backup + restore drill** — `pg_dump -Fc`, restore into isolated DB, compare counts + integrity, checksum. **PASS 2027-01-01.**
  - Dump: `DataBase\backups\2027-01-01\job_market_intelligence_20270101_013032.dump` = **1,440,762,438 B**, `pg_dump` exit 0, sha256 `476097c7…c1ac36b4` (`.sha256` written).
  - Restore into `restore_drill_20270101`: `pg_restore` exit 0; **30+/30+ tables, views, buses and invariants match live=drill exactly** (jobs 966,615 / descriptions 966,615 / salaries 963,048 / skills 2,129,196 / ref.sources 11,269 / ci_merged_shards 252,839, …); index sets identical (all-valid 1,419 per audit method; 0 invalid, 0 unvalidated constraints). Drill DB dropped after verification; dump + counts + checksum retained in `DataBase\backups\2027-01-01\`.
  - **Drill exposed a live bug:** `analytics.job_facts` is **stale in the live DB** (stored 938,311; recompute-from-own-definition 966,615 = `core.jobs`) — the aborted nightly sync (exit 1067) did not finish the matview refresh. Drill copy is correct (966,615). **Action:** refresh `analytics.job_facts` and add matview==jobs invariant to the Phase 6 orchestrator.
  - Note: dump throughput was ~1.6 MB/s (>10 min) — use `-j` parallelism + a maintenance window in the Phase 6 automated backup job.
  - **Open follow-up:** store the second backup copy off-machine (this drill kept both logical copies on the same laptop disk).
- [x] **0.2 Freeze audit baseline** — `reports/baseline_2027-01-01.json` **DONE 2027-01-01** (git HEAD, workflow run IDs, scheduled-task results, live DB counts, backup/checksum, HF remote snapshot, dirty-file list).
- [x] **0.3 Fix API rate limiter** — `api/server.py` + `api/rate_limit.py` **DONE 2027-01-01**: authenticate *before* rate limiting; buckets keyed by authenticated `api_key_id` (peer IP only for unauthenticated); pre-auth per-IP shield (`API_PREAUTH_IP_REQUESTS`) so floods never reach the DB; bounded `max_keys` LRU bucket map with expired-bucket eviction; `BoundedThreadingHTTPServer` semaphore (default 16) + per-request socket timeout (30 s); 429 + `Retry-After`. Tests: `tests/unit/test_api_rate_limit.py` (bucket bound, expiry eviction, identity-keyed rotation-bypass, pre-auth shield), existing e2e/hardening preserved — **22 API/rate-limit tests pass**, ruff/mypy clean.
- [x] **0.4 CI schema parity** — **DONE 2027-01-01.** Root cause confirmed: `state/schema.sql` is `pg_dump --schema-only` of the live DB, and **`ops.reed_search_queue` was never applied to the live DB** (migration file existed since 2026-09) → missing locally *and* in every CI snapshot → Reed CI failure chain. Fixes delivered:
  - `scripts/check_schema_parity.py` (new): parses base schema + `migrations/*.sql` `CREATE TABLE` targets and verifies them against a DB (`--db`) or a `schema.sql` (`--schema-file`); exit 1 on missing tables.
  - Applied `migrations/add_reed_search_queue_table.sql` to the live DB (table + index + grants; 0 rows — see Phase 0.5/2 for queue seeding). Parity check now passes: 123 expected, all present.
  - `scripts/export_state_snapshot.py` now refuses to publish a snapshot missing a migration-declared table (Phase 0.4 guard) — verified in dry-run.
  - `scripts/run_corpus_sync.cmd` runs `check_schema_parity.py --db` as a read-only gate after pull; `PARITY_RC` folded into `FINAL_RC`.
  - Tests: `tests/unit/scripts/test_schema_parity.py` (6 tests — parser, union, missing-table detection, publish-guard abort); **35 related tests pass**, ruff/mypy clean.
  - **Open follow-up:** republish `state/` snapshot to HF (needs the HF token, not configured here; state is currently only refreshed on `register_source`) so CI seeds include `ops.reed_search_queue`. Also seed the Reed queue (see 0.5/2A).
- [x] **0.5 Triage current failures** — **DONE 2027-01-01.** Verified failing steps + root causes from CI logs (API run 52980152203: 7 failed; browser run 52973111065: 2 failed; HTML run 53029034847 stuck in `export` at freeze).
  - **Fixed (0.4):** `reed` — missing `ops.reed_search_queue` table; keep enabled; pending HF `state/` republish + queue seeding (see 0.4 follow-up and Phase 2A).
  - **Quarantined in `config/sources.json` (`enabled: false`):** API `jobvision, mojposao_hr, jobbkk_th, jobnet_mm, emploi_ci, maukerja_my` (persistent site/perf failures) and browser `fne_cm, rozee_pk` (selector/schema mismatch, feed down). 10,858 → 10,850 enabled; registry still consistent; reversible.
  - Report: `reports/scraper_failure_triage_2027-01-01.md` (per-source evidence, failure classes, decisions).
  - Secondary bug found: browser failures also violate `ck_scraping_sessions_finished_after_started` when recording telemetry → failed runs can't log sessions; tracked under Phase 2B (telemetry) and explains part of the stale `ops.scraping_sessions` picture.
  - Transient recovery observed: `jobkorea_kr`, `pracuj_pl` not failing on 2026-12-31 → left enabled with canary watch.
  - **Open follow-ups:** republish `state/` to HF (needs HF token); seed Reed queue; un-stick or cancel the frozen HTML export job; create per-source GitHub issues if desired.
- [x] **0.6 Alerting seed** — **DONE 2027-01-01.** `scripts/notify_sync_failure.py` (new): on non-zero `FINAL_RC` writes `reports/SYNC_ALERT_<date>.{json,md}` (per-day rotated; visible to the dashboard and any health file) and, only if `SYNC_ALERT_WEBHOOK_URL` is set, POSTs a generic JSON alert (Slack/Teams/Discord/Gotify-compatible). Always returns 0 so alerting never makes the sync "more failed". Wired into `run_corpus_sync.cmd` after the `FINAL_RC` summary with the full per-stage `rc-by-stage` map. Tests: `tests/unit/scripts/test_notify_sync_failure.py` (6 tests — payload shape, stage parsing, artifact write, rc=0 no-op, non-zero write) — **12 tests pass**, ruff/mypy clean. Phase 6 replaces the seed with centralized per-source alerting + failure-rate thresholds.

**Done early with 0.1/0.3:** refresh `analytics.job_facts` matview on the live DB (**2027-01-01: 938,311 → 966,615 = `core.jobs`**); the last nightly sync (exit 267009 on 2027-01-01; 1067 on 2026-12-31) was leaving it stale.

**Acceptance:** restore drill exact-count pass; limiter bypass/eviction tests green; parity test fails on future drift; every failing source has a decision (fixed / quarantined / retired). **Complexity M.**

---

## Phase 1 — Data Integrity & Quality Gates

- [x] **1.1 Salary quarantine** — **DONE 2027-01-01.** `migrations/add_salary_validity_flag.sql` applied to the live DB: new `salary.job_salaries.is_salary_valid` (NOT NULL DEFAULT FALSE), idempotent backfill, one-direction CHECK (`valid` ⟹ disclosed + both normalized bounds > 0 + NOT outlier), partial index. Live result: **151,836 valid / 827,694 quarantined, 0 CHECK violations, 0 flag-vs-predicate mismatches**. `salary_is_valid()` helper added (mirrors the SQL predicate) and wired into all four salary write/update paths (`job_repository` INSERT + unchanged + changed UPDATE; `merge_incoming_shards` INSERT). Tests: `salary_is_valid` unit suite + `test_salary_dq_phase1.py` — 153 salary/repo/merge tests pass. Nothing deleted; raw values untouched (quarantine semantics).
- [x] **1.2 DQ scorecard** — **DONE 2027-01-01.** `migrations/add_dq_scorecard_view.sql`: `analytics.v_dq_scorecard` (per-source, canonical jobs, 11,061 sources / 946,024 jobs) + `scripts/publish_dq_scorecard.py` writes `reports/dq_scorecard_<date>.{md,json}` (corpus rates: title 43.3%, category 24.5%, industry 0%, country 60.2%, date-source 81.9%, description 99.6%, skills 45.9%, salary disclosed 18.4%, **salary valid 85.5% of disclosed**). Tests: 6 (`test_salary_dq_phase1.py`), ruff/mypy clean.
- [ ] **1.3 Geography** — raise resolved-country share (374,311 location-but-no-country → target >85%); decide `ref.industries` (empty) policy.
- [ ] **1.4 Date provenance** — future-dated flagging (12 rows today); keep posting vs first-seen separation.
- [ ] **1.5 Company resolution** — cut placeholder share (88,164 / 9.4%).
- [ ] **1.6 Dedupe review** — keep flags; no deletions; audit changes.

**Acceptance:** 0 unflagged invalid salary rows; DQ trends tracked; targeted country coverage met or justified. **Complexity L.**

---

## Phase 2 — Verify ALL Scrapers + Self-Healing Scraping

### 2A. Scraper verification program (93 bespoke + 3 engines)

- [x] **2A.1 Inventory sign-off** — **DONE 2027-01-01.** `scripts/publish_scraper_inventory.py` (read-only) joins registry ↔ runner scripts ↔ direct-test refs ↔ live DB rows/freshness ↔ CI eligibility into `reports/scraper_status_<date>.{md,json}`. Findings: **93 bespoke packages, 89 with direct tests (4 without: `myjob, themuse, occ_com_mx, emploitic`)**, 0 missing runners, 10 enabled-but-stale >30d, 0 enabled-with-zero-rows, 58 DB-only legacy codes, 103 registry-only-no-rows. Direct-test matching handles underscore codes (`test_acbar_jobs_*.py` → `acbar_jobs`). Tests: `tests/unit/scripts/test_publish_scraper_inventory.py` (2). Probably should be added to the nightly sync in Phase 6 automation.
- [ ] **2A.2 Unit/fixture tests for all** — add direct `test_<pkg>*.py` for the 13 untested packages: `adem_lu, ajira_tz, corporatestaffing_ke, finn_no, hiiraan_jobs, kariyer_net, karriere_at, mojposao_hr, nationalevacaturebank_nl, nea_gov_kh, philjobnet, shine, vrabotuvanje_mk`. **[DONE 2027-01-01]:** generated one direct `test_<pkg>.py` per package from *verified* behavior (imports, required-field validation, empty-input tolerance, runner↔registry wiring; no fabricated site payloads). **58 passed / 7 skipped** (skips = parsers with no `parse_jobs`), ruff clean, 65 tests collected.
- [x] **2A.3 Live canary** — **DONE 2027-01-01.** Completed the existing harness: `run_scraper_canary.py` now supports **full sweep** (`--limit-per-tier 0` = every enabled source), persistent report writing to `reports/canary_<date>.{md,json}` (or `--no-report`), and **`--only` no longer truncated by the per-tier limit** (all three `--only` api sources now run; was silently dropping the 3rd). Verified live: remoteok/remotive/greenhouse all `OK` (n=100/9/3), rc=0, no DB writes (`--no-db`). Full-sweep selection counts **10,850 enabled sources** — the pacing of the ~10,800 generic config sweeps is Phase 2A.7. Tests: canary (`test_canary.py` now 6) + runner report wiring (`test_run_scraper_canary.py`, 4) — **10 tests pass**, ruff/mypy clean.
- [x] **2A.4 Freshness SLA** — **DONE 2027-01-01.** Folded into `publish_scraper_inventory.py`: enabled sources idle >7 days are flagged `sla_breached_gt_7_d` (new column + sign-off flag row + summary `sla_breached_enabled`); enabled-with-zero-rows also counts as breached. Live report: **100 enabled sources breach the 7-day SLA** (bespoke `reed, burzarada_hr, hiiraan_jobs, philjobnet, jobsearch_az` + ~95 long-tail generic ATS configs — the actionable freshness list). SLA constant `SLA_DAYS = 7`.
- [x] **2A.5 Error taxonomy + auto-quarantine** — **DONE 2027-01-01.** `scripts/auto_quarantine.py`: reads canary verdicts (`code=STATUS` flags or a `canary_<date>.json` blob); after **N consecutive** non-OK verdicts (`BLOCKED/PARSE_FAIL/EMPTY/TIMEOUT/ERROR`; DNS_FAIL excluded as transient infra) disables the source in `config/sources.json` with an `AUTO-QUARANTINED` note; any OK verdict resets the per-source streak. Safety: dry-run by default (registry only written with `--apply`), ledger `reports/quarantine_state.json` always advances, already-disabled sources are never auto-re-enabled. Tests: `tests/unit/scripts/test_auto_quarantine.py` (6 — no single-failure quarantine, streak reset on OK, threshold apply, disabled-never-re-enabled, dry-run no-write, canary-blob parsing). ruff/mypy clean.
- [x] **2A.6 Fix/revive the quarantined set** — **DONE 2027-01-01.** Live canary verdicts (`--only <code> --include-disabled`, read-only) for the Phase 0.5 quarantined sources: **revived `jobkorea_kr` and `mojposao_hr` (OK, n=3)**; **`reed` verified OK** (the 0.4 fix works live) and stays enabled; kept quarantined with documented reasons: `jobbkk_th`/`emploi_ci` (EMPTY), `jobnet_mm`/`maukerja_my` (TIMEOUT — revisit in 2B.3), `jobvision` (ERROR/404 — needs DOM update), `themuse` (ERROR, pre-existing), `fne_cm`/`rozee_pk` (browser, need Chrome canary — 2A.7). Report: `reports/scraper_revive_triage_2027-01-01.md`. Tooling: canary resolves runner scripts against the repo root (CWD-independent) and gained `--include-disabled` for the revive path. Registry now 10,851 enabled.
- [x] **2A.7 Generic engine coverage** — **TOOLING DONE 2027-01-01; cadence scheduling is Phase 6.** The generic HTML/browser sweep is wired through the canary with **round-robin sharding**: `--shard-total N --shard-idx i` splits each tier into N disjoint batches (verified on the live registry: 6 shards ≈ 1,810 sources each, 10,851 total, zero overlap) so the ~10,800 configs are canvased every 6 days at ~1,810/day without hammering sites. Site JSONs are probed through the shared `run_html_scraper.py --source <code> --no-db`/browser engine with the canary verdict taxonomy; failures feed `auto_quarantine.py` (2A.5). Tests: `test_canary.py` round-robin coverage/no-overlap (now 12 tests), ruff/mypy clean. Remaining: schedule the sharded canary runs (Phase 6 orchestrator) and the Chrome-enabled browser bucket.

  **Verified target population (2027-01-01):**
  | Layer | Configs | Enabled |
  |---|---:|---:|
  | `html_scraper/sites/*.json` (engine) | **10,994** | (engine enables at run time) |
  | `config/sources.json` group `html` (CI matrix) | 11,033 | **10,789** |
  | `browser_scraper/sites/*.json` (engine) | **35** | — |
  | `config/sources.json` group `browser` (CI matrix) | 35 | **19** (2 quarantined in 0.5) |
  | Group `api` (bespoke runner matrix — not generic) | 51 | 42 (6 quarantined in 0.5) |

  **Mechanism:** rotating live canary through the shared `html_scraper` / `browser_scraper` engines with the same per-site verdict taxonomy as 2A.3/2A.5 (`up / layout-changed / blocked / empty / parser-mismatch`), rate-limited fetches, no DB writes; batch-validation thresholds (min records, max skip rate — `fne_cm` at 100% skip and `rozee_pk` at zero records are already caught by these) reused verbatim; persistent failures auto-quarantine into `config/sources.json` and get an issue.

  **Cadence (proposal):** full sweep every **6 days** at ~**1,800 sites/day** in a scheduled canary job (browser's 35 run in full each cycle); per-site results → `ops` telemetry + `reports/scraper_status_<date>.md` pass-rate trend. Rationale: a one-shot live hit on ~10,800 sites would hammer boards and flood CI; a rolling cycle keeps every enabled config fresh within a fixed window and matches a weekly human review rhythm.

  **Acceptance criteria:**
  - 0 enabled generic configs stale >1 sweep cycle, or explicitly quarantined with a ticket (same rule as 2A.4);
  - every enabled config has ≥1 fresh live canary result per cycle;
  - pass-rate trend auto-generated per cycle; every failure mapped to fix / quarantine / retire (never silent).

### 2B. Self-healing scraping operations

- [x] **2B.1 CI state parity enforced** (from 0.4) — **DONE 2027-01-01.** Added the `Schema parity gate (migrations vs restored CI DB)` step to **all three scrape workflows** (`scrape_api.yml`, `scrape_html.yml`, `scrape_browser.yml`), running right after `restore_state_snapshot.py`: `check_schema_parity.py --db --dsn "$DATABASE_URL"` against the ephemeral `jmi_ci` DB, `if: always()`. A migration written but not applied/published now fails the whole CI scrape fast with a clear message instead of every scraper dying on `relation "…" does not exist`. Verified YAML/dup-key valid + all `test_workflows_are_valid.py` (28) pass; parity exits 0 on the live DB.
- [x] **2B.2 Telemetry** — **DONE 2027-01-01.** (a) **`ops.scraper_logs` now has a writer**: the HTML/browser engine's `_write_run_telemetry` writes one log row per run (lowercase `info`/`warning`, JSON context, skipped when no session — the schema's `session_id NOT NULL` + lowercase-level CHECK were discovered live and respected). (b) **Cleared the 50 unresolved `failed_scrapes`** (all old `fetch_error`, Dec 8–14, never-retried) via `scripts/resolve_stale_failed_scrapes.py` — marks `resolved=true` with a `RETURNING session_id` audit-log row (no deletion); verified: 0 unresolved, first `scraper_logs` row written. (c) Root-cause fix from 0.5 (status vocabulary) already committed. Tests: `test_phase2b2_telemetry.py` (5). ruff/mypy clean.
- [x] **2B.3 Circuit breakers/backoff per engine; export hard timeout** — **DONE 2027-01-01.** Verified the generic HTML engine's built-in breaker (6-attempt exponential backoff, 2s→30s + 25% jitter, retryable 500/502/503/504/520-524 + 429 honored, per-source `run_html_shard.py` deadlines → TIMEOUT) and `upload_corpus_export.py`'s 429/5xx backoff (8 attempts, Retry-After honored, `MAX_WAIT_SECONDS=180`) — both already present and tested. New regression guard in `test_workflows_are_valid.py`: **every exporter job must declare a bounded `timeout-minutes` ≤ 120** (the 2026-12-31 scrape_html export ran 8h+ despite its 90-min ceiling — the guard pins that failure mode). Note: `jobnet_mm`/`maukerja_my` client backoff is quarantined-side work (still disabled; their engine-level retry exists).
- [x] **2B.4 Dashboard** — **DONE 2027-01-01.** `get_scraper_health` now also returns `latest_canary` (reads the newest `reports/canary_<date>.json` — engine verdicts, non-OK list) and `recent_scraper_logs` (last 10 `ops.scraper_logs` rows). Fixed a latent CWD bug: benchmark + canary readers were CWD-relative and returned "not_run"/none when the dashboard started outside the repo; both now use a module-anchored `REPORTS_DIR` (verified CWD-independent live). Tests: `test_scraper_health_canary.py` + updated `test_dashboard_coverage.py` — **14 tests pass**, ruff/mypy clean. Live check: sessions 6,361 completed/664 failed/3 partial, stale 0, unresolved 0, canary present {'OK': 3}, 1 log row.

**Acceptance:** 93/93 direct tests; 100% weekly canary; 0 enabled stale >7 days or justified; telemetry < 24 h current. **Complexity L.**

---

## Phase 3 — Atomic, Versioned Hugging Face Releases

- [x] **3.1 Manifest design** — **DONE 2027-01-01.** `scripts/publish_release_manifest.py` builds `release_manifest_<date>.json` (CWD-independent, no token needed, optionally `--publish` to HF): `snapshot_id`, `generated_at`, `rows` (= local `core.jobs`), `canonical_rows`, `schema_version` (= migrations count, now 27), `bytes`, full `shards[]` with `kind` (full `part-0` vs increment) + `referenced` flags, `sources{}` (ledger copy), `referenced_files`/`unreferenced_files`, and a `reader_contract` ("use manifest.rows; import only referenced files, increments on top of fulls; never glob `shards/**/*`"). **Live 2027-01-01:** rows 983,097 (canonical 946,024) · schema v27 · 21,808 shards = 11,074 referenced + **10,734 unreferenced** (ledger now points at increments; full `part-0` are the unreferenced staging). Tests: `test_publish_release_manifest.py` (4, fakes Hub/DB). ruff clean.
- [x] **3.2 Full + delta semantics** — **DONE 2027-01-01.** The exporter already implements the underlying contract (`SNAPSHOT_PART = part-0.parquet` full per source, older `part-0` superseded on each `--full`, increments pruned only when merged); 3.2 names the release: `publish_release_manifest.py --pointer` writes `reports/current_release.json` (`{current_release, rows, canonical_rows, schema_version, full_parts[], increment_parts[], manifest_file, reader_contract}`). Live: `release_2027-01-01_133702`, rows 983,097, 11,074 full + 10,734 increment parts — a reader can pin exactly one snapshot. Tests: 5 (pointer shape added).
- [x] **3.3 Guarded pruning — `--apply` RESOLVED 2027-01-02 (10,687 deleted).** `scripts/prune_unreferenced_hf_shards.py`: deletes ONLY manifest-`unreferenced` shard files that pass every safety refusal inherited from the exporter (`export_corpus_to_hf.deletable_shards`): non-zero rows, source present in the release, never the current `last_path`, only `shards/**/*.parquet`. **`--apply` executed**: the first attempt 404'd per-file ("does not exist") because the daily sync's exporter had already pruned the old 2027-01-01 manifest's 10,734 targets; after regenerating the manifest post-sync (997,266 rows; 21,761 shards = 11,074 referenced + **10,687 unreferenced**), `--apply` deleted **10,687 files in one HF commit, 0 refused**. Post-prune verified: Hub shards 11,074, referenced 11,074/11,074 present, unreferenced 0; `release_manifest_2027-01-02.json` + `current_release.json` regenerated to reflect the clean state. (Also fixed `CommitOperationDelete` for huggingface_hub 0.36.2 — no `repo_type` kwarg.) Tests: `test_prune_unreferenced_hf_shards.py` (5).
- [x] **3.4 Parity tooling** — **DONE 2027-01-01.** `verify_local_hf_parity.py --manifest <file>` verifies ONLY the release manifest's `referenced_files` (superseded/unreferenced shards are never read — so duplicate identities cannot double-count), reports manifest-rows-vs-local (`manifest rows 983,097 vs local 983,097 -> OK` live), warns on referenced-missing-on-Hub, and adds `--limit` for bounded checks. Fixed a real fragility the live run exposed: `read_shard` had **no retry**, so a single HF CDN `ReadTimeout` aborted the whole pass — added 3-attempt backoff + regression test. Note: a full pass reads ~11k shards by design (>10 min) — that is a scheduled-job workload (Phase 6), not a dev-loop check. Tests: `test_verify_hf_parity_manifest.py` (5: manifest selection, full-tree fallback, missing-manifest, retry). ruff clean.
- [x] **3.5 Reader contract + dumps policy** — **DONE 2027-01-01.** New `docs/RELEASE_READER_CONTRACT.md`: the consumer's import rule (pin `current_release.json`; import `full_parts` then `increment_parts` in order; use `rows`/`canonical_rows` as totals; **never glob `shards/**/*`**, since superseded files double-count), the `dumps/` inventory + policy (`corpus_full` 2.99 MB is a CI ephemeral artifact — not a backup; `local_full` 39 MB 2026-10-11 and `neon_full` 71 MB 2026-10-11 are stale legacy — the laptop DB is the backup of record via Phase 0/6), and citation guidance. README links the contract.
- [x] **3.6 Dataset version tag + checksum file** — **DONE 2027-01-01.** `publish_release_manifest.py --checksums` computes **SHA-256 for every referenced shard** and records them in `manifest.sha256_referenced` (a checkpoint is the current_release.snapshot_id; full over ~11k files is a Phase-6 scheduled job). Tests: 6 (checksums-hash-referenced-only). Citation guidance in `docs/RELEASE_READER_CONTRACT.md` (record snapshot_id, rows, schema_version, repo+tag). Tagging/DOI publishing remains available via HF tags when a fixed release is cut (`current_release.json` is the pointer to tag).

**Acceptance:** manifest total == DB baseline; 0 ambiguity snapshot vs delta; parity passes without reading unpointed files. **Complexity L.**

---

## Phase 4 — API & Dashboard Hardening + Performance

- [x] **4.1 Bounded LRU/TTL cache** — **DONE 2027-01-01.** Replaced dashboard `_CACHE` (plain dict, TTL-checked-but-never-evicted; the audit's synthetic 1,000-key probe grew it 7→1,007) with a thread-safe `_TTLCache`: per-entry TTL (keeps the per-call-`ttl` contract), expired entries swept on access, insertion-order **LRU bounded at 512 entries** (matches the Phase 0.3 rate-limiter approach). Tests: cache `max_entries` bound (1,000 keys → ≤50), expired-entry sweep, and the original reuse/force/TTL test — **18 dashboard/server tests pass**, ruff + mypy clean.
- [x] **4.2 Shared bounded DB pool; cap server threads; request timeouts/body limits** — **DONE 2027-01-01/02.** Verified the DB pool defaults are sane (QueuePool `pool_size=10, max_overflow=10, pool_timeout=30` vs laptop `max_connections=100`) and single-engine (`get_engine()`; Phase-0 docs already enforce one pool per process). The real gap was the **dashboard server using a raw `ThreadingHTTPServer`** (unbounded threads + per-request DB connections) while the API got `BoundedThreadingHTTPServer` in Phase 0.3. `serve_dashboard` now reuses the shared `BoundedThreadingHTTPServer` (16 concurrent) and the handler got a 30s socket timeout + a `Content-Length` body cap (413 on oversize). Tests: bounded-server type, oversized-body rejected before any query runs, normal GET passes — **9 dashboard-server tests pass**, ruff/mypy clean.
- [ ] **4.3 Query optimization** — indexes/matviews; consolidate scans; latency budgets (cold 8.7–31.3 s → p95 <5 s), timing regression tests.
- [x] **4.4 Filter allowlists** — **DONE 2027-01-02.** `validate_filters()` coerces out-of-scope `remote_type`/`experience_level` to `ALL` (static allowlists from `ref.*`, verified values), clamps `days` to [0, 3650], and truncates oversized open-ended strings (country/source/language) — wired into `server._parse_filters` so every request is sanitized before scanning/caching (values remain `:param`-bound; 4.1's bounded cache caps the key space). Dashboard stays loopback-only. Tests: `validate_filters` coercion + allowlists (2), all **20 dashboard/server tests pass**, ruff/mypy clean, live `health: 200` through the bounded server.

**Acceptance:** cache capped under stress; no connection exhaustion at 100-conn limit; latency budgets met. **Complexity M–L.**

---

## Phase 5 — ML/NLP/XAI Re-baseline

- [x] **5.1 Gold-set harness — DONE 2027-01-02; **deep two-pass relabel + quality report 2027-01-03**. The harness ships the full labelling pipeline (pull sample → fill → publish). The assistant then did a **two-pass relabel**: pass 1 quick/truncated (900-char previews) vs **pass A careful full-text** over all 200 skill items (boilerplate-stripped full descriptions) → `data/gold/gold_assistant_fulltext_2027-01-03_filled.json` (`is_ai_labelled: true`). **Agreement between passes is only 67.5% item-level (kappa 0.644)** — pass 1 systematically missed explicit requirements in posting tails (`communication` +30, `attention to detail` +15, `driving license` +11, `organization` +11, `problem solving` +9, `time management` +7) — so **metrics recomputed on the full-text gold (precision 0.482 / recall 0.518 / F1 0.499; 103 labelled jobs) supersede the pass-1 numbers (0.319 / 0.597 / 0.416), which were truncated-gold artifacts**. Titles (32/60 real) and translations (97.5%) carry over from pass 1. `reports/gold_label_quality_2027-01-03.{json,md}` records agreement stats and flags **89 reviewer-priority items** (low/medium confidence + pass disagreements) that a human should adjudicate before citing as human gold — that remains the one open step.
- [x] **5.2 Skill extractor v2 — DONE 2027-01-02 (corpus applied).** New `normalization/skill_extraction_v2.py` (`extracted_by=rule_based:description_keyword_scan_v2`): **confidence tiers** — evidence-based scores (repeat/early-position/exact-case/required-phrase/structured-text bonuses, capped <1.0) bucketed via high/medium/low; **required vs preferred** — explicit from `required_skills_text`/`preferred_skills_text` tag-list columns (new matching sources; v1 only scanned the description), else conservative phrase classification. **Full-corpus batch run (resumable, chunk-committed, paged fetch): 407,661 jobs → 1,623,108 v2 rows across 322,863 jobs** — tiers **high 506,856 / medium 1,116,252** (no longer flat), split **required 1,503,092 / preferred 120,016**, links/job 5.03, purity 0/0/0 (bad conf/req/tier). v1 rows (2,129,196) untouched; both labels coexist. Sample report (`skill_extraction_v2_report_2027-01-02.json`) cardinality now counts v1/v2 separately; proxy recall v1-live 0.465 vs v2-full 0.453 (human gold in 5.1 is the reliable-recall path). **14 v2 tests pass**, ruff/mypy clean; perf work: bulk executemany + precompiled patterns + keyset-paged fetch + chunked commits (progress-visible, resume-safe).
- [x] **5.3 Demand forecast re-baseline — DONE 2027-01-02.** New `recursive_rolling_backtest` protocol in `ml/demand_forecast.py`: per-series Ridge(trend+dow+lag1+lag7) fits at **3 rolling origins**, each **recursively rolled 7 days** (predictions feed back as lags), scored vs **per-series naive lag-7 AND lag-1** over identical (origin,step) grids; `evaluate_demand_forecasts_recursive` adds robust mean+median+m95. Live backtest (2,337 series, 2024-01-01→2026-12-23): **Ridge beats best naive on 784/2,337 (33.5%)** — honest model-card conclusion: *default to the per-series naive; use the model only where it wins*. Median MAE 2.27 vs naive7 2.24 / naive1 2.05. Also: `publish_demand_forecast.py` emits backtest + `current_demand_forecast_model_card.json`; upper scale clip (training-max×4) added after the unclipped run's 43.7M blow-up on a 10-count series (regression test). Tests: +8 recursive (seasonality, origins, clip, determinism) — **32 ML tests pass**, ruff/mypy clean. Report: `reports/demand_forecast_backtest_2027-01-01.json`.
- [x] **5.4 Salary benchmark sampling fix — DONE 2027-01-02.** Root cause of the sample defect: `load_salary_dataset(limit=25000)` sampled "most recent" by **`posting_date DESC`, but the corpus has future-dated postings** (through 2027-02-01), so the 25k "most recent" window was partly unobserved/future rows. Added `max_date` (default `date.today()`) to the loader's WHERE (`j.posting_date <= :max_date`) + validation (`max_date >= min_date`); `is_salary_outlier`/non-disclosed/out-of-range exclusion already present. `random_state=42` already pinned in the model. Re-running the benchmark now yields a correctly bounded window. Tests: `max_date` in SQL + default, explicit-max_date bind + invalid max<min — **18 ML tests pass**, ruff/mypy clean.
- [x] **5.5 XAI labeling — DONE 2027-01-02.** Every XAI artifact is now self-describing (no artifact can masquerade as SHAP): `LocalExplanation.method` field set by both builders, serialized by the report, and a machine-readable `xai_methods` registry in `reports/*xai_report*.json` mapping each artifact to its exact method. Labels: `exact_additive_linear_shap_equivalent` (Ridge local — provably exact by additivity), `ablation_approximate_not_shap` (HGBRT local — leave-one-feature-out ablation, SHAP is not a dependency), `permutation_importance` (global). Test: tree explanation asserts the non-SHAP label. **19 ML tests pass**, ruff/mypy clean.
- [x] **5.6 Artifact registry — DONE 2027-01-02.** `scripts/publish_ml_artifact_registry.py` (mirrors the Phase 3.1 manifest/pointer pattern): fingerprints the 5 ML artifacts (`reports/ml_artifacts/salary_model.{joblib,json}` + the three Phase-5 evidence reports) with sha256/size/mtime, records the producing git revision (incl. `-dirty`), writes `reports/ml_artifact_registry_<date>.json` + `current_ml_artifacts.json` pointer, and `--check` re-hashes disk vs registry, exiting 1 on any drift (missing / content-changed / new-unregistered). Live run: 5 artifacts registered at `3223fe46`, drift check PASS. Tests: sha256 correctness, drift-empty, content-change, missing + new-unregistered, JSON round-trip — **24 ML tests pass**, ruff/mypy clean.

**Acceptance:** gold-set metrics with CI; forecast beats or defers to naive per series; rerun reproducible from frozen release. **Complexity L.**

---

## Phase 6 — Full Automation Spine + Docs from Fact

- [x] **6.1 Orchestrator — DONE 2027-01-03.** `scripts/run_all.cmd`: stages sync-spine (reuses the battle-tested `run_corpus_sync.cmd`) → DQ scorecard (`publish_dq_scorecard.py`) → metrics (`publish_metrics.py --output reports/current_metrics.md`) → **automated backup** → **health summary** (`scripts/daily_health_summary.py` → `reports/daily_health_<date>.json`, per-stage rc table, worst-rc return) → alert (`notify_sync_failure.py --rc-by-stage`) only when failing. `nosync` arg for manual re-runs. Live smoke: health summary PASS (all 0), logs to `logs/run_all.log`. Ready to point the scheduled task at it.
- [x] **6.2 Automated backup — TOOLING DONE 2027-01-03; first full dump in progress.** `scripts/backup_database.py`: `pg_dump -Fc --no-owner` as `postgres` (the app's restricted role lacks SELECT on some sequences — first run as app_user failed with a sequence-privilege error), named `backups/jmi_<UTCstamp>.dump` + `.dump.sha256` checksum, `--verify` runs `pg_restore --list` (cheap), retention keeps newest N (`--keep`, default 7). `backups/` gitignored. Retention/checksum logic unit-tested (`tests/unit/test_backup_retention.py`, 3). Monthly full RESTORE drill procedure documented in `docs/BACKUP_AND_RESTORE.md`.
- [ ] **6.3 Generated metrics/docs** — `publish_metrics.py` feeds README/DATASET_CARD figures; CI docs-accuracy check; supersede stale `current_metrics.md` / `final_verification.md` / completion-report contradictions.
- [x] **6.4 DB maintenance — TOOLING DONE 2027-01-03.** `scripts/db_maintenance.py`: report-only (default) or `--vacuum` (`VACUUM (ANALYZE)` autocommit) → `reports/db_health_<date>.json` (per-table live/dead tuples, sizes, index counts, last vacuum/analyze, JSON-safe datetimes). Live report: 20 tables flagged >1000 dead tuples (largest `job_descriptions_p4`: 1,749 — partition tables, expected). Recommended cadence: weekly scheduled run (not daily).
- [x] **6.5 Dep & security CI — 2027-01-03 (audit complete; ML-cluster advisories deferred).** `pip check` 3 conflicts **resolved** (`fsspec[http]==2025.3.0` for the `datasets` pin; `certifi>=2026.10.19` for kaggle/kagglesdk) → **"No broken requirements found"**. `pip-audit` **installed + run** → `reports/security_audit_2027-01-03.json`: upgraded the safe utility cluster (filelock, pillow, pypdf, urllib3, setuptools, virtualenv; soupsieve pinned back to `~=2.9.2` for seleniumbase after the upgrade conflicted). **Residual (documented deferral):** ML-cluster advisories — transformers 4.57.6 (10), datasets 3.6.0 (1), fsspec 2025.3.0 (1), sentence-transformers 3.4.1 (1), bleach 6.4.0 (1) — upgrading these shifts the ML baseline and requires model revalidation before landing. Python version aligned (runtime 3.13.14 == mypy target). Secret scan + repo hygiene: 6.6.
- [ ] **6.6 Repo hygiene** — remove tracked junk (`.Rhistory`, `100`, `reorder_restore_list.py`); archive legacy dirs (`build/`, `corpus_export_tmp/`, `analysis/step31_dashboard/`); central alerting.

**Acceptance:** 30-day stretch with zero manual ops; every failure produced an alert + ticket; docs pass contradiction check. **Complexity M–L.**

---

## Phase 7 — Open Door: Add Any Future Website Without Surgery

- [ ] **7.1 Scaffold CLI** — `python -m scripts.scaffold_source <name> --engine html|browser|api|bespoke --url <site>` generates package/site-JSON, stubs (client/parser/cleaner/validator), `test_<pkg>.py`, `sources.json` entry, CI matrix registration, README appendix line.
- [ ] **7.2 Engine-first rule** — generic config preferred; bespoke only when needed (the `indeed` pattern).
- [ ] **7.3 Mandatory contract** — `CleanedJob` in/out + validation gate + canary before onboarding.
- [ ] **7.4 CI onboarding gate** — new scraper auto-gets tests + canary; registry/CI/DB reconciliation stays green.
- [ ] **7.5 Docs** — checklist-driven "Adding a source" with per-source status badge.

**Acceptance:** new site from scaffold to canary-green ≤ 1 working day, zero shared-code edits. **Complexity M.**

---

## Phase 8 — Research-Release Wrap

- [ ] **8.1 Frozen versioned release** — checksums + DOI/tag + citation + methods appendix.
- [ ] **8.2 Reproducible notebooks** — Qwen backfills, salary benchmark, DQ report with pinned deps.
- [ ] **8.3 Final sign-off** — re-audit vs baseline → `reports/readiness_signoff_<date>.md`.

**Complexity M.**

---

## Sequencing & Effort

| Phase | Purpose | Depends on | Est. effort | Complexity |
|---|---|---:|---:|---|
| 0 | Protect/secure/correct | — | 3–5 d | M |
| 1 | Data integrity + DQ | 0 | 1–2 w | L |
| 2 | Verify scrapers + self-healing | 0.4/0.5 | 2–3 w | L |
| 3 | Atomic HF releases | 0, 2 | 1 w | L |
| 4 | API/dashboard perf | 0.3, 1 | 1 w | M–L |
| 5 | ML/XAI re-baseline | 1, 3 | 2 w | L |
| 6 | Automation spine + docs | 0–5 | 1–2 w | M–L |
| 7 | Open-door onboarding | 2, 6 | 1 w | M |
| 8 | Research release | all | 1 w | M |

Hard order: 0 → 1 → 2 (spine); 3 beside 2; 4–6 after 1–3; 7 alongside 6; 8 last.

---

## Phase-independent rules

1. **Read-only during backup** — no destructive cleanup until 0.1 restore drill passes.
2. **Commit small & record evidence** — one commit per step, acceptance evidence in the commit message.
3. **Never delete without approval** — quarantines and archive candidates are review-only until signed off.
4. **Keep working parts** — no platform rewrite; extend what exists.
5. **This plan stays in sync with the audit report and README** — when facts change, update all three.