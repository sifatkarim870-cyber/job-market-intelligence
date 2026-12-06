"""Upgrade the Kaggle translation kernel: 1.3B model, token-aware chunking, beams.

What this fixes
---------------
The production translation lives in the Kaggle kernel
``mskarim870/jmi-translate-hf`` as a single notebook cell that writes
``jmi_worker.py`` to disk from an embedded string literal. That worker was the
source of the two measured quality failures:

1. **Truncation (~34% of sampled descriptions).** ``chunk_text`` sliced by
   *characters* (``text[i:i + 800]``) and then the tokenizer was called with
   ``truncation=True, max_length=512``. For CJK, 800 characters tokenize to
   well over 512 tokens, so the tail was dropped and Chinese output came back
   at roughly half length. Fixed by chunking on the tokenizer's own token
   count (``MAX_TOKENS = 512``).
2. **Repetition loops (~13%).** Greedy decoding (``num_beams=1``) fell into
   loops (Vietnamese and French were worst). Fixed with ``num_beams=4``,
   ``no_repeat_ngram_size=3`` and ``length_penalty=1.0``.

The model itself moves 600M -> 1.3B (the smallest NLLB that materially
reduces both failure rates). 1.3B with 4 beams does not fit a T4 at the old
``BATCH=64``, so the batch is reduced.

Staging
-------
The change is deployable in the order it was validated:

    --stage model        only the 1.3B weights (and the batch shrink they need)
    --stage chunk-decode only the chunking + decoding fixes (keeps the model)
    --stage all          both (the default)

The script is idempotent: re-running it after a stage only applies what is
still missing, so ``model`` then ``all`` is safe.

Safety
------
* Dry run by default; ``--push`` uploads AND runs the kernel on Kaggle.
* ``--notebook PATH`` patches a local ``.ipynb`` in place (no pull, no push) --
   this is how the change is tested offline against
   ``logs/kaggle_last/meta/jmi-translate-hf.ipynb`` without credentials.
* The live notebook is backed up before it is touched.
* Refuses to upload if the embedded worker does not compile, if a required
   function disappeared, or if any expected replacement did not land exactly
   once (a live-notebook drift stops the patch rather than half-applying it).

Usage:
    python scripts/patch_kaggle_translation_quality.py                       # dry run, all
    python scripts/patch_kaggle_translation_quality.py --stage model         # dry run, model only
    python scripts/patch_kaggle_translation_quality.py --push --stage all
    python scripts/patch_kaggle_translation_quality.py --notebook logs/kaggle_last/meta/jmi-translate-hf.ipynb
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

#: Live kernel (matches scripts/kaggle_watchdog_local.py and the pulled
#: kernel-metadata.json, NOT the stale "nllb-translate" id in the older
#: patch_kaggle_runtime_fixes.py).
KERNEL = "mskarim870/jmi-translate-hf"

MODEL_OLD = "facebook/nllb-200-distilled-600M"
MODEL_NEW = "facebook/nllb-200-distilled-1.3B"

#: Detects the embedded worker literal by two model-agnostic lines, so the
#: script also recognises an already-partially-patched notebook.
_WORKER_MARKERS = ('MODEL = "facebook/nllb-200-distilled-', "def translate_shard(")

OLD_CHUNK_FN = '''def chunk_text(text):
    text = clean_text(text)
    return [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or [""]
'''

NEW_CHUNK_BLOCK = '''def _n_tokens(tok, text):
    return len(tok(text)["input_ids"])


def _hard_split(tok, piece):
    out, current = [], ""
    for word in piece.split(" "):
        cand = f"{current} {word}".strip() if current else word
        if _n_tokens(tok, cand) <= MAX_TOKENS:
            current = cand
            continue
        if current:
            out.append(current)
            current = ""
        if _n_tokens(tok, word) > MAX_TOKENS:
            start = 0
            while start < len(word):
                lo, hi, best = start + 1, len(word), start + 1
                while lo <= hi:
                    mid = (lo + hi) // 2
                    if _n_tokens(tok, word[start:mid]) <= MAX_TOKENS:
                        best = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                out.append(word[start:best])
                start = best
        else:
            current = word
    if current:
        out.append(current)
    return [c for c in out if c]


def chunk_text(tok, text):
    """Sentence-preferring, token-bounded chunks (mirrors split_into_token_chunks).

    The old text[i:i + CHUNK] slicing was character-bounded; on CJK it overran
    NLLB's 512-token window, the tokenizer's truncation=True then dropped the
    tail, and the measured Chinese output came back at roughly half length.
    Sizing by the tokenizer's own count is the fix.
    """
    text = clean_text(text)
    if not text:
        return [""]
    pieces = [p.strip() for p in re.split(r"(?<=[\u3002\uff01\uff1f.!?;])\\s+|\\n{2,}", text)
              if p.strip()]
    if not pieces:
        pieces = [text]
    chunks, current = [], ""
    for piece in pieces:
        if _n_tokens(tok, piece) > MAX_TOKENS:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_hard_split(tok, piece))
            continue
        cand = f"{current} {piece}".strip() if current else piece
        if _n_tokens(tok, cand) <= MAX_TOKENS:
            current = cand
        else:
            if current:
                chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return [c for c in chunks if c] or [""]
'''

CHUNK_CALLSITE_OLD = """            for c in chunk_text(r["text"]):
                by_lang.setdefault((flores, (r["lang"] or "").lower()), []).append((c, idx))"""
CHUNK_CALLSITE_NEW = """            tok.src_lang = flores
            for c in chunk_text(tok, r["text"]):
                by_lang.setdefault((flores, (r["lang"] or "").lower()), []).append((c, idx))"""

GEN_OLD = """                    gen = model.generate(**enc, forced_bos_token_id=eng,
                                         num_beams=1, max_new_tokens=MAX_NEW)"""
GEN_NEW = """                    gen = model.generate(**enc, forced_bos_token_id=eng,
                                         num_beams=NUM_BEAMS, max_new_tokens=MAX_NEW,
                                         length_penalty=1.0, no_repeat_ngram_size=3,
                                         early_stopping=True)"""

GEN_RETRY_OLD = """                        gen = model.generate(**enc, forced_bos_token_id=eng,
                                             num_beams=2, max_new_tokens=MAX_NEW)"""
GEN_RETRY_NEW = """                        gen = model.generate(**enc, forced_bos_token_id=eng,
                                             num_beams=2, max_new_tokens=MAX_NEW,
                                             length_penalty=1.0, no_repeat_ngram_size=3,
                                             early_stopping=True)"""

#: Required top-level defs in the embedded worker, checked before upload.
REQUIRED_WORKER_DEFS = {"chunk_text", "clean_text", "load", "translate_shard"}


def kaggle(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "kaggle", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# ---------------------------------------------------------------------------
# Embedded-worker extraction / re-embedding
# ---------------------------------------------------------------------------


def _find_worker_literal(code: str) -> ast.Constant:
    """Locates the ``write_text("...")`` literal that becomes jmi_worker.py."""
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if all(marker in node.value for marker in _WORKER_MARKERS):
                return node
    raise SystemExit("could not find the embedded jmi_worker source literal")


def _replace_once(src: str, old: str, new: str, label: str) -> str:
    count = src.count(old)
    if count != 1:
        raise SystemExit(f"expected exactly 1 {label!r} anchor, found {count}")
    return src.replace(old, new, 1)


def _set_constant(src: str, name: str, value: str) -> str:
    """Sets ``name = value`` on its own line, inserting after MODEL if absent."""
    pattern = re.compile(rf"(?m)^{re.escape(name)} = .*$")
    if pattern.search(src):
        return pattern.sub(f"{name} = {value}", src, count=1)
    anchor = re.search(r"(?m)^MODEL = .*$", src)
    if not anchor:
        raise SystemExit(f"cannot insert {name}: no MODEL line to anchor on")
    return src[: anchor.end()] + f"\n{name} = {value}" + src[anchor.end() :]


def patch_worker(worker: str, stage: str) -> str:
    """Applies the requested stage to the embedded worker source."""
    upgrade_model = stage in ("model", "all")
    upgrade_quality = stage in ("chunk-decode", "all")

    if upgrade_model and MODEL_OLD in worker:
        worker = _replace_once(worker, MODEL_OLD, MODEL_NEW, "model id")

    if upgrade_quality:
        # 1. Token-aware chunking replaces the character slicing.
        if "MAX_TOKENS = " not in worker:
            worker = re.sub(r"(?m)^CHUNK = .*\n", "", worker, count=1)
            worker = _replace_once(
                worker,
                OLD_CHUNK_FN,
                NEW_CHUNK_BLOCK,
                "chunk_text function",
            )
            worker = _replace_once(worker, CHUNK_CALLSITE_OLD, CHUNK_CALLSITE_NEW, "chunk call")
            worker = _set_constant(worker, "MAX_TOKENS", "512")
            worker = _replace_once(
                worker,
                "truncation=True, max_length=512)",
                "truncation=True, max_length=MAX_TOKENS)",
                "encoder max_length",
            )
        # 2. Decoding: beams + no-repeat + length normalization.
        if "NUM_BEAMS = " not in worker:
            worker = _set_constant(worker, "NUM_BEAMS", "4")
            worker = _replace_once(worker, GEN_OLD, GEN_NEW, "main generate call")
            worker = _replace_once(worker, GEN_RETRY_OLD, GEN_RETRY_NEW, "retry generate call")

    if upgrade_quality:
        worker = _set_constant(worker, "MAX_NEW", "512")
        worker = _set_constant(worker, "BATCH", "16")
    elif upgrade_model:
        # 1.3B at beam 1 still needs a smaller slice than 600M did.
        worker = _set_constant(worker, "BATCH", "32")

    return worker


def sanity(worker: str) -> None:
    """Refuses to deploy a worker that lost a function or stopped compiling."""
    defined = set(re.findall(r"(?m)^def\s+(\w+)", worker))
    missing = REQUIRED_WORKER_DEFS - defined
    if missing:
        raise SystemExit(f"worker missing {sorted(missing)}; refusing to push")
    try:
        compile(worker, "jmi_worker", "exec")
    except SyntaxError as exc:
        raise SystemExit(f"patched worker does not compile: {exc}") from exc


# ---------------------------------------------------------------------------
# Notebook round-trip
# ---------------------------------------------------------------------------


def _extract_cell_source(nb: dict) -> tuple[int, str, bool]:
    """Returns (cell_index, joined source, was_list) for the code cell."""
    for index, cell in enumerate(nb.get("cells", [])):
        if cell.get("cell_type") != "code":
            continue
        source = cell.get("source", "")
        was_list = isinstance(source, list)
        joined = "".join(source) if was_list else source
        if "def translate_shard(" in joined:
            return index, joined, was_list
    raise SystemExit("no code cell containing the translation worker was found")


def patch_notebook(nb_path: pathlib.Path, stage: str) -> tuple[str, str]:
    """Patches the notebook in place; returns (old_worker, new_worker)."""
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    index, code, was_list = _extract_cell_source(nb)

    node = _find_worker_literal(code)
    old_worker = node.value
    new_worker = patch_worker(old_worker, stage)
    sanity(new_worker)

    if new_worker == old_worker:
        return old_worker, new_worker

    segment = ast.get_source_segment(code, node)
    if segment is None:
        raise SystemExit("could not recover the source text of the worker literal")
    new_code = _replace_once(
        code, segment, json.dumps(new_worker), "worker literal"
    )
    # The whole cell must still parse before anything is written.
    compile(new_code, "notebook_cell", "exec")

    nb["cells"][index]["source"] = [new_code] if was_list else new_code
    nb_path.write_text(json.dumps(nb, indent=1), encoding="utf-8")
    return old_worker, new_worker


def _summarize(old_worker: str, new_worker: str, stage: str) -> None:
    def line(src: str, name: str) -> str:
        match = re.search(rf"(?m)^{name} = .*$", src)
        return match.group(0) if match else f"{name} = <absent>"

    print(f"stage: {stage}")
    for name in ("MODEL", "BATCH", "MAX_TOKENS", "MAX_NEW", "NUM_BEAMS"):
        print(f"   {name}: {line(old_worker, name)}  ->  {line(new_worker, name)}")
    print(f"   token-aware chunk_text: {'def chunk_text(tok, text)' in new_worker}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stage", choices=("model", "chunk-decode", "all"), default="all")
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
        path = args.notebook
        if not path.is_file():
            raise SystemExit(f"notebook not found: {path}")
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copyfile(path, backup)
        old_worker, new_worker = patch_notebook(path, args.stage)
        _summarize(old_worker, new_worker, args.stage)
        if new_worker == old_worker:
            print("already up to date; nothing to do")
        else:
            print(f"patched {path} (backup: {backup.name})")
        return 0

    work = pathlib.Path(tempfile.mkdtemp(prefix="jmi_trans_quality_"))
    result = kaggle("kernels", "pull", KERNEL, "-p", str(work), "-m")
    if result.returncode != 0:
        raise SystemExit(f"pull failed: {result.stderr.strip()[:300]}")
    nb = next(iter(work.glob("*.ipynb")))
    shutil.copyfile(nb, nb.with_suffix(".ipynb.bak"))
    print(f"pulled {nb.name} ({nb.stat().st_size:,} bytes)")

    old_worker, new_worker = patch_notebook(nb, args.stage)
    _summarize(old_worker, new_worker, args.stage)
    if new_worker == old_worker:
        print("already up to date; nothing to do")
        return 0
    print(f"patched notebook ({nb.stat().st_size:,} bytes)")

    if not args.push:
        print("\n--dry run (default): nothing uploaded. Re-run with --push to deploy.")
        return 0

    print("\npushing (uploads AND runs)")
    result = kaggle("kernels", "push", "-p", str(work), "-t", str(args.timeout))
    print(f"   exit={result.returncode}")
    for stream in (result.stdout, result.stderr):
        for line in stream.splitlines():
            if line.strip():
                print(f"   {line.strip()}")
    return 0 if result.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
