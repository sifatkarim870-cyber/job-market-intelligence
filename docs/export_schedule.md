# Corpus export schedule and HF churn policy (P5.3)

**Decision date:** 2026-12-30 · **Applies to:** `run_corpus_sync.cmd`,
`register_backup_task.ps1`, `scripts/monitor_hf_export.py`.

## Cadence

| Trigger | When | Export mode | Why |
|---|---|---|---|
| `JMI Corpus Sync (daily)` | Daily 03:20 (`schtasks /sc daily`) | `--incremental` | Only sources whose rows changed since their ledger watermark are rebuilt/uploaded (`export_corpus_to_hf.py --incremental`, P2.1). Unmodified sources keep their shards byte-for-byte. |
| HKCU logon run | Every logon | `--incremental` | Catch-up when the laptop was asleep/off at 03:20; `--max-age-hours 20` makes the overlap with the daily task safe. |
| `JMI Corpus Sync (weekly full)` | Weekly Sunday 04:20 (`schtasks /sc weekly /d SUN`) | `--full` | **P5.3:** the authoritative full snapshot now runs once a week instead of being the historical daily full rewrite. Re-grounds every ledger entry and surfaces any drift the incremental watermarks could mask. |

All three run the same `run_corpus_sync.cmd`; the weekly task passes `full` as
`%1`, which sets `EXPORT_MODE=--full` in the wrapper (the daily/logon runs keep
`EXPORT_MODE=--incremental`). Re-registration is idempotent:

```
powershell -File scripts/register_backup_task.ps1
```

## Why one weekly full instead of daily

- The pre-P2.1 baseline was a **daily full rewrite ~2.3 GB / 10,802 shards**.
- Incremental export already ships CI shards back daily and propagates laptop
  corrections, so a full recount is a consistency *audit*, not a delivery
  mechanism — daily fulls were pure churn.
- Measured HF commit volume in the 7 days to 2026-12-30: **2,225 commits**
  (852 shard + 857 `_export_state` + 516 dump/state/CI-bulk), i.e. ~300
  commits/day already at the incremental cadence. Weekly full keeps that
  signal-rich footprint while removing ~10k redundant shard writes/week.

## Monitoring (acceptance: "HF errors absent")

`scripts/monitor_hf_export.py` runs at the end of every wrapper invocation and
records `reports/hf_export_monitor_<date>.{json,md}`:

1. **Export-log scan** — HF error markers (`export to HF FAILED`, `Unauthorized`,
   `403`, `Permission denied`, `Status 401`, envoy timeouts) in the last `--days`
   (default 7). INFO-level `HF 429 on … (attempt n/m)` lines are counted
   separately as *retries, not failures*; timestamp millis (`.403`) and shard
   filename millis (`...T055403Z`) are excluded so there are no false positives.
2. **Commit churn** — commits in the window split into shard / `_export_state` /
   other, so the weekly-vs-daily cadence's footprint stays visible.
3. **Rate limits** — `X-RateLimit-*` headers from `whoami-v2` when the token
   exposes them (many endpoints return none; the note is recorded).

Exit code is 0 when the window is clean (or empty) and 1 when an HF error
marker was found — the wrapper folds that into the nightly `FINAL_RC` via
`MONITOR_RC`, so a genuinely failed HF publish fails the sync loudly.

## Verified state (2026-12-30)

`monitor_hf_export.py --log corpus_backup/logs/sync.log.1 --days 7`:

- HF error markers in window: **none** (RC 0).
- Commit churn: **2,225 commits** in 7 days (852 shard / 857 state / 516 other
  — dumps, `state/` files, CI bank shard bulk uploads).
- The monitor's own HF API reads did hit occasional `429` rate limits during
  development; they are internally retried (backoff) and recorded, never
  counted as corpus export errors.