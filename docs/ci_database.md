# Which database does CI write to?

**Short answer: a throwaway Postgres 18 service container, created per job and
discarded when the job ends. There is no hosted database and no database
secret.**

Every workflow declares the same service:

```yaml
services:
  postgres:
    image: postgres:18-alpine
    env:
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: postgres
      POSTGRES_DB: jmi_ci
    ports:
      - 5432:5432
```

No setup step is required: `job_market_intel.db.target.resolve_dsn()` falls
through to `CONTAINER_DSN` inside GitHub Actions, and workflows also pass that
DSN explicitly as `DATABASE_URL`.

---

## How a CI run works

1. The container starts empty.
2. `scripts/restore_state_snapshot.py --source hf` loads the `ref.*` reference
   tables from the Hugging Face dataset. `core.jobs` is deliberately not
   seeded, so the "did this run persist anything?" check is meaningful.
3. The scraper writes rows into the container.
4. `scripts/export_corpus_shards.py` publishes those rows as zstd Parquet
   shards on Hugging Face; the relational rows are also available in the daily
   `pg_dump`.
5. The job ends and the container is destroyed.

Nothing accumulates across runs, so there is no quota to exhaust and no
provider to rotate.

---

## How the rows reach the laptop

The laptop is the database of record. `scripts/run_corpus_sync.cmd`:

1. pulls the HF shards with `scripts/sync_corpus_from_hf.py`;
2. folds them into local with `scripts/merge_incoming_shards.py`;
3. only if the merge succeeded, exports with
   `scripts/export_corpus_to_hf.py --incremental` (`--full` is the fallback).

The merge-before-export order is load-bearing. The export deletes shards
it did not just write, so exporting after a failed merge would destroy the CI
rows the merge was supposed to fold in.

**Incremental export (P2.1).** `--incremental` compares each source's
`max(COALESCE(updated_at, created_at))` with the `_export_state.json`
watermark recorded when its current shard was built and re-exports only sources
whose rows changed; unmodified shards and ledger entries are untouched. The
first run after a gap without a full snapshot re-grounds stale/increment-pointed
ledger entries to fresh full `part-0` shards, then daily runs stay small. Row
parity is verified per source after every run.

**Atomic ledger and invariants (P2.2).** The export commits
`_export_state.json` atomically before deleting any superseded shard, after
`verify_state` proves every `last_path` exists, is unique and sits under its
own `source=<code>/` partition, every `last_rows` equals its Parquet shard rows,
`sum(last_rows)` equals the sum of those shard rows, the snapshot records match
the shards just written, and every shard source is in the ledger. A pre-delete
guard refuses any deletion naming a ledger path, and a post-delete repository
listing re-verifies the committed ledger so an export cannot end with a
dangling `last_path`. The quality gate job `export_state_invariant` runs the
invariant contract tests offline; the scheduled corpus watchdog re-checks the
live ledger against every shard footer.

