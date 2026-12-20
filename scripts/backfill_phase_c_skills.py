"""High-performance Phase C skill extraction pipeline.

Scans job descriptions across core.jobs using the curated ref.skills vocabulary,
populating both relational links in bridge.job_skills and the denormalized
skills_normalized column in core.jobs.

Design & Performance:
  1. Compiles alternation boundary regexes ONCE upfront (100x speedup over per-job compile).
  2. Respects strict boundary block "A-Za-z0-9&-/" for short terms (prevents "R&D" matching "R").
  3. Uses COALESCE(description_en, description_clean) to leverage unified English translations.
  4. Streams records via server-side cursors in batches of 5,000.
  5. Uses Postgres COPY to stage tables + single set-based ON CONFLICT DO NOTHING inserts.
  6. Updates core.jobs.skills_normalized via bulk unnest update.
"""

from __future__ import annotations

import argparse
import re
import time
from typing import Any

import psycopg
from loguru import logger
from psycopg.rows import dict_row

DB_URL = "postgresql://app_user:changeme@localhost:5432/job_market_intelligence"
EXTRACTED_BY = "rule_based:description_keyword_scan_v1"
DEFAULT_BATCH = 5_000

SHORT_BLOCK = "A-Za-z0-9&\\-/"
GENERAL_BLOCK = "A-Za-z0-9"


