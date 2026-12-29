# Final regression and health report (P5.5) - 2026-12-30

Companion to `DataBase/P5.5_HEALTH_2026-12-30.md` (kept in-repo so the quality
gate sees Phase-5 final numbers).

## Gates

| Gate | Baseline | Final | Status |
|---|---:|---:|---|
| full pytest passed / skipped | 5,049 / 3 | 5,410 / 99 | exit 0 |
| integration passed / skipped | – | 114 / 3 | exit 0 |
| coverage (api/dashboard/analytics) | 63.1% | **71.7%** | no regression (gate 50%) |
| ruff check / format / mypy | clean | clean | – |

## Source health (live DB, 2026-12-30)

- `core.jobs` = `core.job_descriptions` = **904,669** rows (ledger sum)
- boards with data = **11,074**; `ref.sources` = 11,269 (11,128 active)
- `analytics.job_facts` = 904,669; `analytics.skill_demand_daily` = 325,315
- P5.1 registry: active 10,858 · disabled_but_active 158 · db_only 58 ·
  disabled_zero_row 103 · db_no_rows 92 · HTML config-vs-site-JSON gap 39
  (candidates in `reports/source_registry_archive_candidates_2026-12-30.jsonl`)

## Storage

| item | size |
|---|---:|
| main DB `job_market_intelligence` | 13 GB (16 -> 13 after P5.2 prunes) |
| core (16 job_descriptions partitions) | 12 GB |
| bridge | 442 MB |
| analytics | 66 MB |
| audit | 30 MB |
| ref | 10 MB |
| ops + system + auth | ~7 MB |
| test DB | 45 MB |

## Roadmap status

Phase 5 complete; workbook **Done 52/52** (rows 1-53), invariants intact
(max_row 53, filter `A1:S53`, 52 unique IDs, 4 validations, "Total steps:
52").