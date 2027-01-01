"""Phase 5.6: versioned ML artifact registry + checksums + drift check.

ML artifacts (the persisted salary model, its benchmark, and the evidence
reports that back Phase-5 claims) live in ``reports/ml_artifacts/`` and
``reports/`` with no provenance: nothing says which git revision produced
them, that they were hashed, or whether the copy on disk still matches what
a consumer earlier relied on. This script emits a single
``current_ml_artifacts.json`` pointer plus a dated snapshot:

    {
      "artifact_version": "3223fe46",      # git short-rev; suffixed -dirty when modified
      "generated_at": "...",
      "registry_schema": 1,                # this registry's format version
      "artifacts": {
        "reports/ml_artifacts/salary_model.joblib": {
            "kind": "model", "size": N, "sha256": "...", "mtime": "ISO"
        }, ...
      }
    }

``--check`` re-hashes the current tree and exits 1 on any drift (missing
file, changed bytes/size, or new unregistered artifact) -- the guard a
researcher needs before citing an artifact in a paper or release.

Mirrors the Phase 3.1 release_manifest/current_release.json pattern. CWD
independent; needs no DB; read-only apart from writing the registry files.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
CURRENT = REPORTS / "current_ml_artifacts.json"

#: The artifacts this registry tracks. Adding a new ML artifact is a
#: deliberate registry change (it must be present for --check to pass).
ARTIFACTS: list[tuple[str, str]] = [
    ("reports/ml_artifacts/salary_model.joblib", "model"),
    ("reports/ml_artifacts/salary_benchmark.json", "benchmark"),
    ("reports/salary_benchmark_2026-12-29.json", "report_evidence"),
    ("reports/xai_report_2026-12-29.json", "report_evidence"),
    ("reports/skill_extraction_report_2026-12-29.json", "report_evidence"),
]
REGISTRY_SCHEMA = 1


def git_revision(root: pathlib.Path) -> str:
    """Short git revision (+ ``-dirty`` when the work tree has changes)."""
    rev = (
        subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        or "unknown"
    )
    dirty = (
        subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        != ""
    )
    return f"{rev}-dirty" if dirty else rev


def fingerprint(path: pathlib.Path) -> dict:
    """sha256 + size + mtime for one artifact file."""
    data = path.read_bytes()
    return {
        "kind": None,  # filled by scan_artifacts
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "mtime": _dt.datetime.fromtimestamp(path.stat().st_mtime, _dt.UTC).isoformat(),
    }


def scan_artifacts(root: pathlib.Path, *, include_missing: bool = True) -> dict[str, dict]:
    """Fingerprint the configured artifact set, keyed by repo-relative path."""
    out: dict[str, dict] = {}
    for rel, kind in ARTIFACTS:
        path = root / rel
        if path.is_file():
            entry = fingerprint(path)
        else:
            entry = {"kind": kind, "missing": True}
            if not include_missing:
                continue
        entry["kind"] = kind
        out[rel] = entry
    return out


def build_registry(root: pathlib.Path) -> dict:
    art = scan_artifacts(root)
    return {
        "artifact_version": git_revision(root),
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(),
        "registry_schema": REGISTRY_SCHEMA,
        "artifacts": art,
    }


def drift(old: dict, fresh: dict[str, dict]) -> list[str]:
    """Diff an existing registry scan against a fresh scan; return findings."""
    problems: list[str] = []
    old_arts = old.get("artifacts", {})
    for rel in sorted(set(old_arts) | set(fresh)):
        if rel not in fresh:
            problems.append(f"MISSING {rel}")
            continue
        if rel not in old_arts:
            problems.append(f"NEW-UNREGISTERED {rel}")
            continue
        o, f = old_arts[rel], fresh[rel]
        if o.get("missing") or f.get("missing"):
            if o.get("missing") != f.get("missing"):
                problems.append(f"MISSING {rel}" if f.get("missing") else f"RESTORED {rel}")
            continue
        if o.get("size") != f.get("size", None):
            problems.append(f"SIZE-CHANGED {rel}: {o.get('size')} -> {f.get('size')}")
        elif o.get("sha256") != f.get("sha256", None):
            problems.append(f"CONTENT-CHANGED {rel}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--check", action="store_true", help="drift check against current_ml_artifacts.json; exit 1 on drift"
    )
    args = ap.parse_args(argv)

    if args.check:
        if not CURRENT.is_file():
            print(f"no registry at {CURRENT} - run without --check first")
            return 1
        old = json.loads(CURRENT.read_text(encoding="utf-8"))
        fresh = scan_artifacts(ROOT)
        findings = drift(old, fresh)
        if findings:
            print("DRIFT:")
            for line in findings:
                print("  " + line)
            print("DRIFT CHECK FAIL")
            return 1
        print(f"drift check PASS ({len(fresh)} artifacts, version {old.get('artifact_version')})")
        return 0

    reg = build_registry(ROOT)
    dated = REPORTS / f"ml_artifact_registry_{_dt.datetime.now(_dt.UTC).date().isoformat()}.json"
    REPORTS.mkdir(parents=True, exist_ok=True)
    dated.write_text(json.dumps(reg, indent=2, sort_keys=True), encoding="utf-8")
    CURRENT.write_text(json.dumps(reg, indent=2, sort_keys=True), encoding="utf-8")
    print(f"registry version: {reg['artifact_version']}")
    for rel, entry in reg["artifacts"].items():
        state = "MISSING" if entry.get("missing") else f"{entry['size']}B {entry['sha256'][:12]}"
        print(f"  {entry['kind']:<16} {rel:<55} {state}")
    print(f"wrote {dated.relative_to(ROOT)} and {CURRENT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
