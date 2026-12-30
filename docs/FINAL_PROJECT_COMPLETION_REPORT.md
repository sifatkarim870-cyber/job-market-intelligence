# Job Market Intelligence Platform — Final Project-Completion Report

**Date:** 2026-12-30
**Project:** Job Market Intelligence Corpus & Platform
**Repository:** `sifatkarim870-cyber/job-market-intelligence` (branch `main`)
**Head commit:** `90d16671` (documented state; 1,632 commits at completion)
**Workbook:** `DataBase/DEVELOPMENT_ROADMAP_CHECKLIST_2026-12-20.xlsx`
**Status:** ✅ **COMPLETE — all 52/52 steps across Phases 0–5 are Done.**

> This is the single consolidated report. Per-step commit-log reports were
> folded into Appendix A and removed; raw command logs remain under `DataBase/`
> (`P*_*.log`) and the workbook remains the per-step source of truth.

---

## 1. Executive summary

The roadmap is finished. The platform went from an initial commit
(`61fd4392`, Steps 1–5) to a production-shaped, research-ready system in 1,632
commits, with every phase gated by a green CI quality pipeline (ruff, format,
mypy, full pytest, env-consistency, export-state invariants, coverage ≥ 50).

The live corpus is healthy and self-consistent: **904,669 job postings across
11,074 boards** — `core.jobs == core.job_descriptions == the export-ledger
sum` — refreshed on a nightly pull→merge→enrich→export cycle, with a new
weekly authoritative full export and real-time HF export monitoring.

**Final gate numbers (P5.5):**

| Metric | Baseline | Final |
|---|---:|---:|
| Full pytest | 5,049 passed / 3 skipped | **5,410 passed / 99 skipped** (exit 0) |
| Integration tests | — | **114 passed / 3 skipped** (exit 0) |
| Coverage (analytics/dashboard/API) | 63.1% | **71.7%** (gate 50%) |
| ruff check / format / mypy | clean | **clean** |
| Main DB storage | 12.4 GB | **13 GB** (freed ~15 GB in Phase 5) |

---

## 2. Step completions by phase (52/52)

### Phase 0 — Foundation & operations stability (14 steps: P0.1–P0.13, P0.7b)
Secret scan / commit hygiene; CI & workflow fixes; corpus round-trip scripts;
scheduled-HTML-scrape matrix fix; HF-429 remediation (state seed artifact,
batched single-job HTML export, source rotation); 104_tw bot-challenge
handling; Workable/Teamtailor throttling; nightly-sync wrapper exit-code
repair; venv repair for sentence-transformers; exporter state-consistency
before shard deletion; watchdog re-run + schedule alignment; nightly sync
end-to-end + classification verification; docs refreshed with verified
numbers.

### Phase 1 — Data quality hardening (12 steps: P1.1–P1.12)
Dedup dry-run + test repair; natural-key identity fix (no new duplicates);
batched natural-key dedup; content-hash duplicate flags; MinHash/LSH
evaluated (deferred with rationale); dated FX-rate table replacing static FX;
salary outlier + annualization sanity; title-classification backfill +
no_match triage; placeholder-employer resolution; PII scrubbing policy +
execution; empty bridge tables populated (not dropped); and opportunistic
backfills for sparse attributes.

### Phase 2 — Export & corpus transport integrity (7 steps: P2.1–P2.7)
Design + implementation of the **incremental export**; atomic export
state/ledger update with invariant checks; **429-resilient pull**
(footer-range reads, pacing, retry/backoff, resumable counts); ledger-vs-shard
row semantics reconciliation; refreshed train Parquet + HF documentation;
**round-trip CI smoke test + watchdog scheduling**; end-to-end corpus
verification sign-off.

### Phase 3 — Analytics, ML, and XAI (8 steps: P3.1–P3.8)
Salary dataset loader fix; salary benchmark re-run + published model card;
**per-skill × country demand forecast**; automated `skill_demand_daily`
refresh; `analytics.job_facts` populated (kept, not dropped); skill-extraction
validation + confidence tiers; **persisted XAI reports + tree-model
explanations**; coverage raised for analytics, dashboard, and API code.

