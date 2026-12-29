# Job Market Intelligence Platform

An explainable-AI job market intelligence platform: a multi-source,
entity-resolved, time-varying dataset of job postings, built for reproducible
research, forecasting, and dashboarding.

**Status:** the data layer is built and running. **11,119 registered sources
(10,858 enabled)**, **904,669 postings** from **11,074 boards with data**, a
deployed PostgreSQL warehouse, a normalization/entity-resolution pipeline, and a
published analysis-ready corpus. The serving/model layer (production API,
forecasting, XAI) is roadmap work (Phases 3–4) — see *Roadmap*.

**Verified on 2026-12-28** (local Postgres + HF API; commands and exact snapshot
numbers in [Verification](#verification-2026-12-28) below).

---

## What this produces

A research corpus of **904,669 job postings** across **11,074 boards** (11,119
registry entries, 10,858 enabled; `ref.sources` holds 11,267 entries / 11,126
active), published as denormalized Parquet shards on Hugging Face and as
`pg_dump` archives. English descriptions: **268,767 (29.7%)**. Title-classified:
**904,669 attempted (398,274 matched, 44.0%)**. Skills: **447,994 (49.5%)**.
Salary amount: **164,525 (18.2%)**, USD-normalized: **163,051 (18.0%)**.
Location resolved: **895,850 (99.0%)**. The full, generated table is in
[`reports/current_metrics.md`](reports/current_metrics.md); run
`uv run python scripts/publish_metrics.py` to refresh it.

**The dataset is not globally representative.** **366,745 rows (40.5%)** have no
resolved country and **20.2%** have unresolved employer identity (5.9% historical
CI-merge sentinel + 14.3% `Unknown employer`). Language is concentrated:
English 51.8%, Persian 10.1%, German 7.9%, Spanish 5.5%. See the
[dataset card](docs/DATASET_CARD.md) and *Limitations* below before using it for
cross-country claims.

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
translate → sections → classify → apply → export in that order.

**Incremental export (P2.1).** The daily `run_corpus_sync.cmd` export runs with
`--incremental`: each source's recent-row watermark
(`COALESCE(updated_at, created_at)`, stamped on every insert and corrective
UPDATE) is compared against the source's `_export_state.json` watermark, and
only sources whose rows actually changed are rebuilt and uploaded — unmodified
sources keep their shards byte-for-byte and their ledger entries. `--full` (the
default) remains the explicit fallback for a fresh authoritative snapshot, with
the identical safety guarantees. Row parity is enforced per source in both
modes (written shard rows == local row count, and the ledger's `sum(last_rows)`
against the local total, with preserved unmerged CI shards warned about, not
failed). The first incremental run after a long period without a full snapshot
re-grounds every source with a stale or increment-pointed ledger entry to a
fresh full `part-0` shard — the same work one full export would do, after which
daily runs only touch genuinely changed sources.

**Weekly full + HF churn policy (P5.3).** `run_corpus_sync.cmd` takes an
optional `full` argument; the daily (03:20) and logon triggers export
incrementally, while a weekly `JMI Corpus Sync (weekly full)` task (Sundays
04:20, registered by `register_backup_task.ps1`) runs the authoritative
`--full` snapshot — replacing the historical daily full rewrite (~2.3 GB /
10,802 shards) with one weekly recount. `scripts/monitor_hf_export.py` runs
after every export and records commit churn, HF 429 retries, and any real HF
error markers into `reports/hf_export_monitor_<date>.{json,md}` (exit 1 + the
nightly `FINAL_RC` when a marker is found; timestamp/filename millis are
excluded so there are no false positives). Full cadence details:
`docs/export_schedule.md`.

**Export-state invariants (P2.2).** `_export_state.json` is committed in one
atomic Hub commit *before* any superseded shard is deleted, and only after the
ledger passes its invariant check: every `last_path` exists on the Hub, sits
under its own `source=<code>/` partition, and is not shared by two entries;
each `last_rows` equals the Parquet rows of the shard it names and
`sum(last_rows)` equals those shard rows; every source with a shard file is in
the ledger. Incremental runs deep-check the freshly written shards from local
files and check untouched entries structurally; the nightly corpus watchdog
reads every remote footer. A pre-delete guard refuses any delete list naming a
path in the new ledger, and after the delete batches the repository is
re-listed to re-verify the committed ledger (no dangling `last_path`). The
quality gate runs `tests/unit/scripts/test_export_state_invariants.py` as its
own `export_state_invariant` job, exercising both the exporter verifier and the
watchdog sibling check on a synthetic repository.

**Rate-limit-proof pull (P2.3).** `sync_corpus_from_hf.py` replaced its
DuckDB-driven row count (one HTTP HEAD per shard; collapsed into `429 Too Many
Requests` on 2026-12-21) with one `list_repo_tree` call plus a single paced,
retried Range GET per shard to read its Parquet footer. Footer reads run under
bounded concurrency with a global request-rate cap and `Retry-After`/backoff on
429/5xx. Completed counts are flushed to `corpus_backup/footer_rows.jsonl` as
they land, so an interrupted pull resumes instead of restarting its footer pass,
and the cache is compacted and reused across runs for unchanged files.
`merge_incoming_shards.py` retries its Hub metadata calls with the same
backoff, handles 5xx/transport errors on shard downloads, and isolates each
shard in a `process_candidates` pass whose failures stay unrecorded -- so a
re-run retries exactly the shards that failed, while every shard committed (with
its atomic `public.ci_merged_shards` row) is never downloaded again.

**Ledger row semantics (P2.4).** A ledger `last_rows` is the Parquet row count
of the file at `last_path` — *all* of a source's rows for a `part-0.parquet`
snapshot, only that batch's new rows for a timestamped CI increment shard. So
`sum(last_rows)` is a shard-file sum (combined with the P2.2 `last_rows ==
shard rows` invariant it reconciles exactly), not the corpus row total; the
total is the sum over all shards. The merge's "shard holds N rows but the
ledger recorded M" check applies only to the exact `last_path` (the 
pre-2026-12-22 flood that compared every shard was removed in P0.12), and
`process_candidates` now caps such warnings with a run summary.

## The identity rule

Every join, merge, dedupe and upsert keys on the **canonical identity**
`(source_code, source_job_id)` for every posting, regardless of `posting_date`
or `posting_date_source` — never `job_id`. `job_id` is a per-database identity
sequence, so local job 12345 and CI job 12345 are unrelated postings. Keying on
`job_id` silently deleted 38 real rows from the published corpus before it was
caught.

`posting_date` is the partition key and publisher metadata, not identity. A
re-scrape whose date moved (whether publisher-supplied or the
`scrape_fallback` date substituted when the publisher omitted one) updates the
existing row and keeps its original stored `posting_date`; it never inserts a
second row. PostgreSQL requires any UNIQUE index on partitioned `core.jobs` to
include `posting_date`, so uniqueness is enforced by the two write paths
(`db/job_repository.py` and `scripts/merge_incoming_shards.py`) and supported by
the non-unique identity index in `migrations/add_job_source_identity_index.sql`.
Time-series analyses must still filter on `posting_date_source = 'source'`. A
2026-11-08 labelling pass relabelled pre-existing fallback rows
and collapsed the duplicates the old fallback had introduced, but undated boards
keep producing more: **174,239 rows (21.5%)** currently carry the
`scrape_fallback` label (publisher-supplied: 637,393 / 78.5%).

### Duplicate flags (`is_duplicate_of`)

`core.jobs.is_duplicate_of` is a **one-hop** pointer to the canonical `job_id`
of a duplicate component — never a chain, cycle or dangling target. Components
join exact non-blank `content_hash` matches (same-source or cross-source) with
existing valid `is_duplicate_of` edges. Within a component the canonical row
has the highest `ref.sources.trust_score` (NULL sorts last), then the earliest
`posting_date`, then the lowest `job_id`; every other row points directly to
it. Dangling and self references are cleared. `scripts/backfill_content_hash_duplicates.py`
applies this rule idempotently: `--dry-run` writes the exact change set to an
optional JSON report, and `--apply` updates only changed rows in one
transaction and records one `audit.change_log` row per changed job. Flagged
rows remain in the corpus; the flag marks them for exclusion from
deduplicated analyses.

Near-duplicate detection (MinHash/LSH) is **deferred** (P1.5, 2026-12-23).
`core.jobs.minhash_signature` is unpopulated (SQL `count(minhash_signature) = 0`),
so flags cover exact duplicates only: canonical identity, exact non-blank
`content_hash` matches, and the conservative cross-source title + company +
3-day window match. A live 2026-12-23 evaluation on 162,445 unflagged rows in
46,954 same-company/title groups found 353,059 MinHash candidate pairs at
similarity ≥0.5, but a 52-pair stratified labeled sample rejected automatic
flagging: same-source pairs were mostly distinct multi-location/template
postings (5 duplicate / 19 distinct / 1 ambiguous), while high-similarity
cross-source pairs (≥0.9) reached only 15 duplicate of 18 non-ambiguous pairs
(83.3%) — below the precision needed for automatic flags. The evaluation and
labeled pairs are in `../P1.5_NEAR_DUP_EVALUATION_2026-12-23.md`,
`../P1.5_MINHASH_EVAL_2026-12-23.json` and
`../P1.5_LABELED_SAMPLE_2026-12-23.json`. Near-duplicate copies with small
text edits or cross-location template reuse remain unflagged in the corpus.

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

`CleanedJob` is the source-agnostic contract all payloads funnel into, which is
why adding a source is mechanical rather than architectural. The package holds
**93 bespoke scraper packages** plus **3 generic engines** (`builtin`,
`html_scraper`, `browser_scraper`), driven by **98 `run_*scraper*.py` runner
scripts**.

**Three fetch patterns** (counts from `config/sources.json`):
- API: **51 registered / 48 enabled** — JSON over HTTP.
- HTML: **11,033 registered / 10,789 enabled** — mostly the generic
  config-driven engine, backed by **10,994 site JSON configs** under
  `scrapers/html_scraper/sites/`.
- Browser: **35 registered / 21 enabled** — SeleniumBase/Playwright, with **35
  site configs** under `scrapers/browser_scraper/sites/`.

## The database

`../SQL_Code/job_market_intelligence_schema.sql` — 9 application schemas (plus
`public`; the laptop also carries a local `backup_fixes_20261207` backup schema)
and **136 base tables/partitions** across non-system schemas.

`core` (jobs monthly range-partitioned by `posting_date` — **60 monthly
partitions, 2024-08 through 2029-07, plus `jobs_default` = 61 child tables**,
descriptions, companies, aliases) · `ref` (17 lookup tables) · `bridge` (3
job↔skill, benefit and primary-category association tables; P1.11 retired the
empty `job_languages` and `company_industries` tables) · `salary` (current salaries +
append-only history + currency-rate table) · `ops` (sessions, logs, failures,
query queues) · `audit` (append-only status and field-change history) ·
`analytics` (facts, daily skill demand, active-jobs view) · `auth` · `system`.

`core.jobs` also carries **`posting_date_source`**: `source` when the publisher
supplied the date, `scrape_fallback` when the first scrape date was substituted.
**174,239 rows (21.5%)** are fallbacks; time-series queries must filter on
`source`.

Design decisions and their rationale are in
`../DesignPrompt/job_market_intelligence_db_design.md`.

Runtime scraper access goes through `db/`; batch and corpus-sync scripts use
their own SQLAlchemy connections by design (they must run without the app
settings). See `docs/DATABASE_INTERFACE.md`.

## Normalization — the research value

All six stages are conservative by design: they **propose**, a human approves.
Nothing auto-merges entities or invents taxonomy terms.

| Stage | Strategy | Measured coverage (2026-12-23) |
|---|---|---:|
| Dedup | title+company+date-window cross-source match → `is_duplicate_of` | 5,102 rows (0.6%) flagged; 0 natural-key duplicate groups |
| Company resolution | pg_trgm similarity → alias candidates; never auto-merged | 79.8% real employer; 5.9% sentinel; 14.3% Unknown employer |
| Skill extraction | regex over `ref.skills` (524 skills) on description text | 454,257 (56.0%) |
| Salary standardization | pay period × dated FX rate → USD annual | 142,959 (17.6%) disclosed amounts; 109,514 (13.5%) USD-normalized |
| Geographic resolution | split `"Berlin, Germany · Remote"` → `ref.locations` | 802,952 (98.9%); 120 countries |
| Title classification | local embeddings → a 2,192-title taxonomy (88 added P1.8), calibrated hybrid v2 (0.78 threshold) | 818,034 attempted (100%); 369,867 matched (45.2%); avg confidence 0.891 (P1.8 live 2026-12-24) |

The salary USD-normalized count above is from the live 2026-12-24 DB after
P1.6 dated-FX re-normalization and the P1.7 remediation: **145,419** bounded
rows with a currency are normalized (out of 145,440 bounded; 21 disclosed
bounded rows with NULL currency stay unnormalized and are documented, not
guessed). P1.7's two fixes mattered: the 369 Computrabajo Peru rows that had
no `ref.currencies` row for PEN are now normalized (145,050 → 145,419), and
every row whose normalized annual bound exceeds $1,000,000 carries
`is_salary_outlier = true` with a closed-set `salary_outlier_reason`
(166 flagged, **0 unflagged** — enforced by CHECK constraints in the schema).
The next corpus export carries the updated figures.

Translation is local (NLLB-200): descriptions on Kaggle GPU, published as an
additive overlay; titles were backfilled locally. No hosted LLM API, so no
per-row cost.

Provenance is **partial**: `title_classified_by` is set for all 811,632 rows
(hybrid 655,375 / embedding 156,253 / legacy 4), but `translated_by` is NULL for
**673,408 of 811,632 rows (83.0%; older backfills did not stamp it)**, and FX
normalization resolves the newest dated row in `salary.currency_exchange_rates`
with `rate_date <= posting_date` (populated by `scripts/sync_fx_rates.py`,
provenance in `source`; USD is the identity, IRT is derived from IRR). No
per-row `fx_date` column is stored, so the effective rate date is recoverable
only through that carry-forward join. The dataset card states these gaps; it
does not claim full provenance.

## Limitations

- **Not globally representative:** 41.5% of rows have no resolved country;
  English 51.8%, Persian 10.1%, German 7.9%, Spanish 5.5% dominate language.
- **Employer identity is incomplete:** after P1.9 (2026-12-24), **73,504 rows
  (9.0%)** point at a flagged placeholder company — `(unknown -- merged from CI
  shard)` 47,577, `Confidential employer` 15,470, `Unknown employer` 10,457 —
  while **102,066 `*_careers` ATS rows were resolved to their real employers**
  (the board's registered name; e.g. "Cvshealth", "Hitachi"; 1,784 companies
  created). The three sentinel/placeholder companies carry
  `core.companies.is_placeholder = true` (analytics can exclude/downweight).
  Real employer now resolves for **744,530 rows (91.0%)** (was 79.8%).
- **Dates:** 21.5% use the first scrape date (`scrape_fallback`); filter
  `posting_date_source = 'source'` for time-series work. The latest
  `posting_date` is 2027-02-01 (future-dated postings exist).
- **PII (P1.10, 2026-12-25):** stored description text is scrubbed of email
  addresses, `mailto:` links and phone numbers (`[REDACTED]`; **130,367 rows
  redacted**, `pii_scrubbed = true` on all 815,702 description rows, ingestion
  scrubs+flags going forward). Personal names and unrecognised formats are
  deliberately **not** scrubbed (documented policy in
  `cleaning/pii_redaction.py` and the dataset card).
- **Sparse attribute backfills (P1.12, 2026-12-26):** `experience_level_id`,
  `employment_type_id` and `remote_work_type_id` are backfilled **only** where
  explicit, testable rules exist (`cleaning/sparse_attribute_rules.py`;
  `scripts/backfill_sparse_attributes.py --dry-run|--apply`, NULL-only and
  idempotent). Live NULL rates moved to **experience 52.66%** (was 54.97%),
  **employment 36.69%** (was 38.84%), **remote work 90.12%** (was 91.57%) on
  866,958 rows. Everything else stays NULL by design: titles carry no explicit
  marker, the description has no structured label, or (remote) the posting
  says "Remote" without naming a scope — the taxonomy has no "remote,
  unspecified" code, so the scope is never invented.
- **Coverage ceilings:** English descriptions 33.4%; salary amount 17.6% / USD
  13.5%; skills 56.0%; title matched 45.2% on the live 2026-12-24 table (see
  below). The P0-era 0.55 threshold and its 0.70-cutoff variant are historical:
  the calibrated 0.78 hybrid v2 pipeline has been live since 2026-11-10 and
  P1.8 re-stamped **every** row with it, so old `embedding:…:v1` matches were
  re-graded honestly (matched fell 407,171 → 369,867 as hallucination-prone
  sub-threshold matches became `no_match`) while the 88-title taxonomy
  expansion rescued 17,793 rows. All 818,034 rows now carry
  `title_classified_by = hybrid:paraphrase-multilingual-MiniLM-L12-v2:v2`,
  0 NULL statuses, 0 hallucinated-title rows.
- **Deduplication:** 5,102 rows (0.6%) carry a cross-source `is_duplicate_of`
  flag and remain in the Parquet rows; natural-key duplicate groups are 0;
  9,858 `(source, source_job_id)` groups span multiple `posting_date` values.
- **Near-duplicates:** MinHash/LSH near-duplicate detection is deferred;
  `core.jobs.minhash_signature` is unpopulated, so near-copies that differ by
  small wording edits or reuse a multi-location template remain unflagged.
  On the live 2026-12-23 database (separate from the published-snapshot counts
  above: 800,321 jobs, 37,073 flagged, 763,248 unflagged), 52 labeled MinHash
  candidate pairs gave 5/24 duplicate precision same-source and 15/18 at
  similarity ≥0.9 cross-source — not enough to auto-flag. See
  `../P1.5_NEAR_DUP_EVALUATION_2026-12-23.md`.
- **HF viewer copy (refreshed P2.5):** `data/train-0000*-of-00005.parquet`
  (5 files, 890,697 rows, ~1.44 GB, zstd) is rebuilt from the database of
  record and uploaded together with the dataset card, so the HF viewer's
  `default/train` split matches the local DB and the shard snapshot exactly
  (`scripts/export_consolidated_parquet.py`).

The full limitation list is in [`docs/DATASET_CARD.md`](docs/DATASET_CARD.md).

## Layout

```
job-market-intel/
├── src/job_market_intel/     # installable package
│   ├── common/               # config, logging, HTTP, retry
│   ├── db/                   # engine/session/transaction/repositories
│   ├── scrapers/<source>/    # 93 bespoke packages + 3 generic engines
│   ├── cleaning/             # per-source cleaners + shared text utils
│   ├── validation/           # per-source validators
│   ├── normalization/        # entity resolution + extraction
│   ├── corpus/               # Parquet shard export to Hugging Face
│   ├── scheduler/            # APScheduler orchestration
│   └── analytics/ api/ dashboard/ ml/ xai/  # scaffolding; roadmap Phases 3–4
├── tests/                    # 235 files, 4,055 test functions
├── scripts/                  # 98 source runners (213 Python scripts total)
├── seed/                     # reference-data seeders (`python -m seed.run_all`)
├── migrations/               # 17 schema migration SQL files
├── analysis/                 # step30 EDA, step31 Streamlit dashboard
├── diagnostics/              # read-only scoping queries (gitignored)
├── reports/                  # generated coverage/metrics snapshots
├── docs/                     # interface guide, dataset card, CI/DB runbook
└── config/sources.json       # THE source registry — CI builds its matrix from this
```

## Setup

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv venv
uv sync --extra dev --extra test
cp .env.example .env          # then fill in DATABASE_URL, REED_API_KEY, HF token
uv run python scripts/verify_env.py
```

PostgreSQL **18+** must be running with the schema applied
(`../SQL_Code/job_market_intelligence_schema.sql`) or the migration chain, and
reference data seeded (`python -m seed.run_all`). The identity-on-partitioned-
table feature in `core.jobs` requires 17+, but CI and the laptop use 18.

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

`verify_local_hf_parity.py` compares the full snapshot; CI shards published
after an export legitimately show as pending until the next nightly merge.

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

`tests/README.md` has the long form. `scripts/check_sources_registry.py`
catches the classic failure — built, seeded, working locally, but on no cron.

## Secrets

Never commit `.env` or credentials. Needed at runtime: `DATABASE_URL`,
`REED_API_KEY`, `INDEED_PROXY_*`, and a Hugging Face **write** token — supply it
via `HF_TOKEN` in CI, or `CORPUS_HF_TOKEN` / `CORPUS_HF_TOKEN_FILE` locally.

> **Rotating the HF token requires four coordinated updates**: the local
> `Hugging_Face_token.txt`, the `HF_TOKEN` GitHub secret, the Kaggle creds
> dataset, and any local `.env`. Miss the GitHub one and every workflow 401s
> while still reporting success, because the shard exporter is deliberately
> fail-open. Rotate them all, then verify with a real run.

## Roadmap

The data layer is operational. Production serving/model layers are not yet
built (Phases 3–4 of the roadmap):

- **API** (FastAPI read layer over the warehouse) — scaffolding only.
- **Forecasting / ML** (`ml/`) — scaffolding only.
- **Explainability reporting** (`xai/`) — scaffolding only.
- **Normalization depth** — skills 56.0%, salary USD 13.5%, real employer 79.8%
  are the honest ceilings of the current extractors/rates, not missing runs.
  The dataset card lists each limitation.
- **Source coverage** — **11,119 registry entries (10,858 enabled)**; **11,074
  boards have rows** (11,016 registry entries + 58 legacy DB-only codes). **103
  registry entries have no rows yet**; **261 registry entries are disabled**.
  `ref.sources` has 11,267 entries (11,126 active); 193 DB sources have zero
  rows (111 active). Site configs under
  `scrapers/html_scraper/sites/` (10,994) and `scrapers/browser_scraper/sites/`
  (35) are the current target list; `docs/source_registration_list.md` and
  `docs/backlog_disposition_2026-11-12.md` carry the measured per-site reasons.
- **Quality gate** — `quality.yml` runs ruff, mypy, pytest and the
  env-consistency test on push/PR, the `export_state_invariant` job runs the
  export→verify→restore round-trip smoke test (P2.6), and a dedicated
  `coverage` job gates analytics/dashboard/API coverage ≥ 50% with per-package
  targets (P3.8). The HF corpus watchdog runs inline immediately after every
  scheduled HTML export and as a scheduled 10:17 UTC daily fallback; the full
  nightly sync itself runs on the laptop.

**Recent activity.** As of 2026-12-28/29 the registry holds 11,119 entries
(10,858 enabled) and the corpus holds **904,669 rows** across 11,074 boards.
The 2026-12-28 P2.5 viewer refresh was followed by the P2.7 end-to-end cycle
(2026-12-28/29): pull rc 0, merge rc 0 (10,276 unmerged CI shards folded,
13,972 new rows), enrich/classify applied, and an incremental export that
re-grounded 10,145 snapshot shards, pruned 15,384 superseded files, and
verified HF mirrors **904,669** local rows (`sum(last_rows)` 904,669; all
11,074 `last_path`s exist). That cycle also fixed the merge's P1.7 salary
outlier flagging (58 previously-failing over-$1M shards now merge cleanly).
The 2026-12-22/23 cycle (61,525 CI shards folded, 811,632 rows) remains the
historical baseline; the system-map /runbook HTML in the parent folder is a
**historical snapshot**; `reports/current_metrics.md` is the live source of
truth.

## Verification (2026-12-28)

Verified on **2026-12-28** (local database query + `publish_metrics.py` at
`2026-12-28T19:46:44Z`; HF API snapshot taken after the P2.7 end-to-end cycle)
with:

```bash
uv run python scripts/publish_metrics.py --output reports/current_metrics.md
# SQL against local Postgres: core.jobs, core.job_descriptions, ref.sources,
# ref.locations/ref.countries, salary.job_salaries, public.ci_merged_shards,
# information_schema/pg_class for schema/partition counts
uv run python scripts/export_corpus_to_hf.py --incremental   # re-grounds shards/ledger to local
uv run python scripts/verify_hf_corpus.py    # P2.7 watchdog run — 9/9 checks passed
```

Local DB of record: **904,669 jobs / 11,074 boards**, jobs == descriptions
(no missing descriptions, 0 unclassified). After the P2.7 cycle the HF repo
holds exactly **11,074 `part-0.parquet` snapshot shards (3,328,656,502
bytes)** mirroring 904,669 rows; `_export_state.json` has 11,074 entries with
`last_rows` sum **904,669 == local count**; 15,384 superseded shard files were
pruned with the post-delete invariant re-verified. The viewer copy
`data/train-*.parquet` (890,697 rows — rebuilt on demand by
`export_consolidated_parquet.py`) and the `default` config/`dataset_info` are
current as of the P2.5 refresh. Counts are live and drift as CI publishes and
the nightly sync folds.

## License

Code is **MIT** (see [`LICENSE`](LICENSE)); the published dataset is
**CC-BY-4.0** (see [`docs/DATA_LICENSE.md`](docs/DATA_LICENSE.md)). The
Hugging Face dataset card repeats the data license and the limitations above.
The repository was previously marked “Proprietary” while being public; that
contradiction is resolved here.
