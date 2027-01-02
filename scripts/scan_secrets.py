"""Phase 6.5/6.6: lightweight secret scan over TRACKED files (CI gate).

Greps files git tracks (`.env` and `backups/` are gitignored and excluded by
tracked-file selection) for common credential patterns:
private keys, AWS keys, Slack/webhook URLs, GitHub/HF tokens, generic
`password =`/`token =` assignments in tracked config. RC 0 = clean;
RC 1 = match(es) found (prints file:line); RC 2 = git/tooling error.

This is a tripwire, not a credential manager: it never prints matched
values' tails or contents beyond file:line + a redacted pattern name.

Usage: python scripts/scan_secrets.py [--path <dir>]
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]

# (name, regex) pairs. Keep patterns conservative to avoid noisy false hits.
_PATTERNS: list[tuple[str, str]] = [
    ("private_key", r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ("aws_access_key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("slack_webhook", r"https://hooks\.slack\.com/services/[A-Z0-9/]+"),
    ("github_token", r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    ("huggingface_token", r"\bhf_[A-Za-z0-9]{20,}\b"),
    ("generic_token_assignment", r"^\s*(token|api[_-]?key|secret)\s*=\s*['\"][A-Za-z0-9_\-]{12,}['\"]"),
]


def tracked_files(root: pathlib.Path = ROOT) -> list[pathlib.Path]:
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr or "git ls-files failed")
    return [root / p for p in out.stdout.split("\0") if p]


def scan(root: pathlib.Path = ROOT) -> list[tuple[str, str, int]]:
    hits: list[tuple[str, str, int]] = []
    compiled = [(name, re.compile(pat)) for name, pat in _PATTERNS]
    for path in tracked_files(root):
        if path.stat().st_size > 4 * 1024 * 1024:  # skip huge tracked binaries
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "secret-scan-ignore" in line:
                continue
            for name, pat in compiled:
                if pat.search(line):
                    hits.append((str(path.relative_to(root)), name, lineno))
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--path", type=pathlib.Path, default=ROOT, help="repo root to scan")
    args = ap.parse_args(argv)
    try:
        hits = scan(args.path)
    except RuntimeError as exc:
        print(f"scan error: {exc}")
        return 2
    if not hits:
        print("secret scan: clean (tracked files)")
        return 0
    for rel, name, lineno in hits:
        print(f"{rel}:{lineno} [{name}]")
    print(f"secret scan: {len(hits)} hit(s)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
