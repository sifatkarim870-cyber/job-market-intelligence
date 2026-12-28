# Restoring the database

_Verified on 2026-12-28 (local Postgres + Hugging Face API). See [Verification](#verification-2026-12-28)._

```bash
# Download the CI database dump (and, if present, its digest)
huggingface-cli download Shifat2110724169/job-market-intel-corpus \
    dumps/corpus_full.dump --repo-type dataset --local-dir .
huggingface-cli download Shifat2110724169/job-market-intel-corpus \
    dumps/corpus_full.dump.sha256 --repo-type dataset --local-dir .

# Verify first - corpus_full and neon_full have .sha256 siblings; local_full does not
sha256sum -c corpus_full.dump.sha256          # on Linux/macOS
# certutil -hashfile corpus_full.dump SHA256   # on Windows

# Where to put it back
createdb -h localhost -U postgres job_market_intelligence
pg_restore -h localhost -U postgres -d job_market_intelligence \
           --no-owner --no-privileges -j 4 corpus_full.dump
```

A private repo needs a token (`HF_TOKEN` / `--token`).

## What is in `dumps/`

| file | bytes | what it is |
|---|---:|---|
| `corpus_full.dump` (+ `.sha256`) | 2,991,903 | compressed `pg_dump` of the **CI ephemeral PostgreSQL database** seeded from the HF `state/` snapshot: schema, reference tables and any rows exported in that run. It is **not** a copy of the laptop's 890,697-row database. |
| `local_full.dump` (no digest) | 39,020,228 | an older full dump of the laptop's own database (file dated 2026-10-11); not current. |
| `neon_full.dump` (+ `.sha256`) | 71,244,673 | a historical full dump taken while the pipeline still wrote to Neon. Kept for restoring pre-2026-10-11 state only; nothing publishes to it any more. |

The laptop database of record is not directly reachable from CI, so CI cannot
produce a fresh `local_full.dump`. To refresh it, run `pg_dump -Fc` locally and
upload it deliberately; `sync_corpus_from_hf.py` only downloads dumps from HF.

### Local pre-write backups (`DataBase/corpus_backup/`)

Before each live schema/data remediation a full laptop dump is taken and
verified (`pg_restore -l` + SHA-256) so writes can be rolled back:

| file | bytes | SHA-256 |
|---|---:|---|
| `pre_p111_bridges_2026-12-25.dump` | 2,468,012,995 | `98638AFFEB47E6E92673C3F26376AF5E10FCE7AE128B36A9B66D4E000AAD831B` |
| `pre_p112_sparse_backfill_2026-12-26.dump` | 2,487,827,487 | `5BDD36820B5B4402006D85638BF552EB9D8E09B3EEE760021E261EE9A59202C8` |

## Why both a Parquet corpus and a dump

The shards are the **queryable** copy: one flat, analysis-ready row per posting
with every `ref.*` label already resolved. On 2026-12-28 the HF repo held
**23,817 `shards/` parquet files (4,376,809,199 bytes)** — 8,140 fresh
`part-0.parquet` snapshot shards written by the P2.5 incremental export plus
retained CI shards — mirroring the laptop's **890,697-row** database (plus 10
unmerged CI rows kept by the delete guard). The Hugging Face viewer split
(`data/train-*.parquet`) is a separate 5-file consolidated copy of the same
890,697 rows. The compressed dumps are much smaller, but need PostgreSQL to
query. Neither format substitutes for the other: if you only need to query
postings, the shards answer questions directly; if you need to rebuild a
relational database, or the tables that have no flat equivalent, you need a
dump.

Tables that exist only in the dumps (local row counts, 2026-12-28; FX row populated 2026-12-24):