### Phase 4 — Security, API, and research readiness (6 steps: P4.1–P4.6)
API authentication hardening (per-endpoint scopes, constant-time key compare,
sanitized errors); **rate limiting** (in-process sliding window, `/health`
exempt) + TLS/reverse-proxy plan; **dashboard tests + access model**
(loopback-only, read-only, no in-app auth); **removal of hardcoded DSNs and
plaintext token paths** (env-only + secrets regression guard with a pinned
23-script legacy allow-list); final end-to-end verification checklist with
sign-off; docs, licensing (MIT code / CC-BY-4.0 data), and the
**research-readiness statement**.

### Phase 5 — Platform hygiene & close-out (5 steps: P5.1–P5.5)
- **P5.1** Source-registry reconciliation: 11,269 codes classified into
  buckets (active 10,858 · disabled-but-active 158 · db-only 58 ·
  disabled-zero-row 103 · db-no-rows 92), the historical 39-entry HTML
  config-vs-site-JSON gap resolved, archive-candidate list (216) written with
  thresholds — read-only, nothing deleted.
- **P5.2** Storage prune + log rotation: after a verified backup
  (`P5.2_PRE_2026-12-30.dump`, SHA-256 recorded), dropped the 3.29 GB
  `backup_fixes_20261207` schema and the never-active 12 GB
  `job_market_intelligence_p11` DB — **~15 GB freed**; the 161 MB `sync.log`
  is now rotated (10 MB / keep 3) inside the nightly wrapper.
- **P5.3** Export frequency: **weekly full (Sundays 04:20) + daily
  incremental**; new `monitor_hf_export.py` records HF error markers, 429
  retries, commit churn, and rate-limit headers after each export (live
  window: zero errors, 2,225 commits / 7 days); schedule documented in
  `docs/export_schedule.md`.
- **P5.4** Scheduler consolidation decision: keep the GitHub Actions + Windows
  Task Scheduler split, **retire** the duplicate in-repo APScheduler
  (remoteok is CI-owned; dormant since 2026-11-29); `SUPERSEDED` headers +
  guard tests; architecture documented in
  `docs/scheduler_architecture.md`.
- **P5.5** Final regression + health report: all gates green, coverage
  71.7% ≥ baseline, storage + source-health metrics recorded, workbook
  closed out at **52/52**.

---

## 3. System architecture at completion

```
GitHub Actions (cloud)                      Windows Task Scheduler (laptop)
─────────────────────                       ─────────────────────────────
scrape_api  (every 6h, 48 sources)          JMI Corpus Sync (daily 03:20)
scrape_html (every 12h, ~10,789 sources)      pull → merge → enrich →
scrape_browser (daily, 21 sources)             classify → skill demand →
scraper_canary (weekly Sun)                    job_facts → incremental export
corpus_dump  (daily)                        JMI Corpus Sync (weekly full, Sun 04:20)
corpus_watchdog (daily)                         → authoritative --full snapshot
quality gate (per push)                     Logon catch-up (HKCU Run key)
         │                                           │
         ▼                                           ▼
   ephemeral Postgres ─► HF Parquet shards ◄──► local PostgreSQL (system of
   (scrape → publish)                                record) ──► HF export
```

- **Databases:** `job_market_intelligence` (13 GB) is the system of record;
  CI uses a throwaway seeded Postgres per run; `job_market_intelligence_test`
  (45 MB) serves integration tests.
- **Transport:** Hugging Face hosts shards, `_export_state.json` ledger,
  `state/` seed snapshot, dumps, and translation/classification overlays.
- **Security:** DB credentials and HF tokens are environment-provided only
  (`DATABASE_URL`, `LOCAL_DATABASE_URL`, `CORPUS_HF_TOKEN_FILE`); a secrets
  regression guard blocks re-introduction; API/dashboard are loopback-only
  with rate limiting and TLS documented for any future exposure.

---

## 4. Corpus health & storage (verified 2026-12-30)

| Indicator | Value |
|---|---:|
| `core.jobs` / `core.job_descriptions` | **904,669** (equal; = ledger sum) |
| Boards with data | 11,074 |
| `ref.sources` (active) | 11,269 (11,128) |
| `analytics.job_facts` | 904,669 |
| `analytics.skill_demand_daily` | 325,315 |
| Main DB | 13 GB (16 → 13 after P5.2 prunes) |
| Core (16 job_descriptions partitions) | 12 GB |
| Bridge / analytics / audit / ref | 442 MB / 66 MB / 30 MB / 10 MB |
| Ops + system + auth | ≈ 7 MB |
| Test DB | 45 MB |

