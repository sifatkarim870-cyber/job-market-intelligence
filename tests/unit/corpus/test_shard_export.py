"""tests/unit/corpus/test_shard_export.py

The shard export is the one piece of this project where a silent mismatch would
be invisible: a column list that disagrees with the SELECT writes a Parquet file
whose values are shifted one column left, and nothing errors -- the file is still
valid Parquet, just wrong. So the agreement is asserted directly.

Also covers the two Arrow behaviours the exporter depends on, both of which bit
during the first real export:
  * an all-NULL column must become a typed (string) column, not Arrow's "null"
    type, or a later ``::VARCHAR`` cast on the union of shards fails;
  * a row of the wrong width must raise rather than be padded.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from job_market_intel.corpus.shard_export import (
    SHARD_COLUMNS,
    SHARD_SELECT,
    CorpusSettings,
    export_source,
    export_source_local,
    fetch_rows,
    to_arrow,
)


def _select_aliases() -> list[str]:
    """Top-level SELECT aliases, in order, from the shard query."""
    head = SHARD_SELECT.split("FROM core.jobs", 1)[0]
    # Drop `--` line comments first: the CASE expression above carries an
    # explanatory comment, and a naive comma split would read the comment text
    # as if it were columns.
    lines = [ln.split("--", 1)[0] for ln in head.splitlines()]
    head = "\n".join(lines)
    aliases: list[str] = []
    depth = 0
    current = ""
    for ch in head:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            aliases.append(current)
            current = ""
        else:
            current += ch
    aliases.append(current)
    cleaned = []
    for part in aliases:
        text = part.strip()
        if not text or text.upper() == "SELECT":
            continue
        alias = text.split(" AS ")[-1].strip().lower()
        cleaned.append(alias.split(".")[-1])  # drop the s./d./j. qualifier
    return cleaned


def test_shard_columns_match_the_select() -> None:
    assert _select_aliases() == [c.lower() for c in SHARD_COLUMNS]


def _row(**overrides: object) -> tuple:
    row = [None] * len(SHARD_COLUMNS)
    row[SHARD_COLUMNS.index("source_job_id")] = "12345"
    row[SHARD_COLUMNS.index("source_code")] = "glints"
    row[SHARD_COLUMNS.index("posting_date")] = "2026-10-01"
    for key, value in overrides.items():
        row[SHARD_COLUMNS.index(key)] = value
    return tuple(row)


def test_to_arrow_shapes_a_row_and_stamps_origin() -> None:
    table = to_arrow([_row(title_original="Backend Engineer")], origin="ci")
    assert table.num_rows == 1
    assert table.column_names == [*SHARD_COLUMNS, "origin"]
    assert table.column("origin")[0].as_py() == "ci"
    assert table.column("title_original")[0].as_py() == "Backend Engineer"


def test_to_arrow_types_an_all_null_column_as_string() -> None:
    # country_code is NULL for every row of some sources; Arrow would infer the
    # unusable "null" type and a later cast on the shard union would fail.
    table = to_arrow([_row(), _row()], origin="local")
    assert table.column("country_code").type == pa.string()
    assert table.column("country_code").null_count == 2


def test_to_arrow_rejects_a_row_of_the_wrong_width() -> None:
    with pytest.raises(ValueError, match="expected"):
        to_arrow([("only-one-column",)], origin="ci")  # type: ignore[arg-type]


class _FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class _FakeConn:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows
        self.sql = ""
        self.params: dict = {}

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execute(self, sql: object, params: dict) -> _FakeResult:
        self.sql = str(sql)
        self.params = params
        return _FakeResult(self.rows)


class _FakeEngine:
    def __init__(self, rows: list[tuple]) -> None:
        self.conn = _FakeConn(rows)

    def connect(self) -> _FakeConn:
        return self.conn


def test_fetch_rows_returns_the_newest_exported_timestamp() -> None:
    """The watermark must be the max timestamp of the rows fetched.

    The old code stored ``datetime.now()``. A row updated between the SELECT
    and the state write was then older than the watermark and never exported
    again. The timestamp is a trailing column that must be stripped before
    ``to_arrow`` sees the row.
    """
    first = datetime(2026, 11, 1, 10, tzinfo=UTC)
    second = datetime(2026, 11, 2, 10, tzinfo=UTC)
    raw = [(*_row(source_job_id="1"), first), (*_row(source_job_id="2"), second)]
    engine = _FakeEngine(raw)

    rows, newest = fetch_rows(engine, "glints", None, 10)  # type: ignore[arg-type]

    assert newest == second
    assert len(rows) == 2
    assert all(len(row) == len(SHARD_COLUMNS) for row in rows)
    assert "_watermark" in engine.conn.sql
    assert "COALESCE(j.updated_at, j.created_at)" in engine.conn.sql


def test_fetch_rows_empty_returns_no_watermark() -> None:
    rows, newest = fetch_rows(_FakeEngine([]), "glints", None, 10)  # type: ignore[arg-type]
    assert rows == []
    assert newest is None


def test_export_source_stores_the_row_watermark_not_now(monkeypatch, tmp_path) -> None:
    """Pin the state write: it must use the newest exported row's timestamp."""
    from job_market_intel.corpus import shard_export as se

    newest = datetime(2026, 11, 2, 10, tzinfo=UTC)
    rows = [_row(source_job_id="1")]
    captured: dict = {}

    class _Api:
        token = "test-token"

        def upload_file(self, **kwargs: object) -> None:
            return None

    monkeypatch.setattr(se, "fetch_rows", lambda *a, **k: (rows, newest))
    monkeypatch.setattr(se, "read_state", lambda *a, **k: {})
    monkeypatch.setattr(se, "write_state", lambda api, repo, state, tmp: captured.update(state))
    monkeypatch.setattr(se, "HfApi", lambda token: _Api())

    summary = export_source(
        object(),  # type: ignore[arg-type]
        "glints",
        settings=CorpusSettings(hf_repo="owner/repo", hf_token="test-token"),
        tmp_dir=tmp_path,
    )

    assert summary["uploaded"] is True
    assert captured["glints"]["watermark"] == newest.isoformat()


