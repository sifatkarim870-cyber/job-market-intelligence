"""Local Kaggle translation watchdog: re-push when the scheduled run dies on CPU.

Why this exists
---------------
The daily Kaggle schedule for ``mskarim870/jmi-translate-hf`` fires at
~09:03 UTC, and every scheduled firing observed (2026-10-24 through -31) was
allocated a CPU-only slot -- ``{"torch": "2.11.0+cpu", "gpus": 0}`` -- where
the kernel's fail-fast guard aborts in ~10 seconds::

    SystemExit: no GPU allocated: Kaggle gave this session a CPU-only torch
    build. Re-run when a GPU slot is available.

Two things are broken by the schedule itself, not by the notebook:

* **GPU slot:** a manual ``kaggle kernels push`` **waits for a GPU** (3/3
  successes, v51/v53/v56 all ``gpus: 2``); a UI-scheduled session does not wait
  and starts on CPU when no T4 is free at 09:03 UTC.
* **docker_image:** the scheduled run reverts the saved metadata to the CPU-only
  ``kaggle-images/python`` image (``torch 2.11.0+cpu``). The notebook needs the
  CUDA BYOD image ``kaggle-private-byod/python``.

This script runs locally (residential IP, where the Kaggle API works). Kaggle
returns HTTP 403 only to GitHub Actions' datacenter IPs (verified on the Oct 31
CI run), so status, pull and push all work from here.

The decision uses two signals:

* **Kernel status** -- ``kaggle kernels status``. A run that is already
  ``QUEUED`` or ``RUNNING`` will publish on its own, so the watchdog no-ops.
  This matters because the daily task fires 17 minutes after the schedule while
  a healthy run's first checkpoint is ~25 minutes in; without the check the
  watchdog would start a second GPU session for work already happening.
* **Overlay freshness** -- the Hugging Face translations dataset is the system
  of record. If it was re-published today after the 09:03 UTC window opened,
  today's run succeeded. If it is stale and no run is in flight, the script
  re-pushes the current notebook via ``kaggle kernels push --accelerator
  NvidiaTeslaT4``, which queues for a GPU. Before pushing it restores the kernel
  metadata to the working configuration (enable_gpu=true,
  machine_shape=NvidiaTeslaT4, docker_image=CUDA BYOD, creds dataset source),
  because the schedule overwrites them, and refuses to push a notebook that
  still carries the anonymous ``hf://`` glob that caused the v58 HTTP 429.

The script imports only the standard library, because
``test_declared_dependencies.py`` audits every import in ``scripts/`` against
pyproject.toml and ``kaggle`` is deliberately not a project dependency. Run it
with the CLI provided at runtime::

    KAGGLE_USERNAME=... KAGGLE_KEY=... \
        uv run --with kaggle --with six python scripts/kaggle_watchdog_local.py

Credentials come from ``KAGGLE_USERNAME``/``KAGGLE_KEY`` environment variables
or fall back to ``~/.kaggle/kaggle.json``. HF is read anonymously (the dataset
is public), so no HF token is needed for the staleness check.

Usage:
    python scripts/kaggle_watchdog_local.py
    python scripts/kaggle_watchdog_local.py --dry-run
    python scripts/kaggle_watchdog_local.py --kernel mskarim870/jmi-translate-hf

Draining a re-translation queue
-------------------------------
``--drain-retranslate`` reuses all of the machinery above but with a different
signal. The kernel's ``TIME_CAP_S`` is 9 hours; a defect-targeted backfill
larger than one window trims the request file (``requests/retranslate.parquet``
in the overlay repo) after each successful run and leaves the unreached keys
queued. Overlay freshness is the wrong test there -- a partial run *does*
publish the overlay today -- so drain mode instead pushes whenever the request
file still exists, no run is in flight, and a minimum gap has passed since the
last push. It stops the moment the file disappears (the queue is drained) or
after ``--max-pushes`` windows, which bounds GPU spend. State (push count and
last-push time) lives in a small JSON file so the guard survives across runs,
because the task fires repeatedly.

    python scripts/kaggle_watchdog_local.py --drain-retranslate
    python scripts/kaggle_watchdog_local.py --drain-retranslate --dry-run
"""