Per-source↔per-country analytics, salary model ($1M bound), skill extraction
(curated taxonomy, precision 0.972 on the validation sample), and
research limitations (coverage ceilings, country weightings, dedup flags) are
stated in `docs/DATASET_CARD.md`, `docs/salary_model_card.md`, and
`docs/research_readiness.md`.

---

## 5. Quality gates & evidence

- Every step commit pushed to `origin/main` with a **SUCCESS quality gate**
  (last five: P5.1 `52605459607`, P5.2 `52613613904`, P5.3 `52621918940`,
  P5.4 `52624450222`, P5.5 `52626589392`).
- Full `pytest` on the completed tree: **5,410 passed / 99 skipped**.
- Integration (test DB): **114 passed / 3 skipped**.
- Coverage gate: **71.74%** (analytics/dashboard/API, `--cov-fail-under=50`).
- Workbook invariants: max_row 53, filter `A1:S53`, 52 unique IDs,
  4 validations, Instructions "Total steps: 52"; **Done count 52**.
- Per-step source of truth: the workbook Change Log (rows 2–62); condensed
  commit/gate ledger in Appendix A below.
- Final report commit: `05b69412` (gate `52724617164` SUCCESS).

---

## 6. Licensing, citation, and handover

- **Code:** MIT (`LICENSE`). **Data:** CC-BY-4.0 (`docs/DATA_LICENSE.md`).
- **Citation:** Job Market Intelligence Corpus, Md. Shifat Karim, 2026 —
  https://huggingface.co/datasets/Shifat2110724169/job-market-intel-corpus
  (version by snapshot date).
- **Restore path:** `docs/RESTORE.md` (dumps + shards + state snapshot).
- **Known limitations** are documented as a contract for v1 research use
  (documented coverage, taxonomy, salary model, country weightings, dedup
  semantics, snapshot-time semantics with future-dated postings).

---

## 7. What remains outside the roadmap

Phase 5 deliverables described the platform as finished; items that were
explicitly evaluated and deferred or recorded across phases (MinHash/LSH
near-dedup, ESCO taxonomy adoption, forecasting/production-serving,
near-duplicate detection, any in-app API/dashboard auth for non-loopback
exposure) are documented in their respective phase notes and decision docs and
would be scoped as new work if pursued.

---

## Appendix A — Step ledger (all 52 steps)

Commits are short SHAs on `origin/main`; gates are GitHub Actions quality runs
for that step (all **SUCCESS** unless noted).

### Phase 0 (14)

| Step | Title | Commit(s) | Gate |
|---|---|---|---|
| P0.1 | Secret scan and commit-hygiene review | — (audit only) | — |
| P0.2 | Commit and push CI/workflow fixes | `35e3112b`, `9acd63dd` | — |
| P0.3 | Commit and push corpus round-trip scripts | `c5c7d057` | `50676057580` |
| P0.4 | Commit and push new modules, scripts, tests | `f83144bd`, `9d6f80dd`, `a1091f2f`, `50c8e77c`, `5ef3eda7`, `aebc1067`, `c4f3c461` | `50685223552` |
| P0.5 | Fix scheduled HTML scrape (matrix size) | `d440c1b5`, `988c15ce` | `50688906819`, `50699519378` |
| P0.6 | Fix HF 429: state-seed artifact, batched HTML export, source rotation | `6bb585cc`, `199667d5`, `8a22eed8` | `50741523073`, `50757793602` |
| P0.7 | Make 104_tw bot challenge non-fatal or disable source | `4ef677a1`, `672c6017` | `50838837000` |
| P0.7b | Throttle vendor-hosted HTML boards (Workable/Teamtailor 429) | `dd1dc111`, `889b26bf` | `50890169825`, `50913131222` |
| P0.8 | Fix nightly sync wrapper and exit-code handling | `a072d979` | `50933216985` |
| P0.9 | Repair local venv for sentence-transformers | — (venv only) | — |
| P0.10 | Fix exporter state consistency before shard deletion | `c940f7f1` | `50995199060` |
| P0.11 | Re-run watchdog and align schedule with export | `214dbfaf`, `a23304bc`, `15abf702`, `bb2157dc` | `50996856976` |
| P0.12 | Re-run nightly sync end-to-end and verify classification | `b273e45b` | `51016325955` |
| P0.13 | Update stale docs with verified numbers | `2c5c127a` | `51221134016` |

### Phase 1 (12)

