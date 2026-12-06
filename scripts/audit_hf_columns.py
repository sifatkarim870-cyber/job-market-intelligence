"""
audit_hf_columns.py
====================
Comprehensive column-by-column parity audit between the live HF parquet shards
and the local PostgreSQL database.

Strategy
--------
1. Download the HF shard manifest (all 243 shards).
2. For each shard sample up to SAMPLE_PER_SHARD rows.
3. Pull the matching rows from PostgreSQL by (source_code, source_job_id).
4. Compare fill-rates (non-null %) and spot-check values for every column.
5. Print a markdown table + flag any divergence > MAX_DIVERGENCE_PCT.

Usage
-----
    uv run python scripts/audit_hf_columns.py

Options (env vars)
------------------
    SAMPLE_PER_SHARD  int   rows to sample per shard  (default: 50)
    MAX_SHARDS        int   limit shards examined      (default: all)
    MAX_DIVERGENCE    float flag threshold, percent    (default: 1.0)
"""

from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Path bootstrap
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import psycopg2  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
import requests  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SAMPLE_PER_SHARD: int = int(os.getenv("SAMPLE_PER_SHARD", "50"))
MAX_SHARDS: int | None = int(os.getenv("MAX_SHARDS")) if os.getenv("MAX_SHARDS") else None
MAX_DIVERGENCE: float = float(os.getenv("MAX_DIVERGENCE", "1.0"))

TOKEN_PATH = Path(os.getenv("HF_TOKEN_PATH", "")) or ROOT.parent / "Hugging_Face_token.txt"
# Try a few fallback locations
_TOKEN_CANDIDATES = [
    ROOT.parent / "Hugging_Face_token.txt",
    ROOT.parent.parent / "Hugging_Face_token.txt",
    Path(r"D:\Research_Project\JobMarketAnalysisPlatform\DataBase\Hugging_Face_token.txt"),
]
HF_TOKEN: str = ""
for _c in _TOKEN_CANDIDATES:
    if _c.exists():
        HF_TOKEN = _c.read_text().strip()
        break

HF_REPO = "Shifat2110724169/job-market-intel-corpus"
HF_BASE = f"https://huggingface.co/datasets/{HF_REPO}/resolve/main"
SHARD_DT = os.getenv("SHARD_DT", "2026-11-24")

DB_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://app_user:changeme@localhost:5432/job_market_intelligence",
)

# All 52 exported columns (SHARD_COLUMNS + origin, in order)
ALL_COLS = [
    "source_job_id",
    "source_code",
    "source_name",
    "company_name",
    "posting_date",
    "posting_date_source",
    "closing_date",
    "first_scraped_at",
    "title_original",
    "title_en",
    "language_code",
    "normalized_title_id",
    "job_status",
    "num_vacancies",
    "visa_sponsorship",
    "relocation_support",
    "application_method",
    "application_url",
    "job_url",
    "content_hash",
    "is_duplicate_of",
    "data_quality_score",
    "location_raw",
    "is_global_remote",
    "remote_work_type",
    "city_name",
    "country_code",
    "country_name",
    "employment_type",
    "experience_level",
    # Phase C intelligence
    "experience_years_min",
    "experience_years_max",
    "seniority_role_type",
    "is_managerial",
    "work_schedule",
    "education_level",
    "education_field_raw",
    "education_field_normalized",
    "skills_normalized",
    "benefits_normalized",
    # Salary
    "job_category",
    "salary_min",
    "salary_max",
    "salary_currency",
    "pay_period",
    "salary_annual_min_usd",
    "salary_annual_max_usd",
    "salary_disclosed",
    "is_negotiable",
    # Text
    "description_clean",
    "description_en",
    "text_en",
    "requirements",
    "responsibilities",
    "required_skills_text",
    "preferred_skills_text",
    "word_count",
    # Provenance (added by to_arrow)
    "origin",
]

