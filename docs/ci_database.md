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
3. only if the merge succeeded, rebuilds the full HF snapshot from local with
   `scripts/export_corpus_to_hf.py`.

The merge-before-export order is load-bearing. The full export deletes shards
it did not just write, so exporting after a failed merge would destroy the CI
rows the merge was supposed to fold in.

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