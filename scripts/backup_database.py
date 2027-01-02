"""Phase 6.2: automated Postgres backup (pg_dump -Fc) + checksum + retention.

Creates a full custom-format dump under ``backups/`` named
``jmi_<UTC date>_<HHMMSS>.dump``, writes ``<dump>.sha256``, prunes to the
newest ``--keep`` backups, and prints a summary. ``--verify`` (or
``--backup --verify``) additionally runs ``pg_restore --list`` against the
newest dump to prove the file opens (a cheap validity probe; the monthly
full RESTORE drill is documented in ``docs/BACKUP_AND_RESTORE.md``).

Connection uses PG* env vars and defaults to the project's psql pattern
(``postgres@127.0.0.1/job_market_intelligence``): the app's restricted
role lacks SELECT on some sequences, so backups run as postgres. A password
(if any) is passed through the inherited ``PGPASSWORD`` env var, never
printed. Never run this from a directory with secrets in a dump path.

Pure policy (what to keep) lives in ``retention_keep_newest`` so it is unit
testable without Postgres.

Usage:
    python scripts/backup_database.py                 # backup + checksum + prune
    python scripts/backup_database.py --verify        # verify newest backup only
    python scripts/backup_database.py --keep 14 --no-verify
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import os
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKUP_DIR = ROOT / "backups"
DEFAULT_KEEP = 7
_PG_BIN = os.environ.get("PG_BIN", r"C:\Program Files\PostgreSQL\18\bin")


def _pg_dump_cmd(database: str) -> list[str]:
    return [
        os.path.join(_PG_BIN, "pg_dump.exe"),
        "-Fc",
        "--no-owner",
        "-h",
        os.environ.get("PGHOST", "127.0.0.1"),
        "-p",
        os.environ.get("PGPORT", "5432"),
        "-U",
        os.environ.get("PGUSER", "postgres"),
        "-d",
        database,
    ]


def retention_keep_newest(paths: list[pathlib.Path], keep: int) -> list[pathlib.Path]:
    """Pure policy: keep the ``keep`` newest backup files (names sort
    chronologically: ``jmi_YYYY-MM-DD_HHMMSS.dump``); return the rest to prune."""
    ordered = sorted(paths)
    return ordered[-max(0, int(keep)) :]


def newest_backup(directory: pathlib.Path = BACKUP_DIR) -> pathlib.Path | None:
    dumps = sorted(directory.glob("jmi_*.dump"))
    return dumps[-1] if dumps else None


def sha256_of(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_backup(directory: pathlib.Path = BACKUP_DIR, database: str | None = None) -> pathlib.Path:
    database = database or os.environ.get("PGDATABASE", "job_market_intelligence")
    directory.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%d_%H%M%S")
    out = directory / f"jmi_{stamp}.dump"
    subprocess.run(_pg_dump_cmd(database) + ["-f", str(out)], check=True, capture_output=True)
    (out.with_suffix(".dump.sha256")).write_text(f"{sha256_of(out)}  {out.name}\n", encoding="utf-8")
    return out


def verify_backup(path: pathlib.Path) -> bool:
    """Checksum match + pg_restore --list opens the archive."""
    checksum = sha256_of(path)
    recorded = (path.with_suffix(".dump.sha256")).read_text(encoding="utf-8").split()[0]
    if checksum != recorded:
        print(f"CHECKSUM MISMATCH {path.name}")
        return False
    pg_restore = os.path.join(_PG_BIN, "pg_restore.exe")
    subprocess.run([pg_restore, "--list", str(path)], check=True, capture_output=True)
    print(f"verify ok: {path.name} sha256 {checksum[:16]}...")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--verify", action="store_true", help="verify the newest backup, don't create one")
    ap.add_argument("--no-verify", action="store_true", help="skip verifying the backup just created")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="retention: keep newest N dumps")
    args = ap.parse_args(argv)

    if args.verify:
        newest = newest_backup()
        if newest is None:
            print("no backup found to verify")
            return 1
        return 0 if verify_backup(newest) else 1

    out = run_backup()
    print(f"wrote {out.relative_to(ROOT)} ({out.stat().st_size / 1e6:.1f} MB)")
    if not args.no_verify:
        verify_backup(out)

    dumps = sorted(BACKUP_DIR.glob("jmi_*.dump"))
    keep = retention_keep_newest(dumps, args.keep)
    pruned = [d for d in dumps if d not in keep]
    for d in pruned:
        d.unlink(missing_ok=True)
        pathlib.Path(str(d) + ".sha256").unlink(missing_ok=True)
    print(f"retention: kept {len(keep)} newest, pruned {len(pruned)} (limit {args.keep})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
