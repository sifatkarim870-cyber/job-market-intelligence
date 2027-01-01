# Job Market Intelligence Platform

An explainable-AI job market intelligence platform: a multi-source,
entity-resolved, time-varying dataset of job postings, built for reproducible
research, forecasting, and dashboarding.

**Status (verified 2026-12-31):** the data layer is built and running.
**11,119 registered sources** (10,858 enabled in `config/sources.json`),
**938,311 postings** from **11,074 boards with data** (`ref.sources` = 11,269
rows, 11,128 active), a deployed PostgreSQL warehouse, a
normalization/entity-resolution pipeline, and a published analysis-ready
corpus on Hugging Face. The serving/model layer — REST API, dashboard, ML,
XAI — **is implemented and running**, but is in a hardening state: see
*Known issues* and *Roadmap* below.

> **Read the re-audit first.** An independent re-audit (31 Dec 2026) verified
> every headline number in this file against the live database, the test suite,
> CI workflow runs, and the Hugging Face remote. It found that earlier docs
> (904,669 rows, "52/52 complete", "scaffolding" claims) were stale or
> overclaimed. Findings: `docs/` and the audit report. Counts here are the
> live snapshot and drift as CI publishes and the nightly sync folds.

---

## What this produces

A research corpus of **938,311 job postings** across **11,074 boards** (11,119
registry entries, 10,858 enabled; `ref.sources` holds 11,269 entries / 11,128
active), published as denormalized Parquet shards on Hugging Face and as
`pg_dump` archives. Verified 2026-12-31 (live DB; read-only queries; nightly
sync was running, so counts may drift):

- Descriptions in English (`description_en`): **269,372 (28.7%)**;
  `job_title_en`: **384,508 (41.0%)**.
- Title-classified: **938,311 attempted (409,858 matched, 43.7%; 525,211
  no_match, 56.0%; 3,242 excluded)**.
- Skills linked (`bridge.job_skills`): **2,129,196 links across 453,932 jobs
  (48.4%) / 521 of 524 skills** — all links carry identical
  `tier=high / requirement=required / method=rule_based:description_keyword_scan_v1`.
- Salary disclosed: **170,071 (18.1%)**, USD-normalized: **168,629 (18.0%)**.
- Location: **555,156 rows (59.2%) with a resolved country** (120 countries);
  **374,311 rows (39.9%) have a location string but no resolved country**;
  **8,844 (0.9%) have no location**.
- `/analytics.skill_demand_daily`: 325,315 rows across 955 days / 120 countries.

The full, generated table is in [`reports/current_metrics.md`](reports/current_metrics.md);
run `uv run python scripts/publish_metrics.py` to refresh it.

**The dataset is not globally representative.** **374,311 rows (39.9%)** have
no resolved country, `ref.industries` is empty (0 rows), and language is
concentrated: English 472,980, Persian 81,253, German 75,922, Spanish 65,440,
Dutch 34,567, French 33,182, Chinese 22,889, Indonesian 22,328, Portuguese
16,491, null 15,819, then a long tail. See the
[dataset card](docs/DATASET_CARD.md) and *Limitations* below before using it
for cross-country claims.

## Architecture in one picture

```
GitHub Actions (cron)                 Kaggle GPU        Laptop (nightly 03:20)
─────────────────────                 ──────────        ─────────────────────
scrape_api  (48 enabled, 6h)  ─┐
scrape_html (10,789 enabled,12h)┤
scrape_browser (21 enabled, 24h)┘
                          ▼
  ephemeral Postgres ──► Parse→Validate→Clean→Store ──► HF shards ─┐
  (destroyed each run)                                              │
                                                                       ▼
  LOCAL POSTGRES ◄── merge ◄── run_corpus_sync.cmd ◄── pull ◄── HF ◄┘
   (system of record)  └──► incremental export ──► HF
                                (--full weekly, Sundays 04:20; see
                                 docs/export_schedule.md)

  Kaggle: NLLB-200 translations ──► translations overlay ──► apply to local
```

