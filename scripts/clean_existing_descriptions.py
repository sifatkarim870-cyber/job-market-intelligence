"""Retroactive cleanup of noisy boilerplate and dot loops in core.job_descriptions.

Cleans:
1. Navigational header blocks ("Volver al listado... Descripción de la oferta")
2. Template tag debris ("{% const sendCV = ... %}")
3. Cookie consent banners
4. Infinite beam-search dot loops in translated description_en
5. Recomputes word_count for modified rows
"""

from __future__ import annotations

import re
import sys
import time

import psycopg

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DATABASE_URL = "postgresql://app_user:changeme@localhost:5432/job_market_intelligence"
BATCH_SIZE = 1000

RE_VOLVER = re.compile(r"Descripci[oó]n de la oferta\s*", re.IGNORECASE)
RE_VOLVER_EN = re.compile(r"(?:Offer Description|Job Description)\s*", re.IGNORECASE)
RE_DOT_LOOPS = re.compile(r"(\.\s*){5,}")
RE_TEMPLATE_TAGS = re.compile(r"{%[^%]+%}")
RE_COOKIE_BANNER = re.compile(
    r"^(?:utilizamos cookies|this website uses cookies"
    r"|en poursuivant votre navigation)[^.\n]*[.\n]\s*",
    re.IGNORECASE,
)


def clean_description_clean(text: str | None) -> tuple[str | None, bool]:
    if not text:
        return text, False
    changed = False

    # 1. Volver al listado
    if "volver al listado" in text.lower():
        m = RE_VOLVER.search(text)
        if m:
            text = text[m.end() :].strip()
            changed = True

    # 2. Template tags
    if "{%" in text and "%}" in text:
        cleaned = RE_TEMPLATE_TAGS.sub("", text).strip()
        if cleaned != text:
            text = cleaned
            changed = True

    # 3. Cookie banner
    m_cookie = RE_COOKIE_BANNER.search(text)
    if m_cookie:
        text = text[m_cookie.end() :].strip()
        changed = True

    return text, changed


def clean_description_en(text: str | None) -> tuple[str | None, bool]:
    if not text:
        return text, False
    changed = False

    # 1. Dot loops
    if RE_DOT_LOOPS.search(text):
        text = RE_DOT_LOOPS.sub(". ", text)
        changed = True

    # 2. Volver al listado EN
    if "return to listing" in text.lower() or "volver al listado" in text.lower():
        m = RE_VOLVER_EN.search(text)
        if m:
            text = text[m.end() :].strip()
            changed = True

    # 3. Template tags in EN
    if "{%" in text and "%}" in text:
        cleaned = RE_TEMPLATE_TAGS.sub("", text).strip()
        if cleaned != text:
            text = cleaned
            changed = True

    return text, changed


def run_cleanup() -> None:
    t0 = time.time()
    print("=" * 60)
    print("Starting retroactive cleanup of core.job_descriptions...")
    print("=" * 60)

    write_conn = psycopg.connect(DATABASE_URL)
    write_conn.autocommit = True
    write_cur = write_conn.cursor()

    read_conn = psycopg.connect(DATABASE_URL)

    total_cleaned = 0
    total_inspected = 0

    with read_conn.transaction():
        stream_cur = read_conn.cursor(name="desc_clean_stream")
        stream_cur.execute("""
            SELECT job_id, posting_date, description_clean, description_en
            FROM core.job_descriptions
            WHERE description_clean ILIKE '%volver al listado%'
               OR description_clean LIKE '%{% const%'
               OR description_clean ILIKE 'utilizamos cookies%'
               OR description_en ~ '(\\.\\s*){5,}'
        """)

        updates = []
        while True:
            rows = stream_cur.fetchmany(BATCH_SIZE)
            if not rows:
                break

            for job_id, p_date, d_clean, d_en in rows:
                total_inspected += 1
                c_clean, chg_clean = clean_description_clean(d_clean)
                c_en, chg_en = clean_description_en(d_en)

                if chg_clean or chg_en:
                    word_cnt = len(c_clean.split()) if c_clean else 0
                    updates.append((c_clean, c_en, word_cnt, job_id, p_date))

            if updates:
                write_cur.executemany(
                    """
                    UPDATE core.job_descriptions
                    SET description_clean = %s,
                        description_en    = %s,
                        word_count        = %s,
                        updated_at        = now()
                    WHERE job_id = %s AND posting_date = %s
                """,
                    updates,
                )
                total_cleaned += len(updates)
                updates.clear()
                elapsed = time.time() - t0
                print(f"Cleaned {total_cleaned:,} rows (inspected {total_inspected:,}) in {elapsed:.1f}s...")

    read_conn.close()
    write_conn.close()

    elapsed = time.time() - t0
    print("=" * 60)
    print("Retroactive description cleanup COMPLETE!")
    print(f"Total rows inspected: {total_inspected:,}")
    print(f"Total rows cleaned:   {total_cleaned:,}")
    print(f"Time taken:           {elapsed:.2f}s")
    print("=" * 60)


if __name__ == "__main__":
    run_cleanup()