# Phase C columns we care about most
PHASE_C_COLS = {
    "experience_years_min",
    "experience_years_max",
    "seniority_role_type",
    "is_managerial",
    "work_schedule",
    "education_level",
    "education_field_raw",
    "education_field_normalized",
    "skills_normalized",
    "benefits_normalized",
    "experience_level",
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _hf_headers() -> dict[str, str]:
    if HF_TOKEN:
        return {"Authorization": f"Bearer {HF_TOKEN}"}
    return {}


def _fetch_shard_sources() -> list[str]:
    """Return list of source_codes from the HF repo tree."""
    url = f"https://huggingface.co/api/datasets/{HF_REPO}/tree/main/shards"
    r = requests.get(url, headers=_hf_headers(), timeout=30)
    r.raise_for_status()
    items = r.json()
    # Each item is {"path": "shards/source=acbar_jobs", "type": "directory", ...}
    sources = []
    for item in items:
        if item.get("type") == "directory":
            # path like "shards/source=acbar_jobs"
            part = item["path"].split("source=")[-1]
            sources.append(part)
    return sorted(sources)


def _fetch_parquet_bytes(source_code: str) -> bytes:
    url = f"{HF_BASE}/shards/source={source_code}/dt={SHARD_DT}/part-0.parquet"
    r = requests.get(url, headers=_hf_headers(), timeout=120, stream=True)
    r.raise_for_status()
    buf = io.BytesIO()
    for chunk in r.iter_content(chunk_size=1 << 16):
        buf.write(chunk)
    buf.seek(0)
    return buf.read()


def _read_parquet_sample(raw: bytes, n: int) -> list[dict]:
    """Read up to n rows from parquet bytes, return list of dicts."""
    buf = io.BytesIO(raw)
    pf = pq.ParquetFile(buf)
    rows: list[dict] = []
    for batch in pf.iter_batches(batch_size=max(n, 100)):
        tbl = batch.to_pydict()
        # transpose
        length = len(next(iter(tbl.values())))
        for i in range(min(n - len(rows), length)):
            rows.append({k: v[i] for k, v in tbl.items()})
        if len(rows) >= n:
            break
    return rows[:n]


# ---------------------------------------------------------------------------
# DB query
# ---------------------------------------------------------------------------

SHARD_SQL = """
SELECT j.source_job_id::text                 AS source_job_id,
       s.source_code,
       s.source_name,
       co.company_name,
       j.posting_date,
       j.posting_date_source,
       j.closing_date,
       j.first_scraped_at,
       j.job_title                            AS title_original,
       j.job_title_en                         AS title_en,
       j.language_code,
       j.normalized_title_id::text            AS normalized_title_id,
       j.job_status,
       j.num_vacancies,
       j.visa_sponsorship,
       j.relocation_support,
       j.application_method,
       j.application_url,
       j.original_url                         AS job_url,
       j.content_hash,
       j.is_duplicate_of::text                AS is_duplicate_of,
       j.data_quality_score::float8           AS data_quality_score,
       l.raw_location_text                    AS location_raw,
       l.is_global_remote                     AS is_global_remote,
       rwt.label                              AS remote_work_type,
       cit.city_name,
       c.iso_code_2                           AS country_code,
       c.country_name,
       et.label                               AS employment_type,
       el.label                               AS experience_level,
       j.experience_years_min                 AS experience_years_min,
       j.experience_years_max                 AS experience_years_max,
       j.seniority_role_type                  AS seniority_role_type,
       j.is_managerial                        AS is_managerial,
       j.work_schedule                        AS work_schedule,
       ed.label                               AS education_level,
       j.education_field_raw                  AS education_field_raw,
       j.education_field_normalized           AS education_field_normalized,
       j.skills_normalized                    AS skills_normalized,
       j.benefits_normalized                  AS benefits_normalized,
       jc.label                               AS job_category,
       sal.salary_min::float8                 AS salary_min,
       sal.salary_max::float8                 AS salary_max,
       cur.iso_code                           AS salary_currency,
       sal.pay_period,
       sal.normalized_annual_min_usd::float8  AS salary_annual_min_usd,
       sal.normalized_annual_max_usd::float8  AS salary_annual_max_usd,
       sal.salary_disclosed,
       sal.is_negotiable,
       d.description_clean,
       d.description_en,
       COALESCE(d.description_en, d.description_clean) AS text_en,
       d.requirements,
       d.responsibilities,
       d.required_skills_text,
       d.preferred_skills_text,
       d.word_count
FROM core.jobs j
JOIN ref.sources s                 ON s.source_id = j.source_id
LEFT JOIN core.companies co        ON co.company_id = j.company_id
LEFT JOIN core.job_descriptions d  ON d.job_id = j.job_id
LEFT JOIN ref.locations l          ON l.location_id = j.location_id
LEFT JOIN ref.cities cit           ON cit.city_id = l.city_id
LEFT JOIN ref.countries c          ON c.country_id = l.country_id
LEFT JOIN ref.employment_types et  ON et.employment_type_id = j.employment_type_id
LEFT JOIN ref.experience_levels el ON el.experience_level_id = j.experience_level_id
LEFT JOIN ref.education_levels ed  ON ed.education_level_id = j.education_level_id
LEFT JOIN ref.remote_work_types rwt ON rwt.remote_work_type_id = j.remote_work_type_id
LEFT JOIN ref.job_categories jc    ON jc.job_category_id = j.job_category_id
LEFT JOIN LATERAL (
    SELECT * FROM salary.job_salaries s2
    WHERE s2.job_id = j.job_id
    ORDER BY s2.posting_date DESC NULLS LAST, s2.job_salary_id DESC
    LIMIT 1
) sal ON TRUE
LEFT JOIN ref.currencies cur        ON cur.currency_id = sal.currency_id
WHERE s.source_code = %s
  AND j.source_job_id::text = ANY(%s)
"""

DB_COLS = [c for c in ALL_COLS if c != "origin"]  # 57 cols from DB


def _fetch_db_rows(cur, source_code: str, job_ids: list[str]) -> dict[str, dict]:
    """Return {source_job_id: row_dict} from local DB."""
    cur.execute(SHARD_SQL, (source_code, job_ids))
    rows = cur.fetchall()
    result = {}
    for row in rows:
        d = dict(zip(DB_COLS, row, strict=False))
        result[str(d["source_job_id"])] = d
    return result


# ---------------------------------------------------------------------------
# Accumulator
# ---------------------------------------------------------------------------


class ColStats:
    __slots__ = (
        "hf_total",
        "hf_nonnull",
        "db_total",
        "db_nonnull",
        "matched",
        "value_match",
        "db_found",
    )

    def __init__(self):
        self.hf_total = 0
        self.hf_nonnull = 0
        self.db_total = 0
        self.db_nonnull = 0
        self.matched = 0  # rows where DB row was found
        self.value_match = 0  # rows where HF == DB (among matched, non-null HF)
        self.db_found = 0  # DB rows found for the HF sample


def _is_null(v) -> bool:
    if v is None:
        return True
    if isinstance(v, float):
        import math

        return math.isnan(v)
    if isinstance(v, str):
        return v.strip() == ""
    return False


def _values_equal(hf_val, db_val) -> bool:
    """Loose equality: both null → True; coerce to str for comparison."""
    if _is_null(hf_val) and _is_null(db_val):
        return True
    if _is_null(hf_val) != _is_null(db_val):
        return False
    # Normalise to string for comparison
    return str(hf_val).strip() == str(db_val).strip()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:  # noqa: C901
    print("=" * 70)
    print("HF ↔ Local DB column-by-column audit")
    print("=" * 70)
    if not HF_TOKEN:
        print("[WARN] No HF token found — public-only access")

    # 1. Connect to DB
    print("\n[1] Connecting to PostgreSQL...")
    conn = psycopg2.connect(DB_DSN)
    cur = conn.cursor()
    print("    Connected.")

    # 2. Fetch shard list
    print("\n[2] Fetching shard manifest from HF...")
    sources = _fetch_shard_sources()
    print(f"    Found {len(sources)} source shards.")
    if MAX_SHARDS:
        sources = sources[:MAX_SHARDS]
        print(f"    Limiting to {MAX_SHARDS} shards (MAX_SHARDS env).")

    # 3. Accumulate stats per column
    stats: dict[str, ColStats] = {col: ColStats() for col in ALL_COLS}
    hf_total_rows = 0
    db_found_total = 0
    errors = []

    t0 = time.time()
    for idx, src in enumerate(sources, 1):
        progress = f"[{idx:3d}/{len(sources)}] {src}"
        try:
            raw = _fetch_parquet_bytes(src)
            hf_rows = _read_parquet_sample(raw, SAMPLE_PER_SHARD)
        except Exception as exc:
            errors.append(f"{src}: fetch error — {exc}")
            print(f"    {progress}: ERROR {exc}")
            continue

        if not hf_rows:
            continue

        hf_total_rows += len(hf_rows)
        job_ids = [str(r.get("source_job_id", "")) for r in hf_rows]

        try:
            db_map = _fetch_db_rows(cur, src, job_ids)
        except Exception as exc:
            errors.append(f"{src}: DB error — {exc}")
            print(f"    {progress}: DB ERROR {exc}")
            conn.rollback()
            continue

        db_found_total += len(db_map)

        # Accumulate per-column
        for hf_row in hf_rows:
            sid = str(hf_row.get("source_job_id", ""))
            db_row = db_map.get(sid)

            for col in ALL_COLS:
                s = stats[col]
                hf_val = hf_row.get(col)
                s.hf_total += 1
                if not _is_null(hf_val):
                    s.hf_nonnull += 1

                if db_row is not None:
                    s.db_found += 1
                    db_val = db_row.get(col) if col != "origin" else None
                    s.db_total += 1
                    if not _is_null(db_val):
                        s.db_nonnull += 1
                    s.matched += 1
                    if not _is_null(hf_val):
                        if _values_equal(hf_val, db_val):
                            s.value_match += 1

        elapsed = time.time() - t0
        rate = idx / elapsed
        eta = (len(sources) - idx) / rate if rate > 0 else 0
        print(f"    {progress}: {len(hf_rows)} HF rows, {len(db_map)} DB rows found  [ETA {eta:.0f}s]")

    cur.close()
    conn.close()

    # 4. Build report
    print("\n" + "=" * 70)
    print(f"AUDIT SUMMARY  ({hf_total_rows:,} HF sample rows, {db_found_total:,} DB matches)")
    print("=" * 70)

    # Markdown table
    header = (
        f"| {'Column':<30} | {'HF fill%':>8} | {'DB fill%':>8} | {'Δ fill':>7} | {'Value match%':>12} | {'Flag':>5} |"
    )
    sep = "|" + "-" * 32 + "|" + "-" * 10 + "|" + "-" * 10 + "|" + "-" * 9 + "|" + "-" * 14 + "|" + "-" * 7 + "|"

    print()
    print(header)
    print(sep)

    flagged = []
    for col in ALL_COLS:
        s = stats[col]
        hf_fill = (s.hf_nonnull / s.hf_total * 100) if s.hf_total else 0
        db_fill = (s.db_nonnull / s.db_total * 100) if s.db_total else 0
        delta = abs(hf_fill - db_fill)

        # value match: among matched rows where HF is non-null
        # Recompute: value_match / (hf_nonnull rows that also have db match)
        # We stored s.value_match = count of rows where HF non-null AND values equal
        # Denominator: s.hf_nonnull (some of which may not have DB match)
        # Better denominator: rows where HF non-null AND DB found
        # We didn't track that separately; use s.matched as proxy (conservative)
        vm_denom = s.hf_nonnull  # rows where HF is non-null
        vm_pct = (s.value_match / vm_denom * 100) if vm_denom else 100.0

        flag = ""
        if delta > MAX_DIVERGENCE:
            flag = "⚠ FILL"
            flagged.append((col, "fill", delta))
        if vm_pct < (100 - MAX_DIVERGENCE) and s.hf_nonnull > 0:
            flag = flag + ("+" if flag else "") + "⚠ VAL"
            flagged.append((col, "value", vm_pct))

        phase_c_mark = " *" if col in PHASE_C_COLS else "  "
        print(
            f"| {col + phase_c_mark:<30} | {hf_fill:>7.1f}% | {db_fill:>7.1f}% | "
            f"{delta:>6.1f}% | {vm_pct:>11.1f}% | {flag:>5} |"
        )

    print(sep)
    print("(* = Phase C column)\n")

    if flagged:
        print(f"⚠  FLAGGED COLUMNS (divergence > {MAX_DIVERGENCE}%):")
        for col, kind, val in flagged:
            if kind == "fill":
                print(f"   {col}: fill-rate divergence {val:.1f}%")
            else:
                print(f"   {col}: value match only {val:.1f}%")
    else:
        print("✓  All columns within tolerance. HF ≡ local DB.")

    if errors:
        print(f"\n⚠  {len(errors)} shard errors:")
        for e in errors[:10]:
            print(f"   {e}")
        if len(errors) > 10:
            print(f"   … and {len(errors) - 10} more")

    elapsed_total = time.time() - t0
    print(f"\nAudit completed in {elapsed_total:.1f}s")


if __name__ == "__main__":
    main()