def test_export_source_no_rows_is_a_noop(monkeypatch, tmp_path) -> None:
    """A second sync with no new rows must not upload or advance the watermark."""
    from job_market_intel.corpus import shard_export as se

    uploads: list[dict] = []
    state_writes: list[dict] = []

    class _Api:
        token = "test-token"

        def upload_file(self, **kwargs: object) -> None:
            uploads.append(kwargs)

    monkeypatch.setattr(se, "fetch_rows", lambda *a, **k: ([], None))
    monkeypatch.setattr(se, "read_state", lambda *a, **k: {"glints": {"watermark": "old"}})
    monkeypatch.setattr(se, "write_state", lambda api, repo, state, tmp: state_writes.append(state))
    monkeypatch.setattr(se, "HfApi", lambda token: _Api())

    summary = export_source(
        object(),  # type: ignore[arg-type]
        "glints",
        settings=CorpusSettings(hf_repo="owner/repo", hf_token="test-token"),
        tmp_dir=tmp_path,
    )

    assert summary["rows"] == 0
    assert summary["uploaded"] is False
    assert uploads == []
    assert state_writes == []


def test_export_source_with_shared_state_skips_ledger_download(monkeypatch, tmp_path) -> None:
    """--all passes one shared ledger so export_source does not re-read HF per source."""
    from job_market_intel.corpus import shard_export as se

    newest = datetime(2026, 11, 2, 10, tzinfo=UTC)
    rows = [_row(source_job_id="1")]
    shared: dict = {"other": {"watermark": "keep-me"}}
    reads: list[str] = []
    writes: list[dict] = []

    class _Api:
        token = "test-token"

        def upload_file(self, **kwargs: object) -> None:
            return None

    monkeypatch.setattr(se, "fetch_rows", lambda *a, **k: (rows, newest))
    monkeypatch.setattr(se, "read_state", lambda *a, **k: reads.append("read") or {})
    monkeypatch.setattr(se, "write_state", lambda api, repo, state, tmp: writes.append(dict(state)))
    monkeypatch.setattr(se, "HfApi", lambda token: _Api())

    summary = export_source(
        object(),  # type: ignore[arg-type]
        "glints",
        settings=CorpusSettings(hf_repo="owner/repo", hf_token="test-token"),
        tmp_dir=tmp_path,
        state=shared,
    )

    assert summary["uploaded"] is True
    assert reads == []
    assert shared["glints"]["watermark"] == newest.isoformat()
    assert writes[-1]["other"] == {"watermark": "keep-me"}


