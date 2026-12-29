# Research-readiness statement (P4.6)

**Approved:** 2026-12-29, following the P4.5 end-to-end verification sign-off.

## What this release is

The Job Market Intelligence Corpus v2026-12-29 is a multi-source,
entity-resolved, time-varying dataset of 904,669 job postings across 11,074
boards, published as Parquet (Hugging Face), `pg_dump` archives, and a viewer
split. This statement records that the **data layer is research-ready v1**:
reproducible, documented, licensed, and with its limitations stated.

## Docs match the verified state

- `README.md` and the Hugging Face dataset card reflect the verified snapshot
  (904,669 rows / 11,074 boards, pipeline numbers, verification date
  2026-12-28) — refreshed during P2.5/P2.7; `reports/current_metrics.md` is the
  live, regenerable source of truth.
- `docs/RESTORE.md` matches the current dump/shard/database-of-record state.
- `docs/DATASET_CARD.md` and the card list coverage, limitations, and the
  viewer copy semantics.
- `docs/final_verification.md` (P4.5) records the checklist audit and workflow
  sign-off.

## Limitations reviewed (documented where they apply)

- **Coverage:** skills 49.5%, salary USD 18.0%, English description 29.7%,
  location 99.0% — all ceilings, stated in the card/metrics.
- **Skill taxonomy:** curated `ref.skills` (not ESCO); precision 0.972 on the
  validation sample; preferred/required split not derivable (P3.6 decision).
- **Salary model:** bounded to $1M; skew/selection/drift limitations in
  `docs/salary_model_card.md`.
- **Cross-country comparison:** 40.5% of rows lack a resolved country; do not
  compare countries without weighting (P1.9/P-series known limitation).
- **Dedup:** cross-source `is_duplicate_of` flags only; near-duplicates not
  flagged (P1.5 deferral).
- **Time:** snapshot semantics; future-dated publisher postings exist to
  2027-02-01.

## License and citation

- **Code:** MIT (`LICENSE`).
- **Data:** CC-BY-4.0 (`docs/DATA_LICENSE.md`, repeated in the HF card).
- **Citation:** Job Market Intelligence Corpus, Md. Shifat Karim, 2026,
  https://huggingface.co/datasets/Shifat2110724169/job-market-intel-corpus
  (version the dataset by snapshot date when citing).

## Readiness statements

- **Reproducible:** schema migrations + `state/` seed + `pg_dump` + shard
  P2.x invariants; generation steps in the docs.
- **Reusable:** permissive dual license; stable unique identity
  (`(source_id, source_job_id)`), partitions by `posting_date`.
- **Caveated:** the explicit limitation list above is the contract; users
  must filter (`posting_date_source='source'`, resolved country) for
  time-series/country work.

This dataset is **ready for v1 research use** (descriptive/regional/ML
experiments) with the documented caveats; it is not yet a forecasting or
production-serving product (Phase 3/4 roadmap).