**Why the database lives on a laptop.** The corpus grows faster than a free
hosted Postgres would hold. Rather than buy capacity, the system is split by
write pattern: Postgres keeps the small, indexed relational slice; Parquet
shards carry the analysis-ready rows at a fraction of the storage. CI therefore
scrapes into a **throwaway container** seeded from a Hugging Face reference
snapshot, publishes shards, and destroys the container — losing a CI database
costs nothing. The laptop's Postgres is the system of record; HF is the
transport.

**Merge before export, always.** `export_corpus_to_hf.py` rebuilds `shards/`
from the database of record and deletes superseded shards only after the export
ledger proves they are safe to remove, so an unmerged CI row is not destroyed by
the push meant to publish it. `run_corpus_sync.cmd` enforces pull → merge →
translate → sections → classify → apply → export in that order, and folds every
failure into its final exit code; the export step is skipped if the merge fails.

**Incremental export (P2.1).** The daily `run_corpus_sync.cmd` export runs with
`--incremental`: each source's recent-row watermark
(`COALESCE(updated_at, created_at)`, stamped on every insert and corrective
UPDATE) is compared against the source's `_export_state.json` watermark, and
only sources whose rows actually changed are rebuilt and uploaded — unmodified
sources keep their shards byte-for-byte and their ledger entries. `--full` (the
default) remains the explicit fallback for a fresh authoritative snapshot.

**Weekly full + HF churn policy (P5.3).** `run_corpus_sync.cmd` takes an
optional `full` argument; the daily (03:20) trigger exports incrementally, while
a weekly `JMI Corpus Sync (weekly full)` task (Sundays 04:20, registered by
`register_backup_task.ps1`) runs the authoritative `--full` snapshot.
`scripts/monitor_hf_export.py` runs after every export and records commit
churn, HF 429 retries, and any real HF error markers into
`reports/hf_export_monitor_<date>.{json,md}`.

> **Known HF-state caveat (P2.2/P2.4, observed 2026-12-31):** the public
> corpus is not the clean single snapshot docs once described. The remote held
> **32,261 `shards/**` Parquet files / 5.25 GB** while `_export_state.json` had
> 11,074 entries whose `last_rows` sum to only 488,796; **21,187 files /
> 3.75 GB are not referenced by the ledger**, including 10,708 old full
> `part-0.parquet` snapshots. A ledger `last_rows` is the row count of the
> shard at `last_path` **only** — not a corpus total — so `sum(last_rows)`
> must never be compared with the local DB count in hybrid mode. Fixing the
> HF release model to a single versioned, row-counted manifest is Roadmap
> Phase 3. No row loss was proven; snapshot semantics are simply ambiguous.

**Rate-limit-proof pull (P2.3).** `sync_corpus_from_hf.py` uses one
`list_repo_tree` call plus a single paced, retried Range GET per shard to read
its Parquet footer, under bounded concurrency with a global request-rate cap
and `Retry-After`/backoff on 429/5xx. Completed counts are flushed to
`corpus_backup/footer_rows.jsonl` so an interrupted pull resumes instead of
restarting its footer pass. `merge_incoming_shards.py` retries its Hub metadata
calls with the same backoff and isolates each shard in a `process_candidates`
pass whose failures stay unrecorded — so a re-run retries exactly the shards
that failed, while every shard committed (with its atomic
`public.ci_merged_shards` row) is never downloaded again.

## The identity rule

Every join, merge, dedupe and upsert keys on the **canonical identity**
`(source_code, source_job_id)` for every posting, regardless of `posting_date`
or `posting_date_source` — never `job_id`. `job_id` is a per-database identity
sequence, so local job 12345 and CI job 12345 are unrelated postings. Keying on
`job_id` silently deleted 38 real rows from the published corpus before it was
caught.

`posting_date` is the partition key and publisher metadata, not identity. A
re-scrape whose date moved updates the existing row and keeps its original
stored `posting_date`; it never inserts a second row. PostgreSQL requires any
UNIQUE index on partitioned `core.jobs` to include `posting_date`, so
uniqueness is enforced by the two write paths (`db/job_repository.py` and
`scripts/merge_incoming_shards.py`) and supported by the non-unique identity
index in `migrations/add_job_source_identity_index.sql`. Time-series analyses
must still filter on `posting_date_source = 'source'`. Verified 2026-12-31:
**761,043 rows (81.1%)** carry `posting_date_source = 'source'` and
**177,268 (18.9%)** carry `scrape_fallback`.

