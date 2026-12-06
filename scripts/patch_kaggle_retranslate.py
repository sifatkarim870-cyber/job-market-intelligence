"""Add a forced re-translation path to the Kaggle translation kernel.

Why this exists
---------------
The kernel selects work as "distinct corpus keys that are not translated yet
AND not already in the overlay". Once the overlay covers every key (it covers
96,649 of them), a run selects nothing:

    overlay already covers 96649 keys
    pending backlog: 0 distinct untranslated keys
    nothing to translate: the corpus is fully covered
    uploaded 0 overlay rows

That is correct for adding new work and useless for *replacing* work. After the
600M -> 1.3B / token-chunking / beam-decoding fix, the rows already published
by the old model are exactly the rows whose quality we want to improve, and the
kernel would never look at them again.

The handoff
-----------
``scripts/build_retranslate_requests.py`` writes the keys to redo to the
overlay repo as ``requests/retranslate.parquet``. This patch teaches the kernel
to:

* read that file (``load_retranslate_keys``);
* include its keys in ``build_pending`` *even when already translated or
  already published* (``build_pending(..., force=True)``), so the run replaces
  them (``upload_overlay`` merges on the natural key with this run winning);
* after a **successful** final upload, trim the keys it actually took a pass at
  from the request file and delete the file once nothing remains.

Trimming is what stops an infinite re-translation loop: a key that was not
reached (the time cap) stays queued, an attempted key is treated as drained
(the kernel's existing convention), a key that is no longer selectable is
dropped, and an empty file returns the kernel to the normal backlog path.

Safety
------
* Dry run by default; ``--push`` uploads AND runs the kernel on Kaggle. When
  the notebook is already patched, ``--push`` still triggers a run, which is
  how a freshly uploaded backfill request is picked up.
* ``--notebook PATH`` patches a local ``.ipynb`` in place (no pull, no push) --
  this is how the change is tested offline against
  ``logs/kaggle_last/meta/jmi-translate-hf.ipynb`` without credentials.
* The live notebook is backed up before it is touched.
* Refuses to upload if the patched cell does not compile, or if any expected
  anchor is missing or not exactly once (live-notebook drift stops the patch
  instead of half-applying it).
* Idempotent: re-running after a stage only applies what is still missing.

Usage:
    python scripts/patch_kaggle_retranslate.py                       # dry run
    python scripts/patch_kaggle_retranslate.py --push
    python scripts/patch_kaggle_retranslate.py --notebook PATH
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

#: Live kernel; matches scripts/patch_kaggle_translation_quality.py.
KERNEL = "mskarim870/jmi-translate-hf"

#: Marker that proves the host cell already carries this patch.
PATCH_MARKER = "def load_retranslate_keys(con, token):"

# ---------------------------------------------------------------------------
# Host-cell anchors. Each must occur exactly once (checked at patch time).
# ---------------------------------------------------------------------------

CONST_ANCHOR = """OVERLAY_REPO_ID = "Shifat2110724169/job-market-intel-translations"
SHARD_PREFIX = "shards/"
"""
CONST_NEW = """OVERLAY_REPO_ID = "Shifat2110724169/job-market-intel-translations"
#: Keys to re-translate, written by scripts/build_retranslate_requests.py. Read
#: from the overlay repo so the laptop and the kernel share one handoff point.
RETRANSLATE_FILE = "requests/retranslate.parquet"
SHARD_PREFIX = "shards/"
"""

STATE_ANCHOR = '         "started": time.time()}'
STATE_NEW = '         "mode": "backlog", "started": time.time()}'

#: Inserted immediately before build_pending.
LOAD_KEYS_FN = '''def load_retranslate_keys(con, token):
    """Load the distinct keys to force-re-translate, from the overlay repo.

    Returns 0 (and creates an empty table) when the request file is absent, so
    a normal run is byte-identical to the pre-patch behaviour. A failed list or
    download is FATAL: treating a transient error as "no requests" would either
    redo nothing or, worse, redo everything depending on the predicate.
    """
    from huggingface_hub import HfApi, hf_hub_download
    api = HfApi(token=token)
    try:
        remote = api.list_repo_files(OVERLAY_REPO_ID, repo_type="dataset")
    except Exception as exc:
        raise RuntimeError(
            f"cannot list {OVERLAY_REPO_ID} ({exc}); refusing to guess whether "
            "a re-translation was requested"
        ) from exc
    if RETRANSLATE_FILE not in remote:
        con.execute("CREATE OR REPLACE TABLE retranslate_keys "
                    "(source_code VARCHAR, sid VARCHAR)")
        return 0
    path = pathlib.Path(hf_hub_download(
        repo_id=OVERLAY_REPO_ID,
        filename=RETRANSLATE_FILE,
        repo_type="dataset",
        token=token,
    ))
    con.execute(f"""
        CREATE OR REPLACE TABLE retranslate_keys AS
        SELECT DISTINCT source_code, source_job_id::text AS sid
          FROM read_parquet('{path.as_posix()}')
    """)
    n, = con.execute("SELECT count(*) FROM retranslate_keys").fetchone()
    return n


def trim_retranslate_requests(con, token, attempted_keys):
    """Drop drained keys from the request file; DELETE it when none remain.

    ``attempted_keys`` are the ``"source_code:source_job_id"`` keys this run
    actually took a pass at. A key is dropped when either

    * it is in ``attempted`` -- the kernel already treats "attempted" as drained
      (see the ``attempted`` set above); a row that fails the English guard
      would otherwise be retried forever, and a permanently failing key would
      keep the request file alive across runs; or
    * it is absent from ``pending`` -- it is not selectable from the current
      corpus, so no future run could ever satisfy it.

    Keys that are selectable but were not reached (the 9-hour cap) stay queued,
    which is what lets one large backfill finish over several runs. Deleting the
    last request is what returns the next run to the ordinary backlog path.
    """
    from huggingface_hub import HfApi, hf_hub_download
    api = HfApi(token=token)
    path = pathlib.Path(hf_hub_download(
        repo_id=OVERLAY_REPO_ID,
        filename=RETRANSLATE_FILE,
        repo_type="dataset",
        token=token,
    ))
    con.execute("CREATE OR REPLACE TABLE retranslate_attempted "
                "(source_code VARCHAR, sid VARCHAR)")
    pairs = []
    for key in attempted_keys:
        source_code, sep, sid = key.partition(":")
        if sep and source_code and sid:
            pairs.append((source_code, sid))
    if pairs:
        con.executemany("INSERT INTO retranslate_attempted VALUES (?, ?)", pairs)
    con.execute(f"""
        CREATE OR REPLACE TABLE keep AS
        SELECT * FROM read_parquet('{path.as_posix()}') r
         WHERE EXISTS (
             SELECT 1 FROM pending p
              WHERE p.source_code = r.source_code
                AND p.source_job_id::text = r.source_job_id::text
         )
           AND NOT EXISTS (
               SELECT 1 FROM retranslate_attempted d
                WHERE d.source_code = r.source_code
                  AND d.sid = r.source_job_id::text
         )
    """)
    left, = con.execute("SELECT count(*) FROM keep").fetchone()
    if left == 0:
        api.delete_file(
            path_in_repo=RETRANSLATE_FILE,
            repo_id=OVERLAY_REPO_ID,
            repo_type="dataset",
            commit_message="retranslate: all requested keys covered",
        )
        return 0
    out = WORK / "retranslate_remaining.parquet"
    con.execute(f"COPY keep TO '{out.as_posix()}' (FORMAT PARQUET)")
    api.upload_file(
        path_or_fileobj=str(out),
        path_in_repo=RETRANSLATE_FILE,
        repo_id=OVERLAY_REPO_ID,
        repo_type="dataset",
        commit_message=f"retranslate: {left} keys still queued",
    )
    return left


'''

BUILD_PENDING_SIG_OLD = "def build_pending(con, shards):"
BUILD_PENDING_SIG_NEW = "def build_pending(con, shards, force=False):"

FORCE_SETUP_OLD = '''    files = ", ".join("'" + p.replace("'", "''") + "'" for p in shards)
    con.execute(f"""'''
FORCE_SETUP_NEW = '''    files = ", ".join("'" + p.replace("'", "''") + "'" for p in shards)
    # force=True also selects the keys named in requests/retranslate.parquet,
    # even when already translated or already published, so a re-translation
    # can replace a stale row. force=False emits the original predicate
    # verbatim, so an ordinary run is unaffected by this patch.
    force_clause = ""
    if force:
        force_clause = """
            OR EXISTS (
                SELECT 1 FROM retranslate_keys rr
                 WHERE rr.source_code = c.source_code
                   AND rr.sid = c.source_job_id
            )"""
    con.execute(f"""'''

WHERE_OLD = '''         WHERE NOT c.translated
           AND NOT EXISTS (
               SELECT 1 FROM overlay_keys o
                WHERE o.source_code = c.source_code
                  AND o.sid = c.source_job_id
           )
    """)'''
WHERE_NEW = '''         WHERE NOT c.translated
           AND NOT EXISTS (
               SELECT 1 FROM overlay_keys o
                WHERE o.source_code = c.source_code
                  AND o.sid = c.source_job_id
           ){force_clause}
    """)'''

MAIN_SELECT_OLD = """    known = load_overlay_keys(con, token)
    log(f"overlay already covers {known} keys")
    backlog = build_pending(con, shards)
    log(f"pending backlog: {backlog} distinct untranslated keys")"""
MAIN_SELECT_NEW = """    known = load_overlay_keys(con, token)
    log(f"overlay already covers {known} keys")
    requested = load_retranslate_keys(con, token)
    state["mode"] = "backfill" if requested else "backlog"
    log(f"re-translation requests: {requested} keys (mode: {state['mode']})")
    backlog = build_pending(con, shards, force=bool(requested))
    log(f"pending backlog: {backlog} distinct untranslated keys")"""

FINAL_UPLOAD_OLD = """    try:
        n = upload_overlay(con, overlay)
        log(f"uploaded {n} overlay rows")
    except Exception as exc:
        state["errors"].append(f"final upload: {exc}")
        log(f"FINAL UPLOAD FAILED: {exc}")
        (WORK / "overlay.parquet").write_bytes(b"")   # leave a marker
    report("done", {"overlay_rows": len(overlay), "offset": offset})"""
FINAL_UPLOAD_NEW = """    remaining = requested
    uploaded = False
    try:
        n = upload_overlay(con, overlay)
        uploaded = True
        log(f"uploaded {n} overlay rows")
    except Exception as exc:
        state["errors"].append(f"final upload: {exc}")
        log(f"FINAL UPLOAD FAILED: {exc}")
        (WORK / "overlay.parquet").write_bytes(b"")   # leave a marker
    if uploaded and requested:
        # Only trim after a SUCCESSFUL publish. upload_overlay merges with "this
        # run wins", so every key this run took a pass at is covered (a failed
        # key keeps its previous row). Keys not reached stay queued, so the
        # handoff cannot silently lose work and a large backfill finishes over
        # several runs.
        try:
            remaining = trim_retranslate_requests(con, token, attempted)
            log(f"re-translation requests remaining: {remaining}")
        except Exception as exc:
            state["errors"].append(f"trim requests: {exc}")
            log(f"trim requests failed: {exc}")
    report("done", {"overlay_rows": len(overlay), "offset": offset,
                    "mode": state["mode"], "requests_remaining": remaining})"""


def _replace_once(src: str, old: str, new: str, label: str) -> str:
    count = src.count(old)
    if count != 1:
        raise SystemExit(f"expected exactly 1 {label!r} anchor, found {count}")
    return src.replace(old, new, 1)


def patch_host(code: str) -> str:
    """Applies the forced re-translation patch to the host cell source."""
    if PATCH_MARKER not in code:
        code = _replace_once(code, CONST_ANCHOR, CONST_NEW, "constants block")
        code = _replace_once(code, STATE_ANCHOR, STATE_NEW, "state literal")
        code = _replace_once(
            code,
            "def build_pending(con, shards):",
            LOAD_KEYS_FN + BUILD_PENDING_SIG_NEW,
            "build_pending signature (with load/trim insert)",
        )
        code = _replace_once(code, FORCE_SETUP_OLD, FORCE_SETUP_NEW, "force setup")
        code = _replace_once(code, WHERE_OLD, WHERE_NEW, "pending WHERE clause")
        code = _replace_once(code, MAIN_SELECT_OLD, MAIN_SELECT_NEW, "main selection")
        code = _replace_once(code, FINAL_UPLOAD_OLD, FINAL_UPLOAD_NEW, "final upload trim")
    return code


def sanity(code: str) -> None:
    """Refuses to deploy a cell that stopped compiling or lost a function."""
    for fn in ("load_retranslate_keys", "trim_retranslate_requests", "build_pending"):
        if f"def {fn}(" not in code:
            raise SystemExit(f"patched cell lost def {fn}(); refusing to push")
    try:
        compile(code, "notebook_cell", "exec")
    except SyntaxError as exc:
        raise SystemExit(f"patched notebook cell does not compile: {exc}") from exc


# ---------------------------------------------------------------------------
# Notebook round-trip
# ---------------------------------------------------------------------------


def _extract_cell(nb: dict) -> tuple[int, str, bool]:
    """Returns (index, joined source, was_list) for the host code cell."""
    for index, cell in enumerate(nb.get("cells", [])):
        if cell.get("cell_type") != "code":
            continue
        source = cell.get("source", "")
        was_list = isinstance(source, list)
        joined = "".join(source) if was_list else source
        if "def build_pending(" in joined and "def translate_shard(" in joined:
            return index, joined, was_list
    raise SystemExit("no host code cell containing build_pending was found")


def patch_notebook(nb_path: pathlib.Path) -> tuple[str, str]:
    """Patches the notebook in place; returns (old_code, new_code)."""
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    index, code, was_list = _extract_cell(nb)

    new_code = patch_host(code)
    sanity(new_code)

    if new_code == code:
        return code, new_code

    nb["cells"][index]["source"] = [new_code] if was_list else new_code
    nb_path.write_text(json.dumps(nb, indent=1), encoding="utf-8")
    return code, new_code


def _summarize(code: str) -> None:
    has_mode = '"mode": "backlog"' in code
    print(f"   forced re-translation patch present: {PATCH_MARKER in code}")
    print(f"   RETRANSLATE_FILE defined:            {'RETRANSLATE_FILE =' in code}")
    print(f"   build_pending(force=...):            {'force=False' in code}")
    print(f"   state mode field:                    {has_mode}")


def kaggle(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "kaggle", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _pull_and_patch(timeout: int) -> tuple[pathlib.Path, bool]:
    """Pull the live kernel, patch it in place; return (work_dir, changed)."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="jmi_retrans_"))
    result = kaggle("kernels", "pull", KERNEL, "-p", str(work), "-m")
    if result.returncode != 0:
        raise SystemExit(f"pull failed: {result.stderr.strip()[:300]}")
    nb = next(iter(work.glob("*.ipynb")))
    shutil.copyfile(nb, nb.with_suffix(".ipynb.bak"))
    print(f"pulled {nb.name} ({nb.stat().st_size:,} bytes)")
    old_code, new_code = patch_notebook(nb)
    _summarize(new_code)
    changed = new_code != old_code
    if changed:
        print(f"patched notebook ({nb.stat().st_size:,} bytes)")
    return work, changed


