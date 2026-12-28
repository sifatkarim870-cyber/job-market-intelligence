# Salary Prediction Model Card

_Model card for the salary benchmark run on the P3.1-fixed dataset (2026-12-29).
Artifacts regenerate with `uv run python scripts/run_ml_benchmark.py`; the
human-readable numbers below are the tracked record._

## Summary

- **Task:** predict a posting's annual salary midpoint (`annual_mid_usd`) from
  its title, country, remote/employment/experience attributes, experience
  years, managerial flag, and skills.
- **Target:** `log1p(annual_mid_usd)` (predictions clipped to `[0, ~$3.3M]`
  before expm1).
- **Models:** DummyMedian baseline, Ridge (L2) linear model, and a histogram
  gradient-boosted tree (HGBRT).
- **Split:** chronological (date-anchored) train/val/test with no same-date
  straddle.

## Dataset (sample definition — P3.1)

- Source: local `core.jobs` ⋈ `salary.job_salaries` (single salary row per job).
- Filters: no `is_duplicate_of`; `title_classification_status <> 'excluded_non_job'`;
  `posting_date >= 2024-01-01`; `salary_disclosed = true`;
  `normalized_annual_min_usd IS NOT NULL`; **both** normalized USD bounds within
  `[1,000, 1,000,000]`; `NOT is_salary_outlier`.
- Sample: the **most recent** 25,000 postings (matching `limit=25000`),
  which on 2026-12-29 spanned `2026-12-09 … 2027-02-01` across 69 countries.
- Split sizes: train 15,556 / val 4,439 / test 5,005.

## Metrics (test split)

| model | val MAE ($) | test MAE ($) | test RMSE ($) | test R² (log) |
|---|---:|---:|---:|---:|
| dummy_median | 31,390 | 19,517 | 38,189 | -0.009 |
| ridge_l2 | 16,777 | 11,346 | 22,670 | 0.597 |
| hist_gbrt | **16,349** | **11,285** | **22,660** | 0.587 |

Best (by val MAE): **hist_gbrt** with **test MAE $11,285 / RMSE $22,660 / R² 0.587**.

### vs baseline (2026-12-20, unfixed loader)

| model | test MAE ($) | test RMSE ($) |
|---|---:|---:|
| ridge_l2 (old) | 53,341 | 1,679,287 |
| dummy (old) | 68,547 | — |
| ridge_l2 (P3.1 fixed) | **11,346** | **22,670** |

The fixed loader (both-USD-bound filters + most-recent sample) removed the
unbounded-max outliers, which collapsed RMSE from $1.7M to ~$23k and more than
quadrupled linear-model accuracy.

## Determinism

- `random_state=42`, deterministic split/features; three consecutive
  `run_ml_benchmark.py` runs produced byte-identical
  `reports/ml_artifacts/salary_benchmark.json` (sha256
  `39E008DE815339ACD4CAAB3FFE12C96C3662D870909A04DE409A3BE58B4C9551` on runs
  2 and 3).

## Known limitations

- **Skew / heavy tails:** even bounded to $1M, salary is heavily right-skewed
  (R² measured on log target); the model is strongest for mid-range salaries.
- **No explicit geo granularity:** only country code; intra-country regional
  pay variation is not modeled.
- **No employer/industry features:** company identity and industry are not
  inputs, so firm-specific pay premia are invisible.
- **Selection bias:** only *disclosed* salaries (18.2% of rows) reach the
  dataset; non-disclosing boards tilt the sample.
- **Time drift:** trained on a recent window; older posting years are out of
  sample, and the model is not a forecasting tool.
- **Categorical cold-start:** unseen titles/countries/skills during scoring
  fall back to the transformer's OOV handling.

## Files

- `scripts/run_ml_benchmark.py` — entry point.
- `src/job_market_intel/ml/{datasets,salary_model,features}.py` — code.
- `reports/ml_artifacts/` — regenerable `salary_benchmark.json` + `salary_model.joblib` (gitignored).
- `reports/salary_benchmark_2026-12-29.json` — tracked record of this run.