### Duplicate flags (`is_duplicate_of`)

`core.jobs.is_duplicate_of` is a **one-hop** pointer to the canonical `job_id`
of a duplicate component — never a chain, cycle or dangling target. Components
join exact non-blank `content_hash` matches (same-source or cross-source). As of
2026-12-31: **37,073 rows (3.95%) are duplicate-flagged**, with **901,238
canonical rows**, **35,781 duplicate content-hash groups**, and no dangling or
chained duplicate targets. `scripts/backfill_content_hash_duplicates.py`
applies this rule idempotently: `--dry-run` writes the exact change set to an
optional JSON report, and `--apply` updates only changed rows in one
transaction and records one `audit.change_log` row per changed job. Flagged
rows remain in the corpus; the flag marks them for exclusion from
deduplicated analyses.

Near-duplicate detection (MinHash/LSH) is **deferred** (P1.5, 2026-12-23).
`core.jobs.minhash_signature` is unpopulated, so flags cover exact duplicates
only. A live 2026-12-23 evaluation found 353,059 MinHash candidate pairs at
similarity ≥0.5, but a 52-pair stratified labeled sample rejected automatic
flagging (cross-source pairs at ≥0.9 reached only 15 duplicate of 18
non-ambiguous pairs, 83.3% — below the needed precision). Evaluation artifacts:
`../P1.5_NEAR_DUP_EVALUATION_2026-12-23.md` and associated JSON files.
Near-copies with small text edits or cross-location template reuse remain
unflagged.

## Per-source pipeline

Every scraper follows the same six stages, all under
`src/job_market_intel/scrapers/<source>/`:

| Stage | File | Role |
|---|---|---|
| Fetch | `client.py` | HTTP/browser retrieval, retry/backoff, rate limiting |
| Parse | `parser.py` | raw payload → Pydantic models |
| Validate | `validation/<src>_validator.py` | batch sanity gates (min records, max skip rate) |
| Clean | `cleaning/<src>_cleaner.py` | HTML strip, encoding fixes, salary/location extraction → `CleanedJob` |
| Store | `db/job_repository.py` | upsert with SHA-256 change detection |
| Resolve | `normalization/*` | company, geo, salary — inline at insert |

`CleanedJob` is the source-agnostic contract all payloads funnel into. The
package holds **93 bespoke scraper packages** plus **3 generic engines**
(`builtin`, `html_scraper`, `browser_scraper`):
- **API:** 51 registered / 48 enabled — JSON over HTTP.
- **HTML:** 11,033 registered / 10,789 enabled — mostly the generic
  config-driven engine, backed by **10,994 site JSON configs** under
  `scrapers/html_scraper/sites/`.
- **Browser:** 35 registered / 21 enabled — SeleniumBase/Playwright, with **35
  site configs** under `scrapers/browser_scraper/sites/`.

All 93 bespoke packages are mapped to a config entry and their own
`scripts/run_<code>_scraper.py`, and all 93 have live DB rows (total 409,668;
range 5–61,192; `last_scraped` 2026-10-09..2026-12-30). 85 are enabled and
8 disabled (`indeed`, `job_com_bd`, `jobinja`, `jobsireland`, `jobsplus_mt`,
`themuse`, `work_ua`, `xpress_jobs`).

> **Known scraping-health caveat (verified 2026-12-31):** the last **6 API
> scrape workflow runs and last 5 browser scrape workflow runs all failed**.
> The 2026-12-30 API run failed 8 source jobs (`emploi_ci`, `jobbkk_th`,
> `jobkorea_kr`, `jobnet_mm`, `jobvision`, `maukerja_my`, `mojposao_hr`,
> `reed`); the browser run failed 3 (`fne_cm`, `pracuj_pl`, `rozee_pk`). One
> confirmed cause is CI schema drift — Reed failed on
> `relation "ops.reed_search_queue" does not exist`. Restoring scraper health
> is Roadmap Phase 2.

## The database