| Step | Title | Commit | Gate |
|---|---|---|---|
| P1.1 | Dedup dry-run and test repair | `7cff7112` | `51231489723` |
| P1.2 | Fix natural-key identity to prevent new duplicates | `3eb03284` | `51277711451` |
| P1.3 | Apply natural-key dedup in batches | — (data apply; script from P1.1) | — |
| P1.4 | Flag content-hash duplicates | `7fb00c3c` | `51329431325` |
| P1.5 | Evaluate MinHash/LSH (implement or defer) | `598e328d` | `51347501696` |
| P1.6 | Replace static FX with dated exchange-rate table | `23a73e33` | `51537803801` |
| P1.7 | Handle salary outliers and annualization sanity | `b89313cb` | `51560363964` |
| P1.8 | Backfill title classification and triage no_match | `512ad37e` | `51590838638` |
| P1.9 | Resolve or flag placeholder employers | `5de6f132` | `51610855022` |
| P1.10 | Define and run PII scrubbing policy | `bcc26ddd` | `51697524413` |
| P1.11 | Populate or retire empty bridge tables | `527abcd9` | `51744496355` |
| P1.12 | Optional rule-based backfills for sparse attributes | `a60e6c83` | `51862557575` |

### Phase 2 (7)

| Step | Title | Commit | Gate |
|---|---|---|---|
| P2.1 | Design and implement incremental export | `7beaa6aa` | `52107644277` |
| P2.2 | Atomic state/ledger update and invariant check | `8b094b26` | `52145366479` |
| P2.3 | Make pull resilient to HF 429 | `c887cfce` | `52168955424` |
| P2.4 | Reconcile ledger vs shard row semantics | `b1d1f6ec` | `52221520967` |
| P2.5 | Refresh train parquet and HF documentation | `de4ff6e7` | `52268931457` |
| P2.6 | Add round-trip CI smoke test and watchdog scheduling | `fb2bfd5c` | `52303549368` |
| P2.7 | End-to-end corpus verification sign-off | `93f8a3fc` | `52375001031` |

### Phase 3 (8)

| Step | Title | Commit | Gate |
|---|---|---|---|
| P3.1 | Fix salary dataset loader | `b8872e05` | `52381932983` |
| P3.2 | Re-run salary benchmark and publish model card | `7519b890` | `52390741628` |
| P3.3 | Fix demand forecast to per-skill × country | `26c55a12` | `52477102197` |
| P3.4 | Automate skill_demand_daily refresh | `cd218f1e` | `52479436042` |
| P3.5 | Populate or drop analytics.job_facts | `dbac2c75` | `52482441928` |
| P3.6 | Validate skill extraction and add confidence tiers | `4f22f945` | `52485044724` |
| P3.7 | Persist XAI reports and add tree explanations | `e6ec802c` | `52491346978` |
| P3.8 | Raise test coverage for analytics, dashboard, API | `0d487690` | `52516321784` |

### Phase 4 (6)

| Step | Title | Commit | Gate |
|---|---|---|---|
| P4.1 | Harden API authentication and errors | `4c6ddc5a` | `52546842480` |
| P4.2 | Add API rate limiting and TLS/reverse-proxy plan | `7d9f9f30` | `52550007020` |
| P4.3 | Dashboard tests and access model | `22f231af` | SUCCESS |
| P4.4 | Remove hardcoded DSNs and plaintext token paths | `60448603` | `52557633238` |
| P4.5 | Final end-to-end verification checklist | `a1f4239a` | `52559133757` |
| P4.6 | Docs, licensing, and research-readiness statement | `1467cc1a` | `52577751557` |

### Phase 5 (5)

| Step | Title | Commit | Gate |
|---|---|---|---|
| P5.1 | Source registry cleanup and reconciliation | `66bb7b7e` | `52605459607` |
| P5.2 | Prune leftover backup schema and rotate logs | `2cbfa086` | `52613613904` |
| P5.3 | Optimize export frequency and HF churn | `7660e017` | `52621918940` |
| P5.4 | Evaluate scheduler consolidation | `512a1dbd` | `52624450222` |
| P5.5 | Final regression and health report | `90d16671` | `52626589392` |

---

*Report generated by OpenCode on 2026-12-30 from the verified workbook,
repository state at `90d16671`, live database metrics, and CI gate results.
Consolidated 2026-12-30: all per-step report files folded into this single
report.*