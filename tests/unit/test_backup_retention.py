"""Phase 6.2: unit tests for backup retention + checksum policy."""

from __future__ import annotations

import pathlib

from scripts.backup_database import retention_keep_newest, sha256_of


def _fake_dumps(tmp_path, count: int, start: str = "2027-01-01_000000"):
    paths = []
    for i in range(count):
        day = f"2027-{(int(start[5:7])):02d}-{int(start[8:10]) + i:02d}"
        p = tmp_path / f"jmi_{day}_{start.split('_')[1]}.dump"
        p.write_bytes(b"x")
        paths.append(p)
    return paths


def test_retention_keeps_newest_n(tmp_path):
    paths = _fake_dumps(tmp_path, 5)
    kept = retention_keep_newest(paths, 2)
    assert len(kept) == 2
    assert sorted(paths)[-2:] == kept  # newest two by name order


def test_retention_keep_more_than_exist(tmp_path):
    paths = _fake_dumps(tmp_path, 3)
    kept = retention_keep_newest(paths, 10)
    assert kept == sorted(paths)  # nothing pruned


def test_sha256_matches():
    import hashlib as h

    p = pathlib.Path(r"C:\Users\Sifat\AppData\Local\Temp") / "goldpreview" / "sha_probe.bin"
    p.write_bytes(b"backup probe payload")
    assert sha256_of(p) == h.sha256(b"backup probe payload").hexdigest()