from __future__ import annotations

import argparse
import ast
import datetime as _dt
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

KERNEL = "mskarim870/jmi-translate-hf"
HF_DATASET = "Shifat2110724169/job-market-intel-translations"
HF_INFO_URL = f"https://huggingface.co/api/datasets/{HF_DATASET}"

#: Kaggle's daily schedule fires the kernel at this UTC time.
SCHEDULE_UTC = _dt.time(9, 3)

#: How long after the schedule fires before a stale overlay counts as a
#: failure. The CPU-slot abort happens ~10 seconds in, so this is ample, and it
#: still lets the 09:20 UTC daily task remediate the same morning.
GRACE = _dt.timedelta(minutes=10)

#: Metadata values the schedule keeps overwriting. The watchdog restores them
#: before every re-push so the kernel runs on CUDA with the write token.
REQUIRED_META = {
    "enable_gpu": True,
    "machine_shape": "NvidiaTeslaT4",
    "docker_image": (
        "gcr.io/kaggle-private-byod/python@sha256:"
        "2757e0c7d1e0a9cb43da657b97e223c321a98f5014bdf64f44f2f6b083ad2b2f"
    ),
    "dataset_sources": ["mskarim870/jmi-translate-creds"],
}

#: A run in one of these states is already on Kaggle's side; re-pushing would
#: start a second GPU session for work that is already happening.
IN_FLIGHT = frozenset({"QUEUED", "RUNNING"})

#: Re-translation request file in the overlay repo, written by
#: ``scripts/build_defect_requests.py`` (or ``build_retranslate_requests.py``).
#: While it exists the kernel has queued re-translation work; the 9-hour
#: ``TIME_CAP_S`` cuts a window short, trims what it finished and leaves the
#: rest, so draining the queue needs a fresh push per window.
REQUEST_FILE = "requests/retranslate.parquet"

#: HF tree API for the ``requests/`` folder of the overlay dataset. Public, so
#: no token is needed for the existence check.
HF_TREE_URL = f"https://huggingface.co/api/datasets/{HF_DATASET}/tree/main/requests"

#: Notebook marker proving the forced re-translation patch is live. Pushing a
#: notebook without it would silently ignore the request file.
RETRANSLATE_MARKER = "def load_retranslate_keys(con, token):"

#: Drain-mode guard: v80 is window 1, the queue needs ~1 more, so 2 allows one
#: retry while keeping total GPU spend inside the remaining quota. Raise with
#: ``--max-pushes`` if the first window stalls early.
DRAIN_MIN_GAP = _dt.timedelta(minutes=25)
DRAIN_MAX_PUSHES = 2

#: Push count and last-push time, persisted so repeated task firings are safe.
DRAIN_STATE_FILE = pathlib.Path("kaggle_translation_logs/retranslate_watchdog.json")