def _push(work: pathlib.Path, timeout: int) -> int:
    print("\npushing (uploads AND runs)")
    result = kaggle("kernels", "push", "-p", str(work), "-t", str(timeout))
    print(f"   exit={result.returncode}")
    for stream in (result.stdout, result.stderr):
        for line in stream.splitlines():
            if line.strip():
                print(f"   {line.strip()}")
    return 0 if result.returncode == 0 else 1


def _patch_local(path: pathlib.Path) -> int:
    if not path.is_file():
        raise SystemExit(f"notebook not found: {path}")
    backup = path.with_suffix(path.suffix + ".bak")
    shutil.copyfile(path, backup)
    old_code, new_code = patch_notebook(path)
    _summarize(new_code)
    if new_code == old_code:
        print("already up to date; nothing to do")
    else:
        print(f"patched {path} (backup: {backup.name})")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--push", action="store_true", help="upload AND run on Kaggle")
    ap.add_argument(
        "--notebook",
        type=pathlib.Path,
        default=None,
        help="patch this local .ipynb instead of pulling the live kernel",
    )
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args(argv)

    if args.notebook is not None:
        return _patch_local(args.notebook)

    work, changed = _pull_and_patch(args.timeout)
    if not changed:
        print("already up to date")
    if not args.push:
        print("\n--dry run (default): nothing uploaded. Re-run with --push to deploy.")
        return 0
    if not changed:
        # A fresh backfill request is picked up by triggering a run even though
        # the notebook itself needs no change.
        print("kernel is already patched; pushing to trigger a run")
    return _push(work, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
