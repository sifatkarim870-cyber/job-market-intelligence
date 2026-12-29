# Scheduler architecture and ownership (P5.4)

**Decision date:** 2026-12-30 · **Status:** Approved · **Decision record**
at the end.

## The system uses two schedulers by design — not three

Scraping happens in the cloud where bandwidth and a throwaway Postgres live;
the corpus sync runs on the laptop where the system-of-record database lives.
Splitting scheduling along that line means each job has exactly **one**
owner and never a duplicate:

| Scheduler | Runs where | Owns |
|---|---|---|
| **GitHub Actions** (cron) | CI runners (ephemeral container each run) | All scraping + corpus/dump/watchdog jobs |
| **Windows Task Scheduler** | The laptop (`SIFAT`) | Local pull → merge → enrich → export, dump publication |
| ~~`scheduler/service.py`~~ | ~~Laptop process~~ | **Retired (P5.4)** — see below |

## Inventory of every scheduled job

### GitHub Actions (`.github/workflows/*.yml`)

| Workflow | Schedule (UTC) | Owns | Status |
|---|---|---|---|
| `scrape_api` | `7 */6 * * *` (every 6 h) | 48 enabled API sources (incl. **remoteok**, reed) | Active |
| `scrape_html` | `23 */12 * * *` (every 12 h) | ~10,789 enabled HTML sources | Active |
| `scrape_browser` | `41 5 * * *` (daily 05:41) | 21 enabled browser sources | Active |
| `scraper_canary` | `15 3 * * 0` (weekly Sun 03:15) | Scraper health canary | Active |
| `corpus_dump` | `10 4 * * *` (daily 04:10) | `pg_dump` archives + sha256 to HF | Active |
| `corpus_watchdog` | `17 10 * * *` (daily 10:17) | Remote HF corpus consistency (6 checks) | Active |
| `quality` | push (no cron) | ruff/format/mypy/pytest/coverage/export-state gate | Triggered on push |

### Windows Task Scheduler (laptop), managed by `scripts/register_backup_task.ps1`

| Task | Schedule (local) | Owns | Status |
|---|---|---|---|
| `JMI Corpus Sync (daily)` | Daily 03:20 | `run_corpus_sync.cmd`: pull → merge → enrich → classify → skill demand → job_facts → **incremental** export → HF churn monitor | Active (P2.1/P3.4/P3.5/P5.2/P5.3) |
| `JMI Corpus Sync (weekly full)` | Weekly Sun 04:20 | Same wrapper with `full` → **`--full`** authoritative snapshot | Active (P5.3) |
| HKCU `Run` `JMI Corpus Sync` | Every logon | Catch-up: same wrapper, bounded by `--max-age-hours 20` | Active |
| `JMI Kaggle Translation Watchdog (daily)` | (formerly 15:20) | Kaggle overlay watchdog | **Disabled** (superseded by in-sync `apply_translations.py --strict`) |
| `JMI Kaggle Retranslate Drain` / `JMI_KaggleRetranslate` | (formerly 03:50 / 15:35) | Retranslate drain | **Disabled** (superseded) |

The three disabled tasks exist only to keep a historical record; re-enabling
them would duplicate what the daily wrapper already does inside
`run_corpus_sync.cmd` (translation + classification overlays are applied
there).

## The legacy in-repo scheduler is retired (P5.4)

`src/job_market_intel/scheduler/service.py` (`run_scheduler.py`) is an
APScheduler process that registers exactly two jobs:

1. `remoteok_pipeline` — every 12 h by default, run locally.
2. `indeed_pipeline` — every 12 h, Indeed.

**Decision: retire it — do not start, do not extend.** It is a duplicate
owner:

- **remoteok** is now an enabled **API-group** source scraped by CI
  `scrape_api` every 6 h (`config/sources.json`: `remoteok → group=api,
  enabled=true`). A local APScheduler run would scrape it a second time —
  the exact duplicate-owner case this step is about.
- **indeed** is `enabled=false` in `config/sources.json` and deliberately
  not scheduled anywhere (browser-group, disabled).
- Its own log records no scheduled sessions since **2026-11-29**; nothing in
  Task Scheduler or the wrapper starts it, so the current live system is
  already the two-scheduler split. This doc makes that explicit and pins it
  with a guard test.

The module and its tests stay in the tree (they document the historical
design and its settings semantics), but `run_scheduler.py` and
`service.py` now carry a `Superseded` header pointing here. **If a
pipeline ever needs laptop-side scheduling again, cupdate the CI workflow
**If a pipeline ever needs laptop-side scheduling again, update the CI
workflow first — the split is the design, not a temporary state.**

## Ownership summary (who owns what)

- **Scraping (all sources):** GitHub Actions (`scrape_api` / `scrape_html` /
  `scrape_browser`). Single owner per source, matched by the P5.1 registry
  reconciliation (`config/sources.json` group + enabled state drives CI).
- **HF transport / dumps / watchdog:** GitHub Actions (`corpus_dump`,
  `corpus_watchdog`, the P2.6 post-export watchdog inside `scrape_html`).
- **Local database-of-record updates:** Windows Task Scheduler on the
  laptop — one wrapper, three triggers (daily / weekly full / logon
  catch-up), `--max-age-hours 20` makes the triggers mutually exclusive per
  run.
- **Kaggle overlays:** applied inside the nightly wrapper
  (`apply_translations.py --strict`, `apply_classifications.py --strict`);
  the old standalone Kaggle tasks are disabled.

## Verification

- Workflow/task inventory above cross-checks `schtasks /query` (laptop) and
  `.github/workflows/*.yml` cron lines.
- Guard test `tests/unit/scripts/test_scheduler_architecture.py` asserts the
  doc records every active workflow + task, the retired status of
  `service.py`, and the remoteok/indeed ownership facts from
  `config/sources.json` — so a future edit cannot silently drop or duplicate
  a scheduler without a test failure.