Schema applied via `../SQL_Code/job_market_intelligence_schema.sql` and 25
migration files under `migrations/`. Verified 2026-12-31: **10 schemas, 122
base tables** (including partitions), 1 populated materialized view
(`analytics.job_facts`, 938,311 rows / ~262 MB), **1,419 indexes (all valid)**,
**0 unvalidated constraints**.

`core` (jobs monthly range-partitioned by `posting_date` — **60 monthly
partitions, 2024-08 through 2029-07, plus `jobs_default` = 61 child tables**
holding 10,682 legacy rows dated 2003-01-30..2024-07-31; descriptions,
companies, aliases) · `ref` (17 lookup tables) · `bridge` (3 job↔skill, benefit
and primary-category association tables) · `salary` (current salaries +
append-only history + currency-rate table) · `ops` (sessions, logs, failures,
query queues) · `audit` (append-only status and field-change history) ·
`analytics` (facts, daily skill demand, active-jobs view) · `auth` · `system`.
Database size ≈ 13 GB; `max_connections=100`.

`core.jobs` carries `posting_date_source`: `source` when the publisher supplied
the date (761,043 / 81.1%), `scrape_fallback` when the first scrape date was
substituted (177,268 / 18.9%); time-series queries must filter on `source`.

Runtime scraper access goes through `db/`; batch and corpus-sync scripts use
their own SQLAlchemy connections by design. See `docs/DATABASE_INTERFACE.md`.

## Normalization — the research value

All six stages are conservative by design: they **propose**, a human approves.

| Stage | Strategy | Verified coverage (2026-12-31) |
|---|---|---:|
| Dedup | content-hash components → `is_duplicate_of` | 37,073 rows (3.95%) flagged; 35,781 groups; 901,238 canonical |
| Company resolution | pg_trgm similarity → alias candidates; never auto-merged | 145,527 companies; 88,164 rows (9.4%) at 3 placeholder companies (47,577 / 23,087 / 17,500); 229 with domain/website; 3 verified |
| Skill extraction | regex over `ref.skills` (524 skills) on description text | 453,932 jobs (48.4%) / 2,129,196 links; recall 0.3971 on automated proxy gold (report 2026-12-29) |
| Salary standardization | pay period × dated FX rate → USD annual | 170,071 disclosed (18.1%); 168,629 USD-normalized (18.0%) — see salary caveat below |
| Geographic resolution | split `"Berlin, Germany · Remote"` → `ref.locations` | 555,156 rows with country (120 countries); 374,311 location-but-no-country |
| Title classification | local embeddings → 2,192-title taxonomy, calibrated 0.78 threshold | 409,858 matched (43.7%); 525,211 no_match (56.0%); 3,242 excluded |

**Salary caveat (P1.1 quarantine applied 2027-01-01).** `salary.job_salaries`
has **178,224 disclosed rows**; **151,836 (85.5% of disclosed) are
`is_salary_valid`** — disclosed, both normalized bounds strictly positive, and
not outlier-flagged. Everything else is `is_salary_valid = FALSE` (quarantined,
never deleted): 7,407 nonpositive bounds, 18,589 disclosed with a NULL
normalized bound, 397 outlier-flagged (242 over-$1M, 122 period-mislabel, 34
currency-mislabel), 118 disclosed without currency. Consumers must filter
`is_salary_valid = TRUE` (or recompute the same predicate); the raw values are
never rewritten. A CHECK constraint guarantees a `TRUE` flag always satisfies
the predicate; the schema still keeps the flagged values for remediation.

Translation is local (NLLB): descriptions and titles are translated with local
lazy-loaded NLLB (`normalization/translation.py`, default
`facebook/nllb-200-distilled-1.3B`), with manual Qwen 2.5 7B GPU backfills in
`notebooks/colab_qwen_translation.ipynb` and
`notebooks/kaggle_qwen_title_backfill.ipynb`. No hosted LLM API, so no
per-row cost.

Provenance is **partial**: `translated_by` is populated for **131,555 rows
(14.0%)** with values `cache_backfill`, `pre_existing`,
`qwen2.5-7b-title-backfill`, and `translation:nllb-200-distilled-600M:v1`
(note: the tag references 600M while the code default is 1.3B — provenance
tags are not fully consistent). `job_title_en` 384,508 rows, `description_en`
269,372 rows. No per-row `fx_date` is stored, so the effective salary rate date
is recoverable only through the carry-forward join.

