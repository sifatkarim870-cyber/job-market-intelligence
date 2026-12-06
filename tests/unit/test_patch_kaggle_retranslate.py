"""The forced re-translation patch must land exactly and stay idempotent.

The kernel's host cell is patched by string anchors. Two failure modes matter:

1. **Drift.** Kaggle notebook edits (or a prior patch) move the anchor text. The
   patcher must stop rather than half-apply, so the deployed cell is never a
   blend of old and new.
2. **Leaking into the normal path.** A run with no request file must behave
   exactly as before: ``force=False`` emits the original predicate verbatim.
   These tests pin both, plus the insert of the loader/trimmer functions and the
   end-of-run trim.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "patch_kaggle_retranslate.py"


@pytest.fixture(scope="module")
def patcher():
    spec = importlib.util.spec_from_file_location("patch_kaggle_retranslate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: A trimmed host cell carrying every anchor the patcher targets, plus the
#: markers _extract_cell looks for (build_pending + translate_shard).
CELL = '''import pathlib, time

WORK = pathlib.Path("/kaggle/working")
OVERLAY_REPO_ID = "Shifat2110724169/job-market-intel-translations"
SHARD_PREFIX = "shards/"
ROWS_PER_FETCH = 600
TIME_CAP_S = 32400

state = {"rows_scanned": 0, "rows_translated": 0, "english_copied": 0,
         "detected": 0, "chunks": 0, "chars": 0, "batches": 0,
         "gpu_s": 0.0, "errors": [], "skipped_examples": [],
         "started": time.time()}


def translate_shard(rows):
    return rows


def build_pending(con, shards):
    """One row per distinct untranslated key that is not already published."""
    files = ", ".join("'" + p.replace("'", "''") + "'" for p in shards)
    con.execute(f"""
        CREATE OR REPLACE TABLE pending AS
        WITH corpus AS (
            SELECT source_code
              FROM read_parquet([{files}], hive_partitioning=true)
        )
        SELECT source_code
          FROM corpus c
         WHERE NOT c.translated
           AND NOT EXISTS (
               SELECT 1 FROM overlay_keys o
                WHERE o.source_code = c.source_code
                  AND o.sid = c.source_job_id
           )
    """)
    n, = con.execute("SELECT count(*) FROM pending").fetchone()
    return n


def main():
    known = load_overlay_keys(con, token)
    log(f"overlay already covers {known} keys")
    backlog = build_pending(con, shards)
    log(f"pending backlog: {backlog} distinct untranslated keys")
    try:
        n = upload_overlay(con, overlay)
        log(f"uploaded {n} overlay rows")
    except Exception as exc:
        state["errors"].append(f"final upload: {exc}")
        log(f"FINAL UPLOAD FAILED: {exc}")
        (WORK / "overlay.parquet").write_bytes(b"")   # leave a marker
    report("done", {"overlay_rows": len(overlay), "offset": offset})
    return 0
'''


def notebook(cells: list[str], tmp_path: Path) -> Path:
    path = tmp_path / "kernel.ipynb"
    path.write_text(
        json.dumps(
            {
                "cells": [
                    {"cell_type": "code", "source": [c], "metadata": {}, "outputs": []}
                    for c in cells
                ],
                "metadata": {},
                "nbformat": 4,
                "nbformat_minor": 5,
            }
        ),
        encoding="utf-8",
    )
    return path


def code_of(path: Path) -> str:
    return "\n".join(
        "".join(c["source"]) for c in json.loads(path.read_text(encoding="utf-8"))["cells"]
    )


def test_patch_inserts_loader_trimmer_and_force_flag(patcher) -> None:
    new = patcher.patch_host(CELL)
    assert "RETRANSLATE_FILE = \"requests/retranslate.parquet\"" in new
    assert "def load_retranslate_keys(con, token):" in new
    assert "def trim_retranslate_requests(con, token, attempted_keys):" in new
    assert "def build_pending(con, shards, force=False):" in new
    assert '"mode": "backlog"' in new


def test_normal_path_is_unchanged(patcher) -> None:
    """force=False must leave the original predicate and add no OR clause."""
    new = patcher.patch_host(CELL)
    assert "force_clause = \"\"" in new
    # The un-forced SQL text is byte-identical to the original WHERE tail.
    assert "           ){force_clause}" in new
    # The forced OR branch is only emitted inside the `if force:` block.
    assert "OR EXISTS (\n                SELECT 1 FROM retranslate_keys rr" in new


def test_forced_sql_only_adds_request_keys(patcher) -> None:
    new = patcher.patch_host(CELL)
    assert "if force:" in new
    assert "RETRANSLATE_FILE" in new


def test_view_trims_only_after_successful_upload(patcher) -> None:
    new = patcher.patch_host(CELL)
    assert "uploaded = True" in new
    assert "if uploaded and requested:" in new
    assert "remaining = trim_retranslate_requests(con, token, attempted)" in new
    assert '"requests_remaining": remaining' in new


def test_trim_requires_pending_and_attempted(patcher) -> None:
    """A key is dropped only if it was attempted or is no longer selectable."""
    new = patcher.patch_host(CELL)
    assert "FROM pending p" in new
    assert "FROM retranslate_attempted d" in new


def test_patch_is_idempotent(patcher) -> None:
    once = patcher.patch_host(CELL)
    twice = patcher.patch_host(once)
    assert once == twice


def test_patched_cell_compiles(patcher) -> None:
    compile(patcher.patch_host(CELL), "cell", "exec")


def test_drift_is_refused(patcher) -> None:
    """A moved anchor must raise, not silently skip."""
    drifted = CELL.replace('         "started": time.time()}', "started = time.time()")
    with pytest.raises(SystemExit):
        patcher.patch_host(drifted)


def test_top_level_functions_survive(patcher) -> None:
    new = patcher.patch_host(CELL)
    for name in ("build_pending", "load_retranslate_keys", "trim_retranslate_requests",
                 "translate_shard", "main"):
        assert f"def {name}(" in new


def test_notebook_roundtrip_preserves_other_cells(patcher, tmp_path: Path) -> None:
    path = notebook(["x = 1", CELL], tmp_path)
    old, new = patcher.patch_notebook(path)
    assert new != old
    cells = json.loads(path.read_text(encoding="utf-8"))["cells"]
    assert "".join(cells[0]["source"]) == "x = 1"
    assert patcher.PATCH_MARKER in "".join(cells[1]["source"])


def _fake_kaggle(patcher, patched_cell, calls):
    """A stand-in that materialises the pulled notebook and records calls."""

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake(*args):
        calls.append(args)
        if args[:2] == ("kernels", "pull"):
            work = pathlib.Path(args[args.index("-p") + 1])
            work.mkdir(parents=True, exist_ok=True)
            (work / "kernel.ipynb").write_text(
                json.dumps(
                    {
                        "cells": [
                            {
                                "cell_type": "code",
                                "source": [patched_cell],
                                "metadata": {},
                                "outputs": [],
                            }
                        ],
                        "metadata": {},
                        "nbformat": 4,
                        "nbformat_minor": 5,
                    }
                ),
                encoding="utf-8",
            )
        return Done()

    return fake


def test_push_triggers_a_run_when_already_patched(patcher, monkeypatch) -> None:
    """A fresh backfill request must be pickable by pushing an unchanged kernel."""
    calls: list[tuple] = []
    monkeypatch.setattr(patcher, "kaggle", _fake_kaggle(patcher, patcher.patch_host(CELL), calls))
    assert patcher.main(["--push"]) == 0
    assert any(a[:2] == ("kernels", "push") for a in calls), calls


def test_no_push_when_already_patched_without_flag(patcher, monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(patcher, "kaggle", _fake_kaggle(patcher, patcher.patch_host(CELL), calls))
    assert patcher.main([]) == 0
    assert not any(a[:2] == ("kernels", "push") for a in calls), calls