def test_export_source_local_writes_shard_without_hf(tmp_path) -> None:
    """Local bundle mode writes a Parquet shard + manifest entry and makes no HF calls."""
    newest = datetime(2026, 11, 2, 10, tzinfo=UTC)
    first = datetime(2026, 11, 1, 10, tzinfo=UTC)
    raw = [(*_row(source_job_id="1", first_scraped_at=first), newest)]
    engine = _FakeEngine(raw)

    entry = export_source_local(
        engine,  # type: ignore[arg-type]
        "glints",
        settings=CorpusSettings(hf_repo="owner/repo"),
        out_dir=tmp_path,
    )

    assert entry["source"] == "glints"
    assert entry["rows"] == 1
    assert entry["state"]["watermark"] == newest.isoformat()
    assert entry["state"]["last_rows"] == 1
    assert entry["state"]["last_path"] == entry["path"]
    assert entry["state"]["oldest_first_scraped_in_shard"] == str(first)
    local = tmp_path / entry["path"]
    assert local.is_file()
    assert entry["bytes"] == local.stat().st_size
    assert pq.read_table(local).num_rows == 1


def test_export_source_local_no_rows_is_empty_entry(tmp_path) -> None:
    entry = export_source_local(_FakeEngine([]), "glints", out_dir=tmp_path)  # type: ignore[arg-type]
    assert entry == {"source": "glints", "rows": 0}
    assert list(tmp_path.rglob("*.parquet")) == []


def test_settings_default_repo_and_prefix() -> None:
    settings = CorpusSettings()
    assert settings.hf_repo.startswith("Shifat2110724169/")
    assert settings.model_config["env_prefix"] == "CORPUS_"
    assert settings.max_rows_per_shard >= 100


# ---------------------------------------------------------------------------
# is_global_remote
#
# Added because `country_code IS NULL` conflated two unrelated things, and a
# consumer could not tell them apart without the database:
#
#   is_global_remote = TRUE  genuinely worldwide-remote; country-less is the
#                           CORRECT answer (15,316 rows at 2026-10-13)
#   is_global_remote IS NULL no ref.locations row at all; never resolved
#                           (3,903 rows)
#
# Without the flag, "WHERE country_code IS NULL" silently dropped 19,219 rows
# -- 13% of the corpus -- into one indistinguishable bucket.
# ---------------------------------------------------------------------------


def test_posting_date_source_is_exported() -> None:
    """The shard must carry whether the date was published or substituted."""
    assert "posting_date_source" in SHARD_COLUMNS
    assert "j.posting_date_source" in SHARD_SELECT


def test_is_global_remote_is_exported() -> None:
    """The flag must be present, and must come from the locations join."""
    assert "is_global_remote" in SHARD_COLUMNS
    assert "l.is_global_remote" in SHARD_SELECT
    assert "AS is_global_remote" in SHARD_SELECT


def test_is_global_remote_sits_next_to_location_raw() -> None:
    """Placement is deliberate, not incidental.

    They answer the same question about the same pair of rows, so they are
    adjacent in the list rather than separated by unrelated columns.
    """
    cols = SHARD_COLUMNS
    assert cols.index("location_raw") + 1 == cols.index("is_global_remote")
    assert "remote_work_type" in cols


def test_is_global_remote_trips_the_all_null_column_guard() -> None:
    """A source where nothing resolved leaves the column all-NULL.

    That is exactly the case the string-typing guard in to_arrow exists for:
    Arrow would otherwise infer the unusable "null" type and a later cast on
    the union of shards would fail.
    """
    table = to_arrow([_row(), _row()], origin="local")
    col = table.column("is_global_remote")
    assert col.null_count == 2
    assert col.type in (pa.bool_(), pa.string())