## Limitations

- **Not globally representative:** 374,311 rows (39.9%) have no resolved
  country; language is dominated by English (472,980), Persian (81,253),
  German (75,922), Spanish (65,440).
- **Employer identity is incomplete:** 88,164 rows (9.4%) point at three
  flagged placeholder companies (`core.companies.is_placeholder = true`);
  only 229 companies carry domain/website and 3 are verified.
- **Dates:** 18.9% use the first scrape date (`scrape_fallback`); filter
  `posting_date_source = 'source'` for time-series work. Posting dates range
  2003-01-30..2027-02-01; 12 future-dated postings exist.
- **PII (P1.10):** stored description text is scrubbed of email addresses,
  `mailto:` links and phone numbers; **935,655 of 938,311 rows are
  `pii_scrubbed`**; `description_raw` is empty corpus-wide (no raw HTML
  retained) and `empty_clean` = 3,445. One residual email-like pattern was
  found in a residual check (0 phone-like). Personal names and unrecognised
  formats are deliberately **not** scrubbed.
- **Structured fields are sparse by design:** `ref.industries` is empty (0
  rows); null rates on the live corpus: `normalized_title` 528,453 (56.3%),
  `category` 703,711 (75.0%), `industry` 938,311 (100%), `experience` 508,551
  (54.2%), `employment_type` 348,591 (37.2%), `remote` 852,697 (90.9%),
  `education` 632,654 (67.4%), `closing_date` 287,053 (30.6%). Sparse
  attribute backfills (P1.12) explicitly do **not** invent values.
- **Title classification:** 56.0% `no_match` (525,211) — the largest
  categorical gap; taxonomy is 2,192 curated titles; 56.0% of title rows
  unmatched.
- **Skills:** rule-based keyword scan, not ML/NER; all 2,129,196 links carry
  identical tier/requirement/method metadata, so confidence and
  required/preferred distinctions are **non-functional**; skill recall 0.3971
  on an automated proxy gold set. Top skills are generic soft skills
  (`Communication` 185,375, `Sales` 115,067, `Teamwork` 107,742). Treat
  skill-demand findings as "keyword presence", not validated requirements.
- **Deduplication:** 37,073 rows (3.95%) carry an `is_duplicate_of` flag and
  remain in the corpus; near-duplicates remain unflagged (MinHash deferred).
- **HF snapshot ambiguity:** the remote `shards/` tree mixes full snapshots
  and CI increments; naive `shards/**/*.parquet` reading can double-count.
  Prefer the ledger (`_export_state.json`) or Roadmap Phase 3's manifest.

The full limitation list is in [`docs/DATASET_CARD.md`](docs/DATASET_CARD.md).

## Layout

```
job-market-intel/
├── src/job_market_intel/     # installable package
│   ├── common/               # config, logging, HTTP, retry
│   ├── db/                   # engine/session/transaction/repositories
│   ├── scrapers/<source>/    # 93 bespoke packages + 3 generic engines
│   ├── cleaning/             # per-source cleaners + shared text utils (incl. PII)
│   ├── validation/           # per-source validators
│   ├── normalization/        # entity resolution + extraction (titles, skills, translation)
│   ├── api/                  # stdlib ThreadingHTTPServer REST API (3 scoped endpoints)
│   ├── dashboard/            # stdlib ThreadingHTTPServer read-only dashboard (127.0.0.1:8505)
│   ├── ml/                   # salary benchmark, topics, demand forecast (offline)
│   ├── xai/                  # permutation importance, linear attribution, tree ablation
│   └── analytics/            # skill-demand aggregation
├── tests/                    # 264 files, 5,509 tests (5,392 unit + 117 integration)
├── scripts/                  # runners, sync, exporters, metrics, monitoring
├── seed/                     # reference-data seeders (`python -m seed.run_all`)
├── migrations/               # 25 schema migration SQL files
├── analysis/                 # step30 EDA, legacy step31 Streamlit dashboard
├── diagnostics/              # read-only scoping queries (gitignored)
├── reports/                  # generated coverage/metrics/monitor snapshots
├── docs/                     # interface guide, dataset card, CI/DB runbook
└── config/sources.json       # THE source registry — CI builds its matrix from this
```

