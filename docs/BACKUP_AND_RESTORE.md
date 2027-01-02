# Backup & Restore (Phase 6.2)

## Automated backups

`scripts/backup_database.py` creates a full custom-format dump daily (via
`scripts/run_all.cmd` or the scheduled task):

- `pg_dump -Fc --no-owner` as **postgres** (`PGUSER`, `PGHOST=127.0.0.1`,
  `PGDATABASE=job_market_intelligence` overridable via PG* env; a password,
  if required, flows through `PGPASSWORD` — never printed, never written to
  a file). The app's restricted role cannot dump every sequence
  (`failed to get data for sequence ... user may lack SELECT privilege`),
  so the backup role must be postgres.
- Output: `backups/jmi_<UTC date>_<HHMMSS>.dump` + `.dump.sha256`.
- `--verify`: checksum match + `pg_restore --list` (cheap archive probe).
- Retention: newest `--keep` (default 7) kept, older dumps pruned.
- `backups/` is gitignored (never commit multi-GB dumps).

Run: `python scripts/backup_database.py` (or with `--verify`).

## Monthly restore drill (REQUIRED)

At least monthly — and always after a schema migration changes a table —
prove a backup actually restores, not just that the file opens:

1. Create a scratch DB (never restore over the live one):
   ```
   psql -h 127.0.0.1 -U postgres -c "CREATE DATABASE jmi_restore_drill"
   pg_restore -h 127.0.0.1 -U postgres -d jmi_restore_drill --no-owner backups/jmi_<newest>.dump
   ```
2. Spot-check row counts vs live (the Phase-0 baseline drill used a dump of
   1,440,762,438 B with sha256 `476097c7...` and matched all table counts):
   ```
   psql -h 127.0.0.1 -U postgres -d jmi_restore_drill -c "SELECT count(*) FROM core.jobs"
   ```
   compare to live.
3. Drop the scratch DB:
   ```
   psql -h 127.0.0.1 -U postgres -c "DROP DATABASE jmi_restore_drill"
   ```
4. Record the drill (date, sizes, counts vs ~983k canonical rows) in
   `reports/baseline_<date>.json` style (see Phase 0's
   `reports/baseline_2027-01-01.json`).

The Phase-0 verified drill is the reference procedure; this is its monthly
renewal.