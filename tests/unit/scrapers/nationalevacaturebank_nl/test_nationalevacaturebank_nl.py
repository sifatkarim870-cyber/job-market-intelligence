"""Direct unit tests for the nationalevacaturebank_nl scraper package (Phase 2A.2).

Generated from verified behavior of the real code and model schema. These
tests intentionally do NOT assert site-specific payload content -- live-site
behavior is covered by the Phase 2A canaries.
"""

from __future__ import annotations

import importlib
import json
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[4]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))


def _parser():
    mod = importlib.import_module("job_market_intel.scrapers.nationalevacaturebank_nl.parser")
    cls = next(getattr(mod, n) for n in dir(mod) if n.endswith("Parser"))
    return cls()


def _raw_cls():
    models = importlib.import_module("job_market_intel.scrapers.nationalevacaturebank_nl.models")
    return getattr(models, next(n for n in dir(models) if n.startswith("Raw")))


def test_parser_module_is_importable():
    mod = importlib.import_module("job_market_intel.scrapers.nationalevacaturebank_nl.parser")
    assert any(n.endswith("Parser") for n in dir(mod))


def test_package_files_exist():
    d = REPO / "src" / "job_market_intel" / "scrapers" / "nationalevacaturebank_nl"
    for required in ("client.py", "config.py", "models.py", "parser.py", "pipeline.py"):
        assert (d / required).exists(), f"missing {required}"


def test_runner_and_registry_wiring():
    runner = REPO / "scripts" / "run_nationalevacaturebank_nl_scraper.py"
    assert runner.exists(), f"missing runner {runner}"
    reg = json.loads((REPO / "config" / "sources.json").read_text(encoding="utf-8"))
    entries = reg if isinstance(reg, list) else reg.get("sources", [])
    assert any(e.get("code") == "nationalevacaturebank_nl" for e in entries), "{pkg} missing from config/sources.json"


def test_empty_model_rejected_and_minimal_required_fields_construct():
    raw = _raw_cls()
    if not ["source_job_id", "title"]:
        pytest.skip("model has no required fields")
    with pytest.raises((TypeError, ValueError)):
        raw()
    obj = raw(source_job_id="job-1", title="sample")
    assert obj is not None


def test_parse_jobs_empty_input_is_tolerated():
    import inspect

    parser = _parser()
    if not hasattr(parser, "parse_jobs"):
        pytest.skip("parser has no parse_jobs")
    sig = inspect.signature(parser.parse_jobs)
    params = [p for p in sig.parameters if p != "self"]
    if "self" in params:
        params.remove("self")
    call_args = {}
    for p in params:
        ann = sig.parameters[p].annotation
        ann_str = str(ann)
        if "dict" in ann_str:
            call_args[p] = None if "Optional" in ann_str else {}
        else:
            call_args[p] = []
    result = parser.parse_jobs(**call_args)
    assert list(result) == []
