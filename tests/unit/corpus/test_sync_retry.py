"""P2.3: the pull no longer touches DuckDB or issues a HEAD per shard.

``sync_corpus_from_hf.count_remote_rows`` used to hand every shard to DuckDB's
``read_parquet(hf://...)``, which issues one HTTP HEAD per file and collapsed
into ``HTTP 429 Too Many Requests`` under normal Hub rate limits (observed on
2026-12-21, when the pull exited non-zero after a three-attempt retry ladder of
failing HEADs).

The replacement:

  * lists the corpus once with ``HfApi.list_repo_tree`` (paginated metadata,
    no per-shard requests),
  * reads each shard's Parquet footer with a single paced, retried Range GET,
  * persists completed counts to a JSONL cache so an interrupted pull resumes
    instead of restarting its footer pass, and
  * reuses cached counts for shards whose path, size and blob id are unchanged.

All decision logic is deliberately offline.
"""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import sys
import threading
import time

import huggingface_hub
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import requests

_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "sync_corpus_from_hf.py"


def _module():
    spec = importlib.util.spec_from_file_location("sync_corpus_from_hf", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_corpus_from_hf"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mod():
    return _module()


def _parquet_bytes(num_rows: int = 2) -> bytes:
    table = pa.table(
        {
            "source_job_id": [f"j{i}" for i in range(num_rows)],
            "posting_date": ["2026-12-22"] * num_rows,
            "title": ["x"] * num_rows,
        }
    )
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


class _FakeResponse:
    def __init__(self, status_code: int = 200, body: bytes = b"", headers: dict | None = None):
        self.status_code = status_code
        self.content = body
        self.headers = headers or {}
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            exc = requests.HTTPError(f"{self.status_code} Client Error")
            exc.response = self
            raise exc

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed_responses = 0

    def get(self, url, headers=None, timeout=None):
        response = self.responses.pop(0) if self.responses else _FakeResponse(404)
        self.calls.append({"url": url, "headers": headers, "timeout": timeout})
        if isinstance(response, BaseException):
            raise response
        if getattr(response, "closed", False):
            self.closed_responses += 1
        return response


def _footer_reads(rows_by_path: dict[str, int], *, failures: dict[str, BaseException] | None = None, track=None):
    def _reader(session, repo_id, path, **kwargs):
        if track is not None:
            track.append(path)
        if failures and path in failures:
            raise failures[path]
        return rows_by_path[path]

    return _reader


def test_no_shards_short_circuits(mod):
    assert mod.count_remote_rows([], "owner/repo") == {
        "shard_files": 0,
        "rows": None,
        "bytes": 0,
    }


def test_no_duckdb_and_no_head_requests(mod):
    """The whole point of P2.3: no HEAD-per-shard and no DuckDB at all."""
    source = _SCRIPT.read_text(encoding="utf-8")
    assert "import duckdb" not in source
    assert "from duckdb" not in source
    assert 'method="HEAD"' not in source
    assert "HEAD to" not in source


def test_shards_local_is_included_not_just_shards(mod, monkeypatch):
    files = [
        {"path": "shards/source=a/dt=2026-10-18/part-0.parquet", "bytes": 10},
        {"path": "shards_local/source=b/dt=2026-10-18/part-0.parquet", "bytes": 20},
        {"path": "state/ref.countries.parquet", "bytes": 99},
        {"path": "dumps/full.dump", "bytes": 99},
    ]
    monkeypatch.setattr(
        mod,
        "_read_remote_footer_rows",
        _footer_reads(
            {"shards/source=a/dt=2026-10-18/part-0.parquet": 3, "shards_local/source=b/dt=2026-10-18/part-0.parquet": 4}
        ),
    )
    result = mod.count_remote_rows(files, "owner/repo", workers=2, request_rate=0)
    assert result == {"shard_files": 2, "rows": 7, "bytes": 30}


def test_remote_footer_rows_reads_footer_via_one_range_get(mod):
    """A real Parquet file, read through a fake session that only handles Range."""
    payload = _parquet_bytes(num_rows=5)
    total = len(payload)

    class _RangeOnly:
        def __init__(self):
            self.calls = []

        def get(self, url, headers=None, timeout=None):
            self.calls.append(headers)
            value = headers.get("Range")
            assert value.startswith("bytes=")
            if value == f"bytes=-{mod.FOOTER_PROBE_BYTES}":
                # Suffix range: serve exactly the trailer bytes with a 206.
                body = payload[-min(mod.FOOTER_PROBE_BYTES, total) :]
                return _FakeResponse(206, body, {"Content-Range": f"bytes {total - len(body)}-{total - 1}/{total}"})
            return _FakeResponse(404)

    session = _RangeOnly()
    assert mod._read_remote_footer_rows(session, "owner/repo", "shards/source=a/dt=2026-12-22/part-0.parquet") == 5
    assert len(session.calls) == 1


def test_remote_footer_rows_second_exact_range_when_footer_larger_than_probe(mod):
    """A footer larger than the probe needs one exact-range follow-up request."""
    payload = _parquet_bytes(num_rows=9)
    total = len(payload)
    # -- simulate a CDN that honours Range but whose first suffix is too short:
    #    serve only the trailing 16 bytes, so the parser must fetch the rest.
    trailer = payload[-16:]

    class _TwoStage:
        def __init__(self):
            self.calls = 0

        def get(self, url, headers=None, timeout=None):
            self.calls += 1
            value = headers.get("Range")
            if self.calls == 1:
                assert value == f"bytes=-{mod.FOOTER_PROBE_BYTES}"
                return _FakeResponse(206, trailer, {"Content-Range": f"bytes {total - 16}-{total - 1}/{total}"})
            assert value.startswith("bytes=")
            start, end = (int(x) for x in value.removeprefix("bytes=").split("-"))
            return _FakeResponse(206, payload[start : end + 1], {"Content-Range": f"bytes {start}-{end}/{total}"})

    session = _TwoStage()
    assert mod._read_remote_footer_rows(session, "owner/repo", "shards/source=a/dt=2026-12-22/part-0.parquet") == 9
    assert session.calls == 2


def test_header_ignoring_server_returns_full_body_ok(mod):
    payload = _parquet_bytes(num_rows=4)

    class _FullBody:
        def get(self, url, headers=None, timeout=None):
            return _FakeResponse(200, payload)

    assert mod._read_remote_footer_rows(_FullBody(), "owner/repo", "p.parquet") == 4


def test_truncated_non_parquet_rejected(mod):
    with pytest.raises(ValueError, match="PAR1"):
        mod.parse_footer(b"not parquet at all")
    with pytest.raises(ValueError, match="truncated"):
        mod.parse_footer(_parquet_bytes()[-8:])


def test_content_range_total(mod):
    assert mod._content_range_total("bytes 5027-70562/70563") == 70563
    assert mod._content_range_total("bytes 0-1/*") is None
    assert mod._content_range_total(None) is None


class TestHttpRetry:
    def test_429_honours_retry_after_then_succeeds(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)
        session = _FakeSession([_FakeResponse(429, headers={"Retry-After": "3"}), _FakeResponse(200, b"ok")])
        response = mod._get_with_retry(session, "https://x/f", attempts=3)
        assert response.content == b"ok"
        assert len(session.calls) == 2
        assert sleeps == [3.0]

    def test_5xx_is_retried_with_exponential_backoff(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)
        session = _FakeSession([_FakeResponse(503), _FakeResponse(200, b"ok")])
        assert mod._get_with_retry(session, "https://x/f", attempts=3).status_code == 200
        assert len(session.calls) == 2
        assert sleeps and sleeps[0] == 2.0

    def test_persistent_429_raises_after_attempts(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)
        session = _FakeSession([_FakeResponse(429, headers={"Retry-After": "1"})] * 3)
        with pytest.raises(requests.HTTPError, match="429"):
            mod._get_with_retry(session, "https://x/f", attempts=3)
        assert len(session.calls) == 3
        assert sleeps == [1.0, 1.0]

    def test_404_is_not_retried(self, mod, monkeypatch):
        monkeypatch.setattr(mod.time, "sleep", lambda _: None)
        session = _FakeSession([_FakeResponse(404)])
        with pytest.raises(requests.HTTPError):
            mod._get_with_retry(session, "https://x/f", attempts=3)
        assert len(session.calls) == 1

    def test_connection_error_is_retried(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)
        session = _FakeSession([requests.ConnectionError("refused"), _FakeResponse(200, b"ok")])
        assert mod._get_with_retry(session, "https://x/f", attempts=3).content == b"ok"
        assert len(session.calls) == 2
        assert sleeps and sleeps[0] > 0

    def test_pacer_spaces_requests(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)
        pacer = mod.RequestPacer(1000.0)
        pacer.wait()
        pacer.wait()
        assert len(sleeps) == 1 and sleeps[0] > 0

    def test_pacer_defer_holds_everyone_back(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)
        pacer = mod.RequestPacer(1000.0)
        pacer.defer(2.5)
        assert len(sleeps) == 0  # defer itself sleeps nothing...
        pacer.wait()  # ...the next wait does
        assert sleeps and abs(sum(sleeps) - 2.5) < 0.2


class _Node:
    def __init__(self, path, size, blob_id=None):
        self.path = path
        self.size = size
        self.blob_id = blob_id
        self.lfs = None


class _HfErr(requests.HTTPError):
    def __init__(self, status, headers=None):
        super().__init__(f"HTTP {status}")
        response_type = type("_RResponse", (), {"status_code": status, "headers": dict(headers or {})})
        self.response = response_type()


class TestRemoteFilesTreeListing:
    def test_lists_the_tree_and_maps_sizes_and_blob_ids(self, mod, monkeypatch):
        class _Api:
            def __init__(self):
                self.calls = 0

            def list_repo_tree(self, repo_id, repo_type=None, recursive=False):
                self.calls += 1
                assert repo_type == "dataset"
                assert recursive is True
                return [
                    _Node("shards/source=a/dt=2026-12-22/part-0.parquet", 100, "ablob"),
                    _Node("state/ref.countries.parquet", 42),
                    _Node("shards", None),  # a folder: no size, must be skipped
                ]

        api = _Api()
        monkeypatch.setattr(huggingface_hub, "HfApi", lambda token=None: api)
        files = mod.remote_files("owner/repo", "tok")
        assert api.calls == 1
        assert {"path": "shards/source=a/dt=2026-12-22/part-0.parquet", "bytes": 100, "blob_id": "ablob"} in files
        assert {"path": "state/ref.countries.parquet", "bytes": 42} in files
        assert len(files) == 2

    def test_429_on_listing_is_retried_with_retry_after(self, mod, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(mod.time, "sleep", sleeps.append)

        class _Api:
            def __init__(self):
                self.calls = 0

            def list_repo_tree(self, repo_id, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise _HfErr(429, {"Retry-After": "2"})
                return [_Node("shards/source=a/dt=2026-12-22/part-0.parquet", 5)]

        monkeypatch.setattr(huggingface_hub, "HfApi", lambda token=None: _Api())
        files = mod.remote_files("owner/repo", "tok")
        assert len(files) == 1
        assert sleeps == [2.0]

    def test_4xx_other_than_429_is_not_retried(self, mod, monkeypatch):
        monkeypatch.setattr(mod.time, "sleep", lambda _: (_ for _ in ()).throw(AssertionError("must not sleep")))

        class _Api:
            def list_repo_tree(self, repo_id, **kwargs):
                raise _HfErr(401)

        monkeypatch.setattr(huggingface_hub, "HfApi", lambda token=None: _Api())
        with pytest.raises(_HfErr):
            mod.remote_files("owner/repo", "tok")


class TestFooterResumeCache:
    def test_load_ignores_torn_tail_and_bad_lines(self, mod, tmp_path):
        cache = tmp_path / "footer_rows.jsonl"
        cache.write_text(
            '{"path":"a","bytes":10,"rows":3}\n'
            '{"path":"b","bytes":20,"rows":9}\n'
            '{"path":"torn","bytes":3, "rows"\n'
            "garbage\n",
            encoding="utf-8",
        )
        entries = mod._load_footer_cache(cache)
        assert entries["a"] == {"bytes": 10, "rows": 3}
        assert entries["b"] == {"bytes": 20, "rows": 9}
        assert "torn" not in entries

    def test_entry_matches_size_and_blob_id(self, mod):
        file_entry = {"path": "a", "bytes": 10, "blob_id": "x"}
        assert mod._cache_entry_matches({"bytes": 10, "rows": 3, "blob_id": "x"}, file_entry)
        assert not mod._cache_entry_matches({"bytes": 10, "rows": 3, "blob_id": "y"}, file_entry)
        assert not mod._cache_entry_matches({"bytes": 11, "rows": 3}, file_entry)
        assert not mod._cache_entry_matches(None, file_entry)

    def test_count_is_resumable_after_a_failed_shard(self, mod, monkeypatch, tmp_path):
        cache = tmp_path / "footer_rows.jsonl"
        paths = [f"shards/source=s{i}/dt=2026-10-18/part-0.parquet" for i in range(3)]
        files = [{"path": p, "bytes": 10} for p in paths]
        rows = {paths[0]: 3, paths[1]: 4, paths[2]: 5}
        seen: list[str] = []
        monkeypatch.setattr(
            mod,
            "_read_remote_footer_rows",
            _footer_reads(rows, failures={paths[2]: RuntimeError("boom")}, track=seen),
        )
        with pytest.raises(RuntimeError, match="could not read 1 of 3"):
            mod.count_remote_rows(files, "owner/repo", workers=2, request_rate=0, cache_path=cache)
        assert cache.exists()
        persisted = [json.loads(line) for line in cache.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(persisted) == 2
        assert {e["rows"] for e in persisted} == {3, 4}

        # The failed shard is retried; the two successes come from the cache.
        seen.clear()
        monkeypatch.setattr(mod, "_read_remote_footer_rows", _footer_reads(rows, track=seen))
        result = mod.count_remote_rows(files, "owner/repo", workers=2, request_rate=0, cache_path=cache)
        assert result["rows"] == 12
        assert seen == [paths[2]]
        assert sorted(e["path"] for e in map(json.loads, cache.read_text(encoding="utf-8").splitlines())) == paths

    def test_count_is_resumable_after_keyboard_interrupt(self, mod, monkeypatch, tmp_path):
        cache = tmp_path / "footer_rows.jsonl"
        paths = [f"shards/source=s{i}/dt=2026-10-18/part-0.parquet" for i in range(2)]
        files = [{"path": p, "bytes": 10} for p in paths]
        rows = {paths[0]: 3, paths[1]: 4}
        seen: list[str] = []
        failures = {paths[1]: KeyboardInterrupt()}

        def _reader(session, repo_id, path, **kwargs):
            seen.append(path)
            if path in failures:
                raise failures[path]
            return rows[path]

        monkeypatch.setattr(mod, "_read_remote_footer_rows", _reader)
        with pytest.raises(KeyboardInterrupt):
            mod.count_remote_rows(files, "owner/repo", workers=1, request_rate=0, cache_path=cache)
        assert cache.exists(), "completed footers must be checkpointed even when interrupted"
        assert seen[0] in rows
        persisted = [json.loads(line) for line in cache.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert persisted and persisted[0]["path"] == seen[0]

        seen.clear()
        monkeypatch.setattr(mod, "_read_remote_footer_rows", _footer_reads(rows, track=seen))
        result = mod.count_remote_rows(files, "owner/repo", workers=1, request_rate=0, cache_path=cache)
        assert result["rows"] == 7
        assert seen == [paths[1]], "only the shard interrupted mid-read should be re-fetched"

    def test_cache_reused_for_unchanged_shard_size_change_forces_reread(self, mod, monkeypatch, tmp_path):
        cache = tmp_path / "footer_rows.jsonl"
        cache.write_text(
            '{"path":"shards/source=a/dt=2026-10-18/part-0.parquet","bytes":10,"rows":3,"blob_id":"x"}\n',
            encoding="utf-8",
        )
        path_a = "shards/source=a/dt=2026-10-18/part-0.parquet"
        path_b = "shards/source=b/dt=2026-10-18/part-0.parquet"
        files = [
            {"path": path_a, "bytes": 10, "blob_id": "y"},  # blob changed -> stale cache
            {"path": path_b, "bytes": 20},  # never cached
        ]
        seen: list[str] = []
        monkeypatch.setattr(mod, "_read_remote_footer_rows", _footer_reads({path_a: 3, path_b: 42}, track=seen))
        result = mod.count_remote_rows(files, "owner/repo", workers=1, request_rate=0, cache_path=cache)
        assert result["rows"] == 45
        assert set(seen) == {path_a, path_b}
        persisted = cache.read_text(encoding="utf-8").splitlines()
        assert len(persisted) == 2  # compacted to the two live shards


def test_bounded_concurrency(mod, monkeypatch):
    paths = [f"shards/source=s{i}/dt=2026-10-18/part-0.parquet" for i in range(12)]
    files = [{"path": p, "bytes": 10} for p in paths]
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def _slow(session, repo_id, path, **kwargs):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.03)
        with lock:
            state["active"] -= 1
        return 1

    monkeypatch.setattr(mod, "_read_remote_footer_rows", _slow)
    result = mod.count_remote_rows(files, "owner/repo", workers=3, request_rate=0)
    assert result["rows"] == 12
    assert state["max"] <= 3
    assert state["max"] >= 2, "expected the pool to actually run concurrently"


class TestMainPullFlow:
    def test_main_writes_manifest_and_passes_cache_path(self, mod, monkeypatch, tmp_path):
        seen: dict = {}

        def _count(files, repo_id, **kwargs):
            seen.update(kwargs)
            return {"shard_files": 1, "rows": 7, "bytes": 100}

        monkeypatch.setattr(mod, "resolve_token", lambda explicit, token_file: "tok")
        monkeypatch.setattr(
            mod,
            "remote_files",
            lambda repo_id, token: [{"path": "shards/source=a/dt=2026-10-18/part-0.parquet", "bytes": 100}],
        )
        monkeypatch.setattr(mod, "count_remote_rows", _count)
        rc = mod.main(
            [
                "--repo",
                "owner/repo",
                "--token-file",
                str(tmp_path / "missing.txt"),
                "--dest",
                str(tmp_path),
                "--skip-dumps",
            ]
        )
        assert rc == 0
        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["shards"]["rows"] == 7
        assert seen["cache_path"] == tmp_path / "footer_rows.jsonl"
        assert seen["workers"] == mod.FOOTER_CONCURRENCY

    def test_main_returns_1_when_count_fails(self, mod, monkeypatch, tmp_path):
        monkeypatch.setattr(mod, "resolve_token", lambda explicit, token_file: "tok")
        monkeypatch.setattr(mod, "remote_files", lambda repo_id, token: [])
        monkeypatch.setattr(mod, "count_remote_rows", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429")))
        rc = mod.main(
            [
                "--repo",
                "owner/repo",
                "--token-file",
                str(tmp_path / "missing"),
                "--dest",
                str(tmp_path),
                "--skip-dumps",
            ]
        )
        assert rc == 1