> The API is **not** FastAPI: `src/job_market_intel/api/server.py` is a
> standard-library `ThreadingHTTPServer` with `/v1/health`,
> `/v1/jobs/summary`, `/v1/skills/demand`, `/v1/ml/benchmark`, hashed-key
> auth, and sanitized errors (loopback default). Rate limiting is
> **auth-first and identity-keyed** (authenticated `api_key_id`, peer IP for
> unauthenticated, bounded bucket map with expiry eviction, pre-auth IP
> shield, capped concurrent request threads) — hardened 2027-01-01 (Phase 0.3).
> Dashboard cold-query latency and related cache bounds remain Phase 4 work.
>
> **HF release contract (Phase 3.5):** consumers must follow
> [`docs/RELEASE_READER_CONTRACT.md`](docs/RELEASE_READER_CONTRACT.md) —
> pin `current_release.json`, import `full_parts` then `increment_parts` in
> order, and use `rows` as the corpus total. Never glob `shards/**/*`
> (superseded files double-count). The `dumps/` tree is a transport/legacy
> tree, not the backup of record.

## Setup

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/) (the local venv is
3.13; CI targets 3.11).

```bash
uv venv
uv sync --extra dev --extra test
cp .env.example .env          # then fill in DATABASE_URL, REED_API_KEY, HF token
uv run python scripts/verify_env.py
```

PostgreSQL **18+** must be running with the schema applied
(`../SQL_Code/job_market_intelligence_schema.sql`) or the migration chain, and
reference data seeded (`python -m seed.run_all`).

## Daily commands

```bash
# the single most useful command — must print "HF agrees" after a completed sync
uv run python scripts/verify_local_hf_parity.py

# full nightly cycle: pull -> merge -> enrich -> classify -> export
scripts/run_corpus_sync.cmd

# health
uv run python scripts/check_sources_registry.py    # "registry consistent"
uv run python scripts/publish_metrics.py           # refresh reports/current_metrics.md
uv run pytest tests -q --no-cov
uv run ruff check . && uv run ruff format .
```

> `verify_local_hf_parity.py` currently reads **all** remote shards via
> pyarrow into an in-memory dict; with today's 32k+ shard surface it is slow
> and treats duplicate/superseded shards at face value. Until the manifest
> work (Phase 3), treat its output as indicative, not authoritative.

## Adding a source

1. Create `src/job_market_intel/scrapers/<name>/` (client, config, models,
   parser, pipeline, exceptions), or add a `sites/<name>.json` config if a
   generic HTML/browser engine already fits.
2. Add `cleaning/<name>_cleaner.py` and `validation/<name>_validator.py`.
3. Add a line to `config/sources.json` — `code` **must** equal
   `ref.sources.source_code`, because the corpus exporter filters on it.
4. `uv run python scripts/register_source.py <name>` — registers locally *and*
   on HF; the HF copy is required or CI cannot run the source.
5. `scripts/run_<name>_scraper.py`, then the test suite.

13 of the 93 bespoke scrapers currently have **no test reference**
(`adem_lu, ajira_tz, corporatestaffing_ke, finn_no, hiiraan_jobs, kariyer_net,
karriere_at, mojposao_hr, nationalevacaturebank_nl, nea_gov_kh, philjobnet,
shine, vrabotuvanje_mk`); 64 have directly named `test_<pkg>*` files. Add tests
for every new scraper. `tests/README.md` has the long form.

## Testing and quality (verified 2026-12-31)

- **264 test files; 5,509 tests collected (5,392 unit + 117 integration).**
- Full `pytest` with DB env unset: **5,410 passed / 99 skipped / 0 failed**
  (rc 0); all 99 skips are 18 integration files requiring `TEST_DATABASE_URL`.
- Integration run on test DB `job_market_intelligence_test`:
  **114 passed / 3 skipped / 0 failed** (rc 0).
- `ruff check .` clean; `ruff format --check .` clean over 1,437 files;
  `mypy src` success in 872 files.
