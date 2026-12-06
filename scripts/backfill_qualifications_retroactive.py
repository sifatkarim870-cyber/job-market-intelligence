"""Retroactive qualification, classification, and employment backfill for core.jobs.

Non-destructive backfill: ONLY populates columns where current value is NULL.
Enriches:
- employment_type_id (via multi-lingual regex)
- remote_work_type_id (via location + title + description)
- experience_level_id (via title + experience regex)
- education_level_id (via multi-lingual degree patterns)
- job_category_id (via title / translated title)
- visa_sponsorship (via sponsorship markers)
- relocation_support (via relocation markers)
- seniority_role_type & is_managerial (via role patterns)

Uses high-throughput streaming and bulk array UNNEST updates for maximum performance.
"""

from __future__ import annotations

import re
import sys
import time
from typing import Any

import psycopg

from job_market_intel.cleaning.qualification_mappers import (
    extract_seniority_and_management,
    map_education_level,
    map_experience_level,
    map_job_category,
    map_relocation_support,
    map_remote_work_type,
    map_visa_sponsorship,
)

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DATABASE_URL = "postgresql://app_user:changeme@localhost:5432/job_market_intelligence"
STREAM_BATCH_SIZE = 5000

# Multi-lingual employment type patterns
_EMP_PATTERNS = [
    (
        "internship",
        re.compile(
            r"\b(internship|intern|trainee|co-op|coop|pasant[ií]a|practicante|"
            r"pr[aá]cticas|becari[oa]|stage|stagiaire|alternance|praktikum|"
            r"praktikant|werkstudent|est[aá]gio|estagi[aá]ri[oa]|aprendiz)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "freelance",
        re.compile(
            r"\b(freelance|freelancer|independent contractor|aut[oó]nom[oa]|"
            r"ind[eé]pendant|auto-entrepreneur|freiberuflich)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "apprenticeship",
        re.compile(
            r"\b(apprenticeship|apprentice|apprentissage|ausbildung|lehrstelle|"
            r"azubi|menor aprendiz)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "part_time",
        re.compile(
            r"\b(part[-\s]?time|medio\s*tiempo|jornada\s*parcial|tiempo\s*parcial|"
            r"media\s*jornada|temps\s*partiel|mi-temps|teilzeit|meio\s*per[ií]odo|"
            r"tempo\s*parcial|پاره[\s\u200c]*وقت|paruh\s*waktu)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "contract",
        re.compile(
            r"\b(contract|contractor|fixed[-\s]?term|cdd|"
            r"contrat [aà] dur[eé]e d[eé]termin[eé]e|tiempo\s*determinado|"
            r"plazo\s*fijo|por\s*proyecto|befristet|projektbasis|"
            r"prazo\s*determinado)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "temporary",
        re.compile(
            r"\b(temporary|temp\b|seasonal|interim|temporal|temporario|"
            r"interino|estacional|temporaire|int[eé]rim|aushilfe|zeitarbeit|"
            r"tempor[aá]rio)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "full_time",
        re.compile(
            r"\b(full[-\s]?time|permanent|tiempo\s*completo|jornada\s*completa|"
            r"tiempo\s*indeterminado|contrato\s*indefinido|dedicaci[oó]n\s*exclusiva|"
            r"temps\s*plein|cdi\b|contrat [aà] dur[eé]e ind[eé]termin[eé]e|"
            r"temps\s*complet|vollzeit|unbefristet|festanstellung|"
            r"tempo\s*integral|per[ií]odo\s*integral|\bclt\b|efetivo|"
            r"تمام[\s\u200c]*وقت|penuh\s*waktu)\b",
            re.IGNORECASE,
        ),
    ),
]

UPDATE_SQL = """
    UPDATE core.jobs AS j
    SET
        employment_type_id  = COALESCE(j.employment_type_id, v.emp_id),
        remote_work_type_id = COALESCE(j.remote_work_type_id, v.rem_id),
        experience_level_id = COALESCE(j.experience_level_id, v.exp_id),
        education_level_id  = COALESCE(j.education_level_id, v.edu_id),
        job_category_id     = COALESCE(j.job_category_id, v.cat_id),
        visa_sponsorship    = COALESCE(j.visa_sponsorship, v.visa),
        relocation_support  = COALESCE(j.relocation_support, v.reloc),
        seniority_role_type = COALESCE(j.seniority_role_type, v.sen),
        is_managerial       = COALESCE(j.is_managerial, v.mgr),
        updated_at          = now()
    FROM (
        SELECT * FROM UNNEST(
            %s::bigint[],
            %s::date[],
            %s::int[],
            %s::int[],
            %s::int[],
            %s::int[],
            %s::int[],
            %s::boolean[],
            %s::boolean[],
            %s::text[],
            %s::boolean[]
        ) AS t(job_id, posting_date, emp_id, rem_id, exp_id,
               edu_id, cat_id, visa, reloc, sen, mgr)
    ) AS v
    WHERE j.job_id = v.job_id AND j.posting_date = v.posting_date
"""

CANDIDATES_SQL = """
    SELECT j.job_id, j.posting_date, j.job_title, j.job_title_en, l.raw_location_text,
           d.description_clean, d.description_en,
           j.employment_type_id, j.remote_work_type_id, j.experience_level_id,
           j.education_level_id, j.job_category_id, j.visa_sponsorship,
           j.relocation_support, j.seniority_role_type, j.is_managerial
    FROM core.jobs j
    LEFT JOIN core.job_descriptions d
        ON j.job_id = d.job_id AND j.posting_date = d.posting_date
    LEFT JOIN ref.locations l ON j.location_id = l.location_id
    WHERE j.employment_type_id IS NULL
       OR j.remote_work_type_id IS NULL
       OR j.experience_level_id IS NULL
       OR j.education_level_id IS NULL
       OR j.job_category_id IS NULL
       OR j.visa_sponsorship IS NULL
       OR j.relocation_support IS NULL
       OR j.seniority_role_type IS NULL
       OR j.is_managerial IS NULL
"""


def map_employment_type(text: str) -> str | None:
    if not text:
        return None
    for code, pat in _EMP_PATTERNS:
        if pat.search(text):
            return code
    return None


def _load_reference_maps() -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT code, employment_type_id FROM ref.employment_types")
            emp_map = dict(cur.fetchall())
            cur.execute("SELECT code, remote_work_type_id FROM ref.remote_work_types")
            remote_map = dict(cur.fetchall())
            cur.execute("SELECT code, experience_level_id FROM ref.experience_levels")
            exp_map = dict(cur.fetchall())
            cur.execute("SELECT code, education_level_id FROM ref.education_levels")
            edu_map = dict(cur.fetchall())
            cur.execute("SELECT code, job_category_id FROM ref.job_categories")
            cat_map = dict(cur.fetchall())
    return emp_map, remote_map, exp_map, edu_map, cat_map


def _map_quals(  # noqa: C901
    t: str,
    t_en: str,
    loc: str,
    d: str,
    d_en: str,
    cur_vals: tuple[Any, ...],
    lookups: tuple[dict[str, int], ...],
    stats: dict[str, int],
    out: dict[str, Any],
) -> bool:
    emp_map, remote_map, exp_map, edu_map, cat_map = lookups
    cur_emp, cur_rem, cur_exp, cur_edu, cur_cat = cur_vals
    updated = False

    if cur_emp is None:
        code = map_employment_type(t) or map_employment_type(d) or map_employment_type(d_en)
        if code and code in emp_map:
            out["emp"] = emp_map[code]
            stats["employment_type_id"] += 1
            updated = True

    if cur_rem is None:
        rem_code = map_remote_work_type(f"{loc} {t} {t_en} {d[:500]}")
        if rem_code and rem_code in remote_map:
            out["rem"] = remote_map[rem_code]
            stats["remote_work_type_id"] += 1
            updated = True

    if cur_exp is None:
        exp_code = map_experience_level(d, t)
        if not exp_code and d_en:
            exp_code = map_experience_level(d_en, t_en)
        if exp_code and exp_code in exp_map:
            out["exp"] = exp_map[exp_code]
            stats["experience_level_id"] += 1
            updated = True

    if cur_edu is None:
        edu_code = map_education_level(d) or (map_education_level(d_en) if d_en else None)
        if edu_code and edu_code in edu_map:
            out["edu"] = edu_map[edu_code]
            stats["education_level_id"] += 1
            updated = True

    if cur_cat is None:
        cat_code = map_job_category(t) or (map_job_category(t_en) if t_en else None)
        if cat_code and cat_code in cat_map:
            out["cat"] = cat_map[cat_code]
            stats["job_category_id"] += 1
            updated = True

    return updated


def _map_meta(
    t: str,
    t_en: str,
    d: str,
    d_en: str,
    cur_vals: tuple[Any, ...],
    stats: dict[str, int],
    out: dict[str, Any],
) -> bool:
    cur_visa, cur_reloc, cur_sen, cur_mgr = cur_vals
    updated = False

    if cur_visa is None:
        v = map_visa_sponsorship(d) or (map_visa_sponsorship(d_en) if d_en else None)
        if v is not None:
            out["visa"] = v
            stats["visa_sponsorship"] += 1
            updated = True

    if cur_reloc is None:
        rel = map_relocation_support(d) or (map_relocation_support(d_en) if d_en else None)
        if rel is not None:
            out["reloc"] = rel
            stats["relocation_support"] += 1
            updated = True

    if cur_sen is None or cur_mgr is None:
        sen, is_mgr = extract_seniority_and_management(t or t_en, d or d_en)
        if cur_sen is None and sen:
            out["sen"] = sen
            stats["seniority_role_type"] += 1
            updated = True
        if cur_mgr is None and is_mgr is not None:
            out["mgr"] = is_mgr
            stats["is_managerial"] += 1
            updated = True

    return updated


def _extract_job_updates(
    row: tuple[Any, ...],
    lookups: tuple[dict[str, int], ...],
    stats: dict[str, int],
) -> tuple[bool, dict[str, Any]]:
    (
        jid,
        pdate,
        title,
        title_en,
        loc,
        desc,
        desc_en,
        cur_emp,
        cur_rem,
        cur_exp,
        cur_edu,
        cur_cat,
        cur_visa,
        cur_reloc,
        cur_sen,
        cur_mgr,
    ) = row

    t = title or ""
    t_en = title_en or ""
    d = (desc or "")[:1500]
    d_en = (desc_en or "")[:1500]
    raw_loc = loc or ""

    out: dict[str, Any] = {
        "jid": jid,
        "pdate": pdate,
        "emp": None,
        "rem": None,
        "exp": None,
        "edu": None,
        "cat": None,
        "visa": None,
        "reloc": None,
        "sen": None,
        "mgr": None,
    }

    up_q = _map_quals(
        t,
        t_en,
        raw_loc,
        d,
        d_en,
        (cur_emp, cur_rem, cur_exp, cur_edu, cur_cat),
        lookups,
        stats,
        out,
    )
    up_m = _map_meta(
        t,
        t_en,
        d,
        d_en,
        (cur_visa, cur_reloc, cur_sen, cur_mgr),
        stats,
        out,
    )

    return (up_q or up_m), out


def _append_to_buffers(buffers: dict[str, list[Any]], item: dict[str, Any]) -> None:
    buffers["jid"].append(item["jid"])
    buffers["pdate"].append(item["pdate"])
    buffers["emp"].append(item["emp"])
    buffers["rem"].append(item["rem"])
    buffers["exp"].append(item["exp"])
    buffers["edu"].append(item["edu"])
    buffers["cat"].append(item["cat"])
    buffers["visa"].append(item["visa"])
    buffers["reloc"].append(item["reloc"])
    buffers["sen"].append(item["sen"])
    buffers["mgr"].append(item["mgr"])


def _flush_buffers(write_cur: psycopg.Cursor, buffers: dict[str, list[Any]]) -> int:
    cnt = len(buffers["jid"])
    if cnt == 0:
        return 0
    write_cur.execute(
        UPDATE_SQL,
        (
            buffers["jid"],
            buffers["pdate"],
            buffers["emp"],
            buffers["rem"],
            buffers["exp"],
            buffers["edu"],
            buffers["cat"],
            buffers["visa"],
            buffers["reloc"],
            buffers["sen"],
            buffers["mgr"],
        ),
    )
    for buf in buffers.values():
        buf.clear()
    return cnt


def run_retroactive_backfill() -> None:
    t0 = time.time()
    print("=" * 70)
    print("Starting retroactive qualification backfill on core.jobs...")
    print("=" * 70, flush=True)

    lookups = _load_reference_maps()
    emp_map, remote_map, exp_map, edu_map, cat_map = lookups
    print(
        f"Loaded lookups: {len(emp_map)} emp, {len(remote_map)} remote, "
        f"{len(exp_map)} exp, {len(edu_map)} edu, {len(cat_map)} cat",
        flush=True,
    )

    write_conn = psycopg.connect(DATABASE_URL)
    write_conn.autocommit = True
    write_cur = write_conn.cursor()
    read_conn = psycopg.connect(DATABASE_URL)

    stats = {
        "employment_type_id": 0,
        "remote_work_type_id": 0,
        "experience_level_id": 0,
        "education_level_id": 0,
        "job_category_id": 0,
        "visa_sponsorship": 0,
        "relocation_support": 0,
        "seniority_role_type": 0,
        "is_managerial": 0,
    }
    total_inspected = 0
    total_updated = 0

    buffers: dict[str, list[Any]] = {
        "jid": [],
        "pdate": [],
        "emp": [],
        "rem": [],
        "exp": [],
        "edu": [],
        "cat": [],
        "visa": [],
        "reloc": [],
        "sen": [],
        "mgr": [],
    }

    with read_conn.transaction():
        stream_cur = read_conn.cursor(name="qual_stream")
        stream_cur.execute(CANDIDATES_SQL)

        while True:
            rows = stream_cur.fetchmany(STREAM_BATCH_SIZE)
            if not rows:
                break

            for r in rows:
                total_inspected += 1
                has_update, out = _extract_job_updates(r, lookups, stats)
                if has_update:
                    _append_to_buffers(buffers, out)

            if len(buffers["jid"]) >= 2000:
                total_updated += _flush_buffers(write_cur, buffers)
                elapsed = time.time() - t0
                rate = total_inspected / elapsed if elapsed > 0 else 0
                print(
                    f"Inspected: {total_inspected:,} | Updated: {total_updated:,} | "
                    f"Rate: {rate:,.0f} rows/s | Elapsed: {elapsed:.1f}s",
                    flush=True,
                )

        total_updated += _flush_buffers(write_cur, buffers)

    read_conn.close()
    write_conn.close()

    elapsed = time.time() - t0
    rate = total_inspected / elapsed if elapsed > 0 else 0
    print("=" * 70, flush=True)
    print("Retroactive qualification backfill COMPLETE!", flush=True)
    print(f"Total candidate rows inspected: {total_inspected:,}", flush=True)
    print(f"Total jobs updated in DB:       {total_updated:,}", flush=True)
    print(f"Time taken:                     {elapsed:.2f}s ({rate:.0f} rows/s)", flush=True)
    print("-" * 70, flush=True)
    print("New values backfilled by column:", flush=True)
    for col, count in stats.items():
        print(f"  {col:30s}: +{count:,}", flush=True)
    print("=" * 70, flush=True)


if __name__ == "__main__":
    run_retroactive_backfill()
