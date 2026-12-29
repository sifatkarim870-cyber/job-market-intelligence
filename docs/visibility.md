# Repository visibility and secret handling (P4.4)

**Status:** Recorded 2026-12-29.

## Visibility decision

The repository (and the Hugging Face dataset) are **public**. Everything that
makes the corpus reproducible or auditable is intentionally shared; nothing
that authenticates is.

## How secrets are handled

- **No credentials in tracked code.** The database DSN is resolved from
  environment (`DATABASE_URL` / `LOCAL_DATABASE_URL`); the bare fallback in
  `db/target.py` carries no password. The Hugging Face token comes from
  `HF_TOKEN` / `CORPUS_HF_TOKEN` / `CORPUS_HF_TOKEN_FILE` (environment), never
  from an absolute path literal in source.
- **Ephemeral CI container credentials are exempt.** Workflows start a
  throwaway `postgres:postgres` service container; those credentials exist only
  inside the runner and are discarded with the job. They are not production
  secrets and are the standard GitHub Actions pattern.
- **Regression guard.** `tests/unit/test_no_embedded_secrets.py` asserts that
  `src/` and the migrated pipeline scripts contain no inline credentials or
  absolute token paths, and that the legacy allow-list exactly matches the
  current offenders -- so adding a new secret-bearing file fails CI.
- **Legacy accepted risk (tracked).** One-off maintenance scripts predating
  the migration (audit/backfill/check/clean/dedup/repair/reresolve and a few
  export helpers) still carry local `app_user:changeme` defaults or a local
  token-file path; they are enumerated in the guard as accepted residual risk
  and are slated for rework/archive in a hygiene pass (they are never reached
  by a GitHub runner).
- **Redaction of report artifacts.** Logs and reports strip credentials via
  `db.target.describe()` (host/db only) before anything is written to CI or
  the Hub.

## Where the values live (not in this repository)

| value | location |
|---|---|
| local `DATABASE_URL` | environment (user env on the laptop; CI workflows) |
| `CORPUS_HF_TOKEN_FILE` / `HF_TOKEN` | environment (secrets in CI) |

If a copy of this repo is cloned and run, it must provide those environment
values; there is no secret that falls back to a working credential from
checked-in code.