- Targeted coverage (API + dashboard, 414 statements): **72% overall**;
  `dashboard/queries.py` is the weak spot at **48%** (151 stmts / 79 missed).
- `pip check` reports **3 dependency conflicts** (datasets/fsspec;
  kaggle+certifi; kagglesdk+certifi). No dependency CVE audit has been run.

**Known caveat:** scraper tests are fixture/parser tests and do not re-fetch
live sites — passing tests coexist with repeatedly failing scheduled CI runs.

## Secrets

Never commit `.env` or credentials. Needed at runtime: `DATABASE_URL`,
`REED_API_KEY`, `INDEED_PROXY_*`, and a Hugging Face **write** token — supply it
via `HF_TOKEN` in CI, or `CORPUS_HF_TOKEN` / `CORPUS_HF_TOKEN_FILE` locally.

> **Rotating the HF token requires four coordinated updates**: the local
> `Hugging_Face_token.txt`, the `HF_TOKEN` GitHub secret, the Kaggle creds
> dataset, and any local `.env`. Miss the GitHub one and every workflow 401s
> while still reporting success, because the shard exporter is deliberately
> fail-open. Rotate them all, then verify with a real run.

## Known issues (independent re-audit, 2026-12-31)

Highest-severity findings, in priority order (full detail in the audit report):

1. **No verified current full backup / restore drill.** `docs/RESTORE.md`
   calls the laptop the system of record; HF dumps are CI-ephemeral or stale;
   the latest full local dump is `DataBase/P5.2_PRE_2026-12-30.dump`. No
   automated fresh full dump or restore test is evidenced. → **Phase 0.**
2. **HF corpus snapshot semantics are ambiguous** (32,261 shards vs ledger sum
   488,796; 21,187 unreferenced files) and documented invariants are stale.
   → **Phase 3.**
3. **API rate limiter** — formerly bypassable/unbounded (`api/server.py`
   `_rate_key` used the unauthenticated `X-API-Public-Key` header;
   `rate_limit.py` `_hits` never evicted). **Fixed 2027-01-01 (Phase 0.3):**
   auth-first identity-keyed buckets, bounded LRU with expiry eviction,
   pre-auth per-IP shield, capped concurrent threads + socket timeout.
   → Dashboard cold-query latency and cache bounds remain **Phase 4.**
4. **Scheduled scraping is failing** (last 6 API runs, last 5 browser runs;
   **CI schema drift fixed 2027-01-01 / Phase 0.4** — `ops.reed_search_queue`
   was never applied to the live DB, so every CI `state/schema.sql` snapshot
   lacked it; the migration is now applied and `scripts/check_schema_parity.py`
   guards parity in the nightly sync + at state-snapshot publish. Remaining:
   queue seeding + per-source triage of the failing scraper jobs). → **Phase 0.5/2.**
5. **Data completeness/quality gaps** (56% title no_match, empty industry,
   39.9% location-but-no-country, nonpositive salaries, flat skill
   confidence). → **Phase 1.**
6. **Dashboard cold queries 8.7–31.3 s and unbounded `_CACHE` / threads.**
   → **Phase 4.**
7. **ML/XAI claims exceed evidence** (demand forecast loses to seasonal naive
   on most series; XAI is permutation/ablation, not SHAP). → **Phase 5.**
8. **Stale/contradictory docs** (this file was the worst offender; also
   `docs/final_verification.md`, `reports/current_metrics.md`). → **Phase 6.**

## Roadmap

The data layer is operational. The serving/model layers (**API, dashboard, ML,
XAI**) exist and run but require hardening before production/publication use.
Sequenced phases with acceptance criteria live in the audit report; summary:

- **Phase 0 — Protect/stabilize:** fresh verified backup + restore drill;
  frozen audit baseline; fix API rate limiter; CI schema parity + failing-run
  triage.
- **Phase 1 — Data integrity:** salary quarantine/validation, DQ scorecards,
  country/company resolution, posting-date provenance.
- **Phase 2 — Scraper reliability/observability:** CI state parity, per-source
  telemetry in `ops` tables, tests for the 13 untested scrapers, engine
  canaries.