def kaggle_cli(*args: str) -> subprocess.CompletedProcess:
    """Run the kaggle CLI, returning the completed process."""
    return subprocess.run(
        [sys.executable, "-m", "kaggle", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def credentials() -> tuple[str, str]:
    """KAGGLE_USERNAME/KAGGLE_KEY from the environment, else ~/.kaggle/kaggle.json."""
    user, key = os.environ.get("KAGGLE_USERNAME"), os.environ.get("KAGGLE_KEY")
    if user and key:
        return user, key
    token_file = pathlib.Path.home() / ".kaggle" / "kaggle.json"
    if token_file.is_file():
        token = json.loads(token_file.read_text(encoding="utf-8"))
        return token["username"], token["key"]
    raise SystemExit(
        "no Kaggle credentials: set KAGGLE_USERNAME and KAGGLE_KEY, or place "
        "kaggle.json in ~/.kaggle"
    )


def today_utc() -> _dt.date:
    return _dt.datetime.now(_dt.UTC).date()


def hf_last_modified(attempts: int = 3) -> _dt.datetime | None:
    """Return the overlay dataset's last-modified instant, or None if unreachable.

    The dataset is public, so this works with no token. Retries transient
    failures; a real HF outage fails loudly on the third attempt and the caller
    refuses to push blindly.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(HF_INFO_URL, timeout=60) as response:
                data = json.loads(response.read().decode("utf-8"))
            raw = data.get("lastModified")
            if not raw:
                return None
            return _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception as exc:  # noqa: BLE001 - any transport error is retryable
            last_error = exc
            if attempt < attempts:
                time.sleep(10 * attempt)
    print(f"hf dataset unreachable after {attempts} attempts: {last_error}")
    return None


def overlay_is_fresh(last_modified: _dt.datetime | None) -> bool:
    """True if the overlay was (re)published today on/after the schedule window."""
    if last_modified is None:
        return False
    today = today_utc()
    if last_modified.date() != today:
        return False
    window_open = _dt.datetime.combine(today, SCHEDULE_UTC, tzinfo=_dt.UTC)
    return last_modified >= window_open


def overlay_age_days(last_modified: _dt.datetime | None) -> int | None:
    """Whole days between the overlay's last publish and today, or None."""
    if last_modified is None:
        return None
    return (today_utc() - last_modified.date()).days


def schedule_due(now: _dt.datetime | None = None) -> bool:
    """True once today's schedule window plus GRACE has passed."""
    now = now or _dt.datetime.now(_dt.UTC)
    window = _dt.datetime.combine(now.date(), SCHEDULE_UTC, tzinfo=_dt.UTC) + GRACE
    return now >= window


def request_file_state(attempts: int = 3) -> tuple[bool, int] | None:
    """``(exists, size_bytes)`` of the re-translation request file.

    Queries the public HF tree API for the overlay repo's ``requests/`` folder.
    Returns ``None`` when HF is unreachable, so the caller refuses to push
    blindly -- guessing "no requests" would silently abandon the remaining
    translation work.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(HF_TREE_URL, timeout=60) as response:
                entries = json.loads(response.read().decode("utf-8"))
            for entry in entries:
                if str(entry.get("path", "")).endswith("retranslate.parquet"):
                    return True, int(entry.get("size") or 0)
            return False, 0
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False, 0  # no requests/ directory at all: nothing queued
            last_error = exc
        except Exception as exc:  # noqa: BLE001 - any transport error is retryable
            last_error = exc
        if attempt < attempts:
            time.sleep(10 * attempt)
    print(f"overlay request file unreachable after {attempts} attempts: {last_error}")
    return None


def decide_drain(
    status: str,
    request_exists: bool,
    request_size: int,
    *,
    minutes_since_last_push: float | None,
    pushes_done: int,
    min_gap_minutes: float = DRAIN_MIN_GAP.total_seconds() / 60.0,
    max_pushes: int = DRAIN_MAX_PUSHES,
) -> str:
    """Map drain-mode signals to exactly one action.

    Guards, in order:

    * ``status`` -- a run that is queued or running will publish on its own.
    * ``request_exists``/``request_size`` -- no file means the queue drained;
      there is nothing to re-push for.
    * ``pushes_done`` -- bounds total GPU windows so a stuck queue cannot burn
      the whole quota unattended.
    * ``minutes_since_last_push`` -- a status hiccup right after a push must not
      start a second window for work already queued.
    """
    if status in IN_FLIGHT:
        return "noop_in_flight"
    if not request_exists or request_size <= 0:
        return "noop_done"
    if pushes_done >= max_pushes:
        return "stop_max"
    if minutes_since_last_push is not None and minutes_since_last_push < min_gap_minutes:
        return "noop_gap"
    return "repush"


def load_drain_state(path: pathlib.Path) -> dict:
    """Push count and last-push time, tolerant of a missing/corrupt file."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pushes": 0, "last_push": None}


def save_drain_state(path: pathlib.Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def minutes_since_last_push(state: dict, now: _dt.datetime | None = None) -> float | None:
    """Minutes since the recorded last push, or ``None`` when there is none."""
    raw = state.get("last_push")
    if not raw:
        return None
    try:
        last = _dt.datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    now = now or _dt.datetime.now(_dt.UTC)
    if last.tzinfo is None:
        last = last.replace(tzinfo=_dt.UTC)
    return (now - last).total_seconds() / 60.0


def decide(
    fresh: bool,
    status: str = "UNKNOWN",
    age_days: int | None = 0,
    due: bool = True,
) -> str:
    """Map overlay staleness, kernel status and time of day to an action.

    Three guards, in order:

    * ``status`` -- a run that is already queued or running will publish on its
      own, and re-pushing would start a second GPU session for work already
      happening. The daily task fires 17 minutes after the schedule, while a
      healthy run's first checkpoint is ~25 minutes in.
    * ``fresh`` -- today's overlay was published after the window; nothing to do.
    * ``due`` -- before today's window opens, yesterday's overlay is *expected*
      to be the newest one. The logon trigger fires every time the laptop comes
      back, so without this a 09:00 local logon (03:00 UTC) would re-push every
      single morning. Only a backlog older than one day is remediated early.
    """
    if status in IN_FLIGHT:
        return "noop"
    if fresh:
        return "noop"
    if not due and (age_days is None or age_days <= 1):
        return "noop"
    return "repush"


def kernel_status(kernel: str) -> str:
    """The kernel's current Kaggle status, or 'UNKNOWN'.

    Unlike the push and pull calls, this one works from the laptop -- Kaggle's
    API returns HTTP 403 only to datacenter IPs such as GitHub Actions'. A
    failure here is reported as UNKNOWN, which is treated as "not in flight",
    so a status hiccup cannot block remediation forever.
    """
    result = kaggle_cli("kernels", "status", kernel)
    text = f"{result.stdout or ''}{result.stderr or ''}"
    if result.returncode != 0:
        print(f"kernel status check failed (rc={result.returncode}): {text.strip()[:500]}")
    match = re.search(r"KernelWorkerStatus\.(\w+)", text)
    return match.group(1).upper() if match else "UNKNOWN"


def _positional_arity(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int | None:
    """Positional parameters of a function, or None for ``*args`` (unlimited)."""
    if node.args.vararg is not None:
        return None
    return len(node.args.posonlyargs) + len(node.args.args)


def _collect_signatures(
    tree: ast.AST,
) -> tuple[dict[str, int | None], set[str]]:
    """Map defined function names to their positional arity.

    ``None`` means ``*args`` (unlimited). A name defined with two different
    signatures is ambiguous: a method and a module-level function can share a
    name, and guessing there would produce false alarms, so those names are
    returned separately and skipped by the caller.
    """
    signatures: dict[str, int | None] = {}
    ambiguous: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        arity = _positional_arity(node)
        if node.name in signatures:
            if signatures[node.name] != arity:
                ambiguous.add(node.name)
        else:
            signatures[node.name] = arity
    return signatures, ambiguous


def _disagreeing_calls(
    tree: ast.AST,
    signatures: dict[str, int | None],
    ambiguous: set[str],
) -> list[str]:
    """Describe calls that pass more positional args than the callee accepts."""
    problems = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        name = node.func.id
        if name in ambiguous:
            continue
        limit = signatures.get(name)
        if limit is None:  # unknown, or *args
            continue
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            continue  # *xs can expand to any number
        if len(node.args) > limit:
            problems.append(
                f"line {node.lineno}: {name}() takes {limit} positional "
                f"argument(s) but is called with {len(node.args)}"
            )
    return problems


def _verify_internal_calls(notebook_source: str) -> None:
    """Reject a notebook whose call sites disagree with its own definitions.

    v60 shipped a ``fetch_pending_retry`` whose signature dropped ``shards``
    but whose body still passed it: ``fetch_pending(con, offset, shards)``. The
    notebook parsed, every string the guard looked for was present, and it ran
    on a GPU for 264s before raising ``name 'shards' is not defined`` at the
    first fetch. No test caught it because none called ``fetch_pending_retry``.

    No string check can see that. Parsing can: a call to a function defined in
    the same cell with more positional arguments than that function accepts is
    a bug, whatever the surrounding text looks like.
    """
    try:
        tree = ast.parse(notebook_source)
    except SyntaxError as exc:
        raise SystemExit(
            f"pulled notebook does not parse ({exc}) -- not pushing"
        ) from exc

    # name -> positional arity (None means *args, i.e. unlimited). Names with
    # two different signatures are skipped: a method and a module-level
    # function can share a name and guessing there would produce false alarms.
    signatures, ambiguous = _collect_signatures(tree)
    problems = _disagreeing_calls(tree, signatures, ambiguous)

    if problems:
        raise SystemExit(
            "pulled notebook has call sites that disagree with its own "
            "definitions (" + "; ".join(problems[:3]) + ") -- not pushing"
        )


def fix_and_verify_pulled(meta: dict, notebook_source: str) -> None:
    """Restore the working kernel metadata and verify the notebook source.

    The Kaggle schedule overwrites ``docker_image`` (to the CPU-only base
    image) and sometimes ``enable_gpu``/``machine_shape``. This restores them
    so the re-pushed kernel runs on CUDA with the write-token dataset.
    Refuses to push if the notebook source itself is degraded (missing
    find_token/upload_overlay, no known corpus-access strategy, or the anonymous
    hf:// glob that caused the v58 HTTP 429) -- those are code problems the
    watchdog cannot fix by re-pushing.
    """
    dirty = False
    for field, expected in REQUIRED_META.items():
        if meta.get(field) != expected:
            print(f"fixing metadata: {field} {meta.get(field)!r} -> {expected!r}")
            meta[field] = expected
            dirty = True
    if dirty:
        print("metadata restored to working configuration")

    for required in (
        "def find_token",
        "def upload_overlay",
        "def main",
        "CANDIDATE_LABELS",
        "UNION ALL BY NAME",
        "fetch_pending_retry",
        "no new rows",
    ):
        if required not in notebook_source:
            raise SystemExit(
                f"pulled notebook missing {required!r} -- not pushing degraded code"
            )

    # Corpus access has two acceptable shapes, because the watchdog must be able
    # to repair whichever notebook is currently deployed -- refusing the one that
    # is live would leave the system unable to self-heal during a rollout.
    #
    #   v60: download the 0.56 GB corpus once, then page a materialised backlog.
    #   v59: list shards once and read them over authenticated hf://.
    #
    # Both avoid the v58 failure below; v60 also avoids the resolver quota.
    mirrored = ("def download_corpus", "snapshot_download", "def build_pending")
    streamed = ("def corpus_shards", "TYPE HUGGINGFACE")
    if not (all(f in notebook_source for f in mirrored)
            or all(f in notebook_source for f in streamed)):
        raise SystemExit(
            "pulled notebook has no known corpus-access strategy (neither "
            f"{mirrored} nor {streamed}) -- not pushing degraded code"
        )

    # A stale call site survives every string check above. v60 passed all of
    # them and still raised NameError 84s into a GPU run.
    _verify_internal_calls(notebook_source)

    # A leaked token is ``hf_`` followed by a long run of alphanumerics (a real
    # token is 30+ chars). Matching the shape rather than one known literal
    # still catches the original leak after a rotate, while the notebook's
    # legitimate ``hf_hub_download`` / ``hf_token.txt`` have no such run and
    # must not trip this.
    if re.search(r"hf_[A-Za-z0-9]{20,}", notebook_source):
        raise SystemExit("pulled notebook still has hardcoded HF token -- not pushing")
    if "overlay_//file" in notebook_source:
        raise SystemExit("pulled notebook still has overlay_//file typo -- not pushing")
    if "SHARD_GLOBS" in notebook_source or "read_parquet([{globs}]" in notebook_source:
        # v58: DuckDB expands an hf:// glob with one tree-API call per
        # directory. This corpus has 540 of them, over Hugging Face's
        # 500-requests/300s anonymous budget, and the run died with HTTP 429
        # before translating a single row. Matched on the code (the SHARD_GLOBS
        # variable and the read_parquet call), not on the prose: the v59
        # docstring explains the bug and quotes the old glob on purpose.
        raise SystemExit(
            "pulled notebook still globs hf:// shards (540 tree-API calls -> "
            "HTTP 429) -- not pushing"
        )


def push_current_notebook(kernel: str, *, require_retranslate: bool = False) -> int:
    """Pull, restore metadata, verify and push the current notebook.

    Returns 0 when the push was accepted. Shared by both modes so the
    "``--accelerator`` queues for a GPU slot" behaviour and the notebook
    verification never diverge between them. ``require_retranslate`` adds a
    check that the forced re-translation patch is present -- drain mode is
    pointless if the notebook ignores the request file.
    """
    work = pathlib.Path(tempfile.mkdtemp(prefix="jmi_watchdog_local_"))
    result = kaggle_cli("kernels", "pull", kernel, "-p", str(work), "-m")
    if result.returncode != 0:
        print(f"pull failed: {(result.stderr or result.stdout).strip()[:300]}")
        return 1

    nb_path = next(work.glob("*.ipynb"), None)
    meta_path = work / "kernel-metadata.json"
    if nb_path is None or not meta_path.is_file():
        print(f"pull produced no notebook/metadata pair in {work}")
        return 1
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    source = "".join(
        "".join(cell.get("source", []))
        for cell in nb.get("cells", [])
        if cell.get("cell_type") == "code"
    )
    try:
        fix_and_verify_pulled(meta, source)
        if require_retranslate and RETRANSLATE_MARKER not in source:
            raise SystemExit(
                "pulled notebook is missing the forced re-translation patch "
                "(load_retranslate_keys) -- pushing it would ignore the request file"
            )
    except SystemExit as exc:
        print(f"verification refused the push: {exc}")
        return 1

    # Persist the fixed metadata so the push saves the working configuration.
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(
        "pushing the current notebook (uploads AND runs; "
        "--accelerator queues for a GPU slot)"
    )
    result = kaggle_cli("kernels", "push", "-p", str(work), "--accelerator", "NvidiaTeslaT4")
    for stream in (result.stdout, result.stderr):
        for line in stream.splitlines():
            if line.strip():
                print(f"   {line.strip()}")
    if result.returncode != 0:
        print("re-push FAILED -- the kernel stays dead until the next watchdog run")
        return 1
    return 0


def run_drain(args: argparse.Namespace) -> int:
    """The ``--drain-retranslate`` path: re-push while the request file exists."""
    credentials()  # preflight: fail before any network call if none are configured
    now = _dt.datetime.now(_dt.UTC)
    state = load_drain_state(args.state_file)
    pushes_done = int(state.get("pushes", 0))

    status = kernel_status(args.kernel)
    info = request_file_state()
    gap = minutes_since_last_push(state, now)

    print(f"kernel : {args.kernel}")
    print(f"kernel status: {status}")
    if info is None:
        print("refusing to act: overlay request file unreachable, cannot confirm state")
        return 1
    exists, size = info
    print(f"request file {REQUEST_FILE}: exists={exists} size={size} bytes")
    print(f"pushes so far: {pushes_done}/{args.max_pushes}")

    action = decide_drain(
        status,
        exists,
        size,
        minutes_since_last_push=gap,
        pushes_done=pushes_done,
        min_gap_minutes=args.min_gap_minutes,
        max_pushes=args.max_pushes,
    )
    print(f"action : {action}")

    if action == "noop_in_flight":
        print(f"nothing to do: a run is already {status.lower()} on Kaggle")
        return 0
    if action == "noop_done":
        print("nothing to do: the re-translation queue is drained")
        return 0
    if action == "stop_max":
        print(f"stopping: reached the {args.max_pushes}-push cap and the queue is "
              "still not empty; raise --max-pushes to spend more GPU windows")
        return 1
    if action == "noop_gap":
        print(f"nothing to do: {gap:.0f} min since the last push "
              f"(< {args.min_gap_minutes:.0f} min)")
        return 0

    if args.dry_run:
        print("--dry-run: would re-push the current notebook to re-queue a GPU run")
        return 1

    rc = push_current_notebook(args.kernel, require_retranslate=True)
    if rc != 0:
        return 1

    state["pushes"] = pushes_done + 1
    state["last_push"] = now.isoformat()
    save_drain_state(args.state_file, state)
    print(f"re-push accepted ({pushes_done + 1}/{args.max_pushes}); "
          "the run is queued for a GPU slot")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kernel", default=KERNEL)
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="report the staleness decision, but never push",
    )
    ap.add_argument(
        "--drain-retranslate",
        action="store_true",
        help="re-push while requests/retranslate.parquet still exists (drains a "
             "backfill over several 9-hour windows)",
    )
    ap.add_argument(
        "--min-gap-minutes",
        type=float,
        default=DRAIN_MIN_GAP.total_seconds() / 60.0,
        help="drain mode: minimum minutes between pushes (default: %(default)s)",
    )
    ap.add_argument(
        "--max-pushes",
        type=int,
        default=DRAIN_MAX_PUSHES,
        help="drain mode: stop after this many windows (default: %(default)s)",
    )
    ap.add_argument(
        "--state-file",
        type=pathlib.Path,
        default=DRAIN_STATE_FILE,
        help="drain mode: push-count/last-push state (default: %(default)s)",
    )
    args = ap.parse_args(argv)

    if args.drain_retranslate:
        return run_drain(args)

    credentials()  # preflight: fail before any network call if none are configured
    last_modified = hf_last_modified()
    status = kernel_status(args.kernel)
    fresh = overlay_is_fresh(last_modified)
    age = overlay_age_days(last_modified)
    due = schedule_due()
    action = decide(fresh, status, age, due)

    print(f"kernel : {args.kernel}")
    print(f"kernel status: {status}")
    overlay_seen = last_modified.isoformat() if last_modified else "unreachable"
    print(f"hf overlay last_modified: {overlay_seen}")
    print(f"overlay age: {age if age is not None else 'unknown'} day(s)")
    print(f"schedule window opened today at {SCHEDULE_UTC.isoformat()} UTC (due: {due})")
    print(f"overlay fresh: {fresh}")
    print(f"action : {action}")

    if action == "noop":
        if status in IN_FLIGHT:
            print(f"nothing to do: a run is already {status.lower()} on Kaggle")
        elif fresh:
            print("nothing to do: today's scheduled run already published translations")
        elif not due:
            print("nothing to do: today's schedule has not fired yet; "
                  "yesterday's overlay is expected")
        else:
            print("nothing to do")
        return 0

    if last_modified is None:
        print("refusing to re-push: hf unreachable, cannot confirm staleness")
        return 1

    if args.dry_run:
        print("--dry-run: would re-push the current notebook to re-queue a GPU run")
        return 1

    rc = push_current_notebook(args.kernel)
    if rc != 0:
        return 1

    # Exit 1 on purpose: the scheduled run still failed today, and the non-zero
    # exit code is the notification (Task Scheduler will show it as a failure).
    # The re-push is remediation, not a clean bill of health.
    print("re-push accepted; the run is queued for a GPU slot")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