| table | rows (local) | what it holds |
|---|---:|---|
| `core.jobs` | 890,697 | the job postings table of record (11,074 boards with data) |
| `core.job_descriptions` | 890,697 | one scrubbed description row per job |
| `salary.job_salaries` | 887,128 | every salary record (the shard keeps only the latest); P1.7 adds `is_salary_outlier boolean` + `salary_outlier_reason text` with CHECK constraints enforcing the $1M flag rule |
| `salary.salary_history` | 107,784 | salary changes over time |
| `salary.currency_exchange_rates` | 106,661 | dated FX rates to USD (`rate_to_usd numeric(28,16)` + provenance `source`; populated by `scripts/sync_fx_rates.py` for the 97 currencies used by bounded salaries (incl. BOB/PEN/PYG added in P1.7), 2010-09-16..2026-12-24; looked up carry-forward as newest `rate_date <= posting_date`) |
| `bridge.job_skills` | 2,129,196 | normalised job-to-skill mapping |
| `bridge.job_benefits` | 152,821 | job-to-benefit mapping derived from `core.jobs.benefits_normalized` (P1.11, 2026-12-25) |
| `bridge.job_categories_map` | 227,988 | job-to-category primary mapping (`is_primary = true`, one link per categorised job; P1.11, 2026-12-25) |
| `audit.job_field_changes` | 887 | field-level change history |
| `audit.job_status_history` | 107,710 | status-change history |
| `ops.scraping_sessions` | 7,028 | scrape run audit trail |
| `ops.scraper_logs` | 0 | per-request log rows |
| `*_job_salary_id_seq` etc. | — | sequences, so identity counters come back correct |

`bridge.job_languages` and `bridge.company_industries` were retired and
dropped by P1.11 (2026-12-25): no language-requirement/proficiency data or
industry source exists to populate them. The `ref.languages` (35 rows) and
`ref.industries` (0 rows) lookup tables remain.

## Freshness

`corpus_dump.yml` runs daily at **04:10 UTC**: it seeds a throwaway PostgreSQL 18
container from the HF `state/` snapshot, exports any pending shards, runs
`pg_dump -Fc -Z6` and uploads `dumps/corpus_full.dump` + `.sha256`. Because the
seed contains reference data and any rows exported in that run, expect
`corpus_full.dump` to be small and not to contain the laptop's full job history.

Hugging Face keeps previous versions, so yesterday's dump is still restorable.
`local_full.dump` and `neon_full.dump` are historical artifacts (both dated
2026-10-11 in the local backup copy); neither is refreshed by the nightly sync.

## The database of record is the laptop

Since 2026-10-11 CI does **not** write to any hosted database. Every scrape runs
in a throwaway PostgreSQL container and publishes Parquet shards. The laptop's
own PostgreSQL is the system of record; the shards and dumps are transports.

Two consequences worth knowing before you rely on this:

- **Nothing restores the laptop for you.** If that machine stops running its
  nightly sync, HF drifts ahead; the CI Corpus watchdog (10:17 UTC daily) reports
  the ledger gaps, and the laptop's Task Scheduler runs `run_corpus_sync.cmd` at
  03:20 local.
- **The nightly dump is a safety net, not the primary store.** It exists so a
  lost database can be rebuilt, not so the pipeline depends on it.

## Verification (2026-12-28)

- File sizes and HF listing: Hugging Face API (`HfApi.dataset_info(...,
  files_metadata=True)`) on 2026-12-28 after the P2.5 export + viewer rebuild:
  23,817 `shards/` parquet files (4,376,809,199 bytes) = 8,140 fresh snapshot
  shards written that run plus retained CI shards; `data/train-*.parquet`
  5 files / 1,537,484,662 bytes (890,697 rows) for the viewer default split;
  `_export_state.json` 11,074 entries (`last_rows` sum 890,707 = 890,697
  mirrored + 10 unmerged CI rows kept).
- Dump sizes: HF file metadata for `dumps/*` (corpus_full.dump 2,991,903 +
  sha; local_full 39,020,228; neon 71,244,673 + sha) and the mirrored local
  `corpus_backup/dumps/`.
- Table row counts: SQL `SELECT count(*)` against the local PostgreSQL database
  (`core`, `salary`, `bridge`, `audit`, `ops` schemas) — see the table above.
- Digest status / shard health: `scripts/verify_hf_corpus.py` (P2.5 watchdog
  run): **9/9 checks passed** — shard schema 23,817 shards / 1,252,699 rows
  (footer-only), export state last_rows 890,707 across 11,074 entries, `pg_dump
  sha256 verifies: 2 verified, 1 without a digest, 0 broken`; `RESULT: corpus
  self-consistent`.
