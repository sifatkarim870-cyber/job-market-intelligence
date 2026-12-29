# Source registry reconciliation (P5.1)

- As of: 2026-12-30
- thresholds: dormant days 30, config-only max days 90

## Counts by bucket
| bucket | count |
|---|---:|
| active | 10858 |
| db_no_rows | 92 |
| db_only | 58 |
| disabled_but_active | 158 |
| disabled_zero_row | 103 |

## Discrepancies
| item | value |
|---|---:|
| html config entries | 11033 |
| html site JSON files | 10994 |
| html missing site JSON | 39 (`acbar_jobs, alfred, angola_emprego, apna, builtin, burzarada_hr, careerjunction, careers24`...) |
| disabled but active | 158 |
| db-only codes | 58 |

## Archive candidates (review only; nothing was deleted)
- **dormant_enabled** (0): 
- **config_only** (0): 
- **db_only** (58): 2020companies_external_careers_careers, academy_careers_careers, acehardware_arg_external_careers, adventisthealthcare_adventisthealthcarecareers_careers, amat_external_careers, amgen_careers_careers, analogdevices_external_careers, arrow_ac_careers, asmglobal_careers_careers, avisbudget_abg_careers_careers, bah_bah_jobs_careers, barrywehmiller_bwcareers_careers …
- **disabled_but_active** (158): 1111_tw, absolventa, acurussolutions_careers, andolini_s_llc_careers, arhs_careers, bayt_com_jo, bayt_com_qa, blokchaintalentllc_careers, brantfordpoliceservice_careers, cgsfederal_careers, cleerlyhealth_careers, clevr_careers …
