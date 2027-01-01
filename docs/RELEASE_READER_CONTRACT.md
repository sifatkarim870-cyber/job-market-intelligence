# Release Reader Contract & Dumps Policy (Phase 3.5)

Applies to the published Hugging Face dataset
`Shifat2110724169/job-market-intel-corpus`. This is the **contract a consumer
(reader, researcher, restorer) relies on**, and the **policy for the `dumps/`
tree**. It replaces the ambiguous "glob everything under `shards/`" habit.

Dates and figures below reflect the 2027-01-01 verification snapshot; the live
release may have advanced. When in doubt, read `release_manifest.json` and
`current_release.json` on the dataset and follow **this** contract, not older
README prose.

---

## 1. What a "release" is

- **`release_manifest.json`** — one authoritative JSON document built by
  `scripts/publish_release_manifest.py`. It names:
  - `rows` and `canonical_rows` (the corpus total from the local DB of
    record — **this is the number to trust**, not the shard file count),
  - `schema_version` (number of migration files the snapshot was built
    against),
  - `shards[]` with per-file `kind` (`full` = complete `part-0.parquet` per
    source, `increment` = CI delta) and `referenced` flags,
  - `sources{}` (the `_export_state.json` ledger copy),
  - `referenced_files` / `unreferenced_files`,
  - a machine-readable `reader_contract`.
- **`current_release.json`** — a minimal pointer naming the active snapshot
  and its authoritative file lists (`full_parts`, `increment_parts`). Pin to
  this for reproducibility.

## 2. The import rule (never glob `shards/**/*`)

To reconstruct the corpus for the release pointed at by
`current_release.json`:

1. Read `current_release.json`; note `rows`, `full_parts`, `increment_parts`.
2. **Import every file in `full_parts`** (each is a complete per-source
   snapshot) into an in-memory row set keyed by
   `(source, source_job_id, posting_date)`.
3. **Apply `increment_parts` in file order on top** — an increment replaces
   or adds rows for its `(source, source_job_id, posting_date)` key; do a
   last-write-wins merge.
4. Assert the resulting distinct-key count ≈ `current_release.json.rows`
   (minus rows legitimately flagged `is_duplicate_of`; canonical count is
   `canonical_rows`).

**Why:** the `shards/` tree also contains *superseded* full snapshots and
obsolete increments. Globbing it double-counts overlays. Only the
manifest-referenced files describe the release; `_export_state.json.last_rows`
is the row count of a single `last_path` shard, **never** a corpus total.

## 3. The `dumps/` policy

| File | Verified size (audit 2026-12-31) | What it is | Fit for restore |
|---|---|---|---|
| `dumps/corpus_full.dump` + `.sha256` | ~2.99 MB | `pg_dump` of the **CI ephemeral** Postgres (schema + reference + that run's rows) | **No** — not the laptop corpus |
| `dumps/local_full.dump` | ~39 MB (2026-10-11) | Stale `pg_dump` of the laptop corpus | **No** — months out of date |
| `dumps/neon_full.dump` + `.sha256` | ~71 MB (2026-10-11) | Stale hosted snapshot | **No** — months out of date |

Policy:
- The **laptop database of record is the authoritative corpus**, not any
  `dumps/` file. For restore use the nightly `pg_dump -Fc` workflow from
  Phase 0/6 (`DataBase/backups/…`), verified by a restore drill.
- `dumps/` on HF is a **transport/artifact tree**: `corpus_full.dump` is an
  ephemeral CI artifact and should be treated as disposable; the stale
  `local_full.dump` / `neon_full.dump` are legacy snapshots retained for
  history, **not** current backups.
- New full local dumps belong to the automated backup path (Phase 6), not
  `dumps/`.

## 4. Checksums and verification

- The manifest records file sizes; a full checksum pass (SHA-256 per shard)
  is part of Phase 3.6 release hardening. Until then, verify a release with:
  - `uv run python scripts/publish_release_manifest.py --pointer` (rebuild
    the manifest/pointer from the live Hub + local DB), then
  - `uv run python scripts/verify_local_hf_parity.py --manifest
    reports/release_manifest_<date>.json` for a manifest-driven parity pass
    (note: a full pass reads ~11k shards and takes >10 minutes — run it
    as a scheduled job, see Phase 6).

## 5. Research citation

When citing a fixed snapshot of the corpus, record:
- the `snapshot_id` from `current_release.json`,
- the `rows` / `canonical_rows` totals,
- `schema_version`,
- the dataset repo + commit/tag (Phase 3.6).

See `docs/DATASET_CARD.md` and `docs/License and citation` for the persistent
citation block.