def load_and_compile_vocab(
    conn: psycopg.Connection,
) -> tuple[dict[str, int], dict[str, int], dict[int, str], re.Pattern[str] | None, re.Pattern[str] | None]:
    """Loads ref.skills and compiles boundary-safe regex patterns."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT skill_id, skill_name, normalized_skill_name, aliases FROM ref.skills ORDER BY skill_id")
        vocab = cur.fetchall()

    short_terms: dict[str, int] = {}
    long_terms: dict[str, int] = {}
    skill_names: dict[int, str] = {}

    for r in vocab:
        sid = r["skill_id"]
        skill_names[sid] = r["skill_name"]
        terms = [r["skill_name"], r["normalized_skill_name"]] + (r["aliases"] or [])
        for t in terms:
            if not t:
                continue
            clean = " ".join(t.strip().split())
            if len(clean) <= 2:
                short_terms[clean] = sid
            else:
                long_terms[clean.lower()] = sid

    short_pat = None
    if short_terms:
        ordered_short = sorted(short_terms.keys(), key=len, reverse=True)
        short_alt = "|".join(re.escape(k) for k in ordered_short)
        short_pat = re.compile(rf"(?<![{SHORT_BLOCK}])(?:{short_alt})(?![{SHORT_BLOCK}])")

    long_pat = None
    if long_terms:
        ordered_long = sorted(long_terms.keys(), key=len, reverse=True)
        long_alt = "|".join(re.escape(k) for k in ordered_long)
        long_pat = re.compile(rf"(?<![{GENERAL_BLOCK}])(?:{long_alt})(?![{GENERAL_BLOCK}])", re.IGNORECASE)

    logger.info(
        "Loaded {} skills ({} short terms, {} long terms)",
        len(vocab),
        len(short_terms),
        len(long_terms),
    )
    return short_terms, long_terms, skill_names, short_pat, long_pat


def _resolve_long_term(raw: str, long_terms: dict[str, int]) -> int | None:
    """Resolves long term to skill_id handling Unicode case-folding edge cases."""
    sid = long_terms.get(raw)
    if sid is not None:
        return sid
    norm = raw.replace("ı", "i").replace("İ", "i")
    sid = long_terms.get(norm)
    if sid is not None:
        return sid
    for term, s_id in long_terms.items():
        if len(term) == len(raw) and re.fullmatch(re.escape(term), raw, re.IGNORECASE):
            long_terms[raw] = s_id
            return s_id
    return None


def extract_skills_from_text(
    text: str | None,
    short_terms: dict[str, int],
    long_terms: dict[str, int],
    short_pat: re.Pattern[str] | None,
    long_pat: re.Pattern[str] | None,
) -> set[int]:
    """Extracts matched skill_ids from description text."""
    if not text:
        return set()

    matched: set[int] = set()
    if short_pat:
        for m in short_pat.finditer(text):
            sid = short_terms.get(m.group(0))
            if sid is not None:
                matched.add(sid)

    if long_pat:
        for m in long_pat.finditer(text):
            sid = _resolve_long_term(m.group(0).lower(), long_terms)
            if sid is not None:
                matched.add(sid)
    return matched


def flush_batch(
    cur: psycopg.Cursor[Any],
    bridge_rows: list[tuple[int, Any, int, str, float, str]],
    jobs_updates: list[tuple[int, Any, str]],
    scanned_keys: list[tuple[int, Any]],
) -> tuple[int, int]:
    """Flushes extracted skills to bridge.job_skills and updates core.jobs."""
    inserted = 0
    updated_jobs = 0

    if bridge_rows:
        cur.execute("""
            CREATE TEMP TABLE stage_job_skills (
                job_id bigint,
                posting_date date,
                skill_id bigint,
                requirement_type text,
                confidence_score numeric,
                extracted_by text
            ) ON COMMIT DROP
        """)
        with cur.copy("COPY stage_job_skills FROM STDIN") as cp:
            for row in bridge_rows:
                cp.write_row(row)

        cur.execute("""
            INSERT INTO bridge.job_skills (
                job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by
            )
            SELECT job_id, posting_date, skill_id, requirement_type, confidence_score, extracted_by
            FROM stage_job_skills
            ON CONFLICT (job_id, skill_id, requirement_type) DO NOTHING
        """)
        inserted = cur.rowcount or 0

    if jobs_updates:
        cur.execute(
            """
            UPDATE core.jobs j
            SET skills_normalized = u.skills_norm, updated_at = now()
            FROM (
                SELECT unnest(%s::bigint[]) as jid,
                       unnest(%s::date[]) as pdate,
                       unnest(%s::text[]) as skills_norm
            ) u
            WHERE j.job_id = u.jid AND j.posting_date = u.pdate
        """,
            (
                [x[0] for x in jobs_updates],
                [x[1] for x in jobs_updates],
                [x[2] for x in jobs_updates],
            ),
        )
        updated_jobs = cur.rowcount or 0

    if scanned_keys:
        cur.execute(
            """
            UPDATE core.job_descriptions jd
            SET skills_extracted_at = now()
            FROM (
                SELECT unnest(%s::bigint[]) as jid,
                       unnest(%s::date[]) as pdate
            ) u
            WHERE jd.job_id = u.jid AND jd.posting_date = u.pdate
        """,
            (
                [x[0] for x in scanned_keys],
                [x[1] for x in scanned_keys],
            ),
        )

    return inserted, updated_jobs


def run_pipeline(
    limit: int | None = None,
    batch_size: int = DEFAULT_BATCH,
    dry_run: bool = False,
    only_unprocessed: bool = False,
):
    """Main execution loop for Phase C skill extraction."""
    t0 = time.time()
    logger.info(
        "Starting Phase C skill extraction (limit={}, dry_run={}, only_unprocessed={})",
        limit,
        dry_run,
        only_unprocessed,
    )

    with psycopg.connect(DB_URL) as conn:
        short_terms, long_terms, skill_names, short_pat, long_pat = load_and_compile_vocab(conn)

    # Use separate connections for streaming and writing
    read_conn = psycopg.connect(DB_URL)
    write_conn = psycopg.connect(DB_URL)

    try:
        read_cur = read_conn.cursor(name="skills_stream", row_factory=dict_row)
        write_cur = write_conn.cursor()

        query = """
            SELECT j.job_id, j.posting_date,
                   COALESCE(jd.description_en, jd.description_clean) as text
            FROM core.jobs j
            JOIN core.job_descriptions jd
              ON jd.job_id = j.job_id AND jd.posting_date = j.posting_date
            WHERE COALESCE(jd.description_en, jd.description_clean) IS NOT NULL
        """
        if only_unprocessed:
            query += " AND (j.skills_normalized IS NULL OR j.skills_normalized = '')"
        query += " ORDER BY j.posting_date, j.job_id"
        if limit:
            query += f" LIMIT {limit}"

        read_cur.execute(query)

        total_scanned = 0
        total_matched_skills = 0
        total_jobs_with_skills = 0
        total_bridge_inserted = 0
        total_jobs_updated = 0

        bridge_rows: list[tuple[int, Any, int, str, float, str]] = []
        jobs_updates: list[tuple[int, Any, str]] = []
        scanned_keys: list[tuple[int, Any]] = []

        while True:
            batch = read_cur.fetchmany(batch_size)
            if not batch:
                break

            for r in batch:
                jid = r["job_id"]
                pdate = r["posting_date"]
                desc = r["text"]
                scanned_keys.append((jid, pdate))

                matched_ids = extract_skills_from_text(desc, short_terms, long_terms, short_pat, long_pat)

                if matched_ids:
                    total_jobs_with_skills += 1
                    total_matched_skills += len(matched_ids)
                    for sid in matched_ids:
                        bridge_rows.append((jid, pdate, sid, "required", 1.0, EXTRACTED_BY))

                    names_str = ", ".join(sorted(skill_names[s] for s in matched_ids))
                    jobs_updates.append((jid, pdate, names_str))

            total_scanned += len(batch)

            if not dry_run and scanned_keys:
                ins, upd = flush_batch(write_cur, bridge_rows, jobs_updates, scanned_keys)
                write_conn.commit()
                total_bridge_inserted += ins
                total_jobs_updated += upd
                bridge_rows.clear()
                jobs_updates.clear()
                scanned_keys.clear()

            elapsed = time.time() - t0
            rate = total_scanned / max(0.1, elapsed)
            logger.info(
                "Scanned: {:,} | Jobs with skills: {:,} ({:.1f}%) | Speed: {:.0f} jobs/s",
                total_scanned,
                total_jobs_with_skills,
                (total_jobs_with_skills / max(1, total_scanned)) * 100,
                rate,
            )

        elapsed = time.time() - t0
        logger.info("=" * 60)
        logger.info("Phase C Skill Extraction Complete in {:.1f}s", elapsed)
        logger.info("Total jobs scanned:            {:,}", total_scanned)
        logger.info(
            "Jobs with matched skills:      {:,} ({:.1f}%)",
            total_jobs_with_skills,
            (total_jobs_with_skills / max(1, total_scanned)) * 100,
        )
        logger.info("Total skill instances matched: {:,}", total_matched_skills)
        if not dry_run:
            logger.info("bridge.job_skills rows inserted: {:,}", total_bridge_inserted)
            logger.info("core.jobs skills_normalized updated: {:,}", total_jobs_updated)
        else:
            logger.info("DRY RUN: no database updates written")
        logger.info("=" * 60)

    finally:
        read_conn.close()
        write_conn.close()


def main():
    parser = argparse.ArgumentParser(description="Phase C Skill Extraction Pipeline")
    parser.add_argument("--limit", type=int, default=None, help="Process up to N jobs")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH, help="Batch size")
    parser.add_argument("--dry-run", action="store_true", help="Scan without DB writes")
    parser.add_argument(
        "--only-unprocessed",
        action="store_true",
        help="Only process jobs where skills_normalized is empty or null",
    )
    args = parser.parse_args()

    run_pipeline(
        limit=args.limit,
        batch_size=args.batch_size,
        dry_run=args.dry_run,
        only_unprocessed=args.only_unprocessed,
    )


if __name__ == "__main__":
    main()