- **Phase 3 — Atomic HF releases:** single versioned manifest, guarded
  pruning, manifest-based parity.
- **Phase 4 — API/dashboard performance:** bounded cache/threads/pool, latency
  budgets.
- **Phase 5 — ML/XAI re-baseline:** human-labelled gold sets, recursive
  forecast evaluation, exact-vs-approximate XAI labeling, model cards.
- **Phase 6 — Docs/tests/hygiene:** generated metrics, docs-accuracy CI, test
  coverage closure, dependency/secret cleanup.

**Recent verified state.** Corpus **966,615 rows** / 11,074 boards-with-data (2027-01-01 README refresh; replaced the 2026-12-31 938,311 figure — the sync merged more CI rows); registry 11,119 entries (**10,850 enabled** after Phase 0.5 quarantines, 10,858 before); 25 migrations; 1,419 indexes; `analytics.job_facts` matview refreshed to match `core.jobs` (2027-01-01); nightly sync + weekly full task registered in Windows Task Scheduler. `reports/current_metrics.md` is regenerated by `scripts/publish_metrics.py` but still reflects the 2026-12-28 (904,669-row) snapshot — regenerate or treat as stale. `docs/final_verification.md` (45 of 52, Phase 4 1-of-6) and `docs/FINAL_PROJECT_COMPLETION_REPORT.md` (52/52) are **both stale and contradictory**; neither is a reliable readiness statement — see the re-audit.

**Phase 0 status (2027-01-01):** 0.1 backup+restore ✅ · 0.2 baseline ✅ · 0.3 API rate limiter ✅ · 0.4 CI schema parity ✅ (`ops.reed_search_queue` migration applied; HF `state/` republish pending HF token) · 0.5 failure triage ✅ (7 API + 2 browser sources root-caused; 8 quarantined in `config/sources.json`; report `reports/scraper_failure_triage_2027-01-01.md`) · 0.6 alerting seed ✅ (`scripts/notify_sync_failure.py` wired into the nightly wrapper — local `SYNC_ALERT_<date>.{json,md}` artifact + optional `SYNC_ALERT_WEBHOOK_URL`). Detailed per-step evidence in `docs/AUTOMATION_MASTER_PLAN.md`.

## Verification (2026-12-31)

Verified on **2026-12-31** (read-only Postgres queries, `PYTHONDONTWRITEBYTECODE=1`;
local DB `job_market_intelligence`; HF API listing; GitHub workflow run
statuses) with an active nightly sync running (counts drift after the next
merge cycle):

```bash
uv run python scripts/publish_metrics.py --output reports/current_metrics.md   # stale (2026-12-28) until regenerated
# SQL against local Postgres (read-only): core.jobs=938,311; descriptions=938,311;
# job_facts=938,311; job_salaries=934,743 distinct; sources=11,269 (11,128 active);
# skills=524; skill_demand_daily=325,315; job_skills=2,129,196; benefits=175,267;
# categories=234,600; normalized_titles=2,192; ci_merged_shards=231,575; migrations=25
uv run python scripts/export_corpus_to_hf.py --incremental   # see HF caveat above
uv run python scripts/verify_hf_corpus.py                     # watchdog (log shows HF 429 retries)
```

Local DB of record: **938,311 jobs / 11,074 boards with data**; jobs ==
descriptions (0 orphans). All test, lint, and integration figures above were
produced during this audit. HF remote state (2026-12-31): 32,294 sibling files,
32,261 `shards/**` Parquet files / 5,250,478,093 B, 5 `data/train-*.parquet`
(1,537,484,662 B), 5 `dumps/` files (113,256,968 B), 18 `state/` files,
`_export_state.json` = 11,074 entries / `sum(last_rows)` 488,796 /
`sum(last_bytes)` 1,498,554,296, with 21,187 unreferenced files (3,751,923,797 B).
Git HEAD `ea31490f` (`main`).

## License

Code is **MIT** (see [`LICENSE`](LICENSE)); the published dataset is
**CC-BY-4.0** (see [`docs/DATA_LICENSE.md`](docs/DATA_LICENSE.md)). The
Hugging Face dataset card repeats the data license and the limitations above.