**Rate-limit-proof pull (P2.3).** `sync_corpus_from_hf.py` enumerates the
corpus with one `HfApi.list_repo_tree` call (paginated metadata) and derives
the remote row count from each shard's Parquet footer via a single HTTP Range
GET -- no DuckDB, no per-shard HEAD, and no CSV/HF filesystem round-trips.
Footer reads run under bounded concurrency with a global request-rate cap
(default 30 req/s) and retry 429/5xx with `Retry-After`/exponential backoff.
Completed counts are appended to `corpus_backup/footer_rows.jsonl` and flushed
as they land, so an interrupted pull resumes rather than restarting its footer
pass; on a clean finish the cache is compacted to the live shard set and reused
while path+size+blob-id are unchanged. The merge half was already resumable
through `public.ci_merged_shards` (written atomically with each shard's rows);
P2.3 adds bounded retries to the Hub metadata calls (`list_repo_files`, the
ledger fetch), 5xx/transport handling to shard downloads, and a
`process_candidates` step whose failures are isolated and left unrecorded so
the next run retries exactly them.

**Ledger row semantics (P2.4).** `last_rows` always names the Parquet row count
of the file at `last_path` — *cumulative* for a `part-0.parquet` snapshot
(full local count for the source at export time) and *batch-only* for a
timestamped CI shard (the new rows that run's export wrote since the
watermark). `sum(last_rows)` is therefore the sum of rows over the
ledger-named shard files, **not** the corpus total; the corpus total is the sum
over *all* shard files (ledger snapshots plus still-unmerged CI increments).
Every invariant that inspects `last_rows` — the exporter's atomic pre-delete
`verify_state`, the watchdog's `last_rows matches shards` check, and the
merge's expected-row-count comparison — compares it against that one shard
only, and the live ledger is exact (`last_rows == shard rows` for all checked
entries as of 2026-12-28; the 20 `last_path`s outside the footer pass were
shards exported after the pass, not mismatches). The P0.12-era warning flood
(21,221 lines, every one before 2026-12-22, from comparing `last_rows` against
every shard of a source) can no longer occur — `plan()` sets `expected_rows`
only for the exact `last_path` — and `merge_incoming_shards` additionally caps
row-mismatch warning detail lines at 100 with one run summary, so even a future
bad ledger cannot flood the log (counts surfaced in `process_candidates`'
`row_mismatches`).

**Viewer refresh (P2.5).** `scripts/export_consolidated_parquet.py` rebuilds
`data/train-00000..00004-of-00005.parquet` (5 zstd files) from the database of
record and uploads them with a regenerated HF dataset card in one atomic
commit: `configs.default` -> `data/*.parquet`, `configs.taxonomy` ->
`ref/normalized_job_titles.parquet`, `configs.shards` -> `shards/*/*/*.parquet`,
plus fresh `dataset_info`. Refreshed on 2026-12-28 after an incremental export
re-grounded the ledger: `data/train` = 890,697 rows = local DB = the snapshot
mirror, so the viewer's `default/train` split is no longer the stale 380,220-row
2026-12-06 copy.

**Round-trip CI coverage and watchdog timing (P2.6).** A new offline smoke test
chains export → verify → restore on one synthetic repository
(`tests/unit/scripts/test_round_trip_smoke.py`, run in the quality gate's
`export_state_invariant` job alongside `test_export_state_invariants.py`): the
exporter's publish-time `verify_state`, the watchdog's `check_export_state` and
`check_sources_have_shards`, and the `state/` seed-snapshot completeness check
(`check_state_snapshot`) that feeds `restore_state_snapshot.py`. The HTML
scrape workflow now runs `verify_hf_corpus.py` **immediately after** its export
job commits shards to HF (same runner, read-only), so the watchdog can no
longer run before an export finishes; the scheduled 10:17 UTC job remains as an
independent daily fallback. The watchdog's footer pass was nudged to a gentler
profile (8 concurrent workers at 20 req/s, down from 16/30) so the check that
must stay green for years keeps a wider margin below the Hub rate limit.

**Analytics maintenance (P3.4/P3.5).** `run_corpus_sync.cmd` now refreshes
`analytics.skill_demand_daily` (via `populate_skill_demand_daily.py`) and the
materialized `analytics.job_facts` (via `scripts/refresh_analytics_matviews.py`,
using `CONCURRENTLY` once populated) after enrichment and before export, with
`SKILL_RC`/`MATVIEW_RC` folded into the wrapper's final exit code. Verified
2026-12-29: skill demand refreshed to its join frontier (0 duplicate keys,
`pct_of_total_postings` in [0,1]) and `job_facts` populated with 904,669 rows
(`ispopulated = true`) matching `core.jobs`.

---

## Operating notes

- **Prune after merging, never before.** A row whose shard is on HF but not
  yet merged is the only copy that exists. `scripts/prune_exported_rows.py`
  refuses to run when the merge ledger is empty for exactly that reason.
- **Seed from Hugging Face**, not from a dump of the laptop, so the schema
  always matches what CI is already proven to run against:

  ```bash
  uv run python scripts/restore_state_snapshot.py --source hf \
    --dsn 'postgresql+psycopg://postgres:postgres@localhost:5432/jmi_ci'
  ```

- **The analysis-ready copy is the shards.** The container is ephemeral; the
  Parquet corpus and the daily dump are what survive.