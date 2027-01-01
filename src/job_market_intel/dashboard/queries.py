"""Read-only analytical queries for the live local Job Market Intelligence dashboard."""

from __future__ import annotations

import pathlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

from job_market_intel.db.engine import get_engine

#: Repo-root reports directory, anchored to this module so dashboard reads work
#: regardless of the process CWD (Phase 2B.4; the canary runner writes here).
REPORTS_DIR = pathlib.Path(__file__).resolve().parents[3] / "reports"

DEFAULT_TTL_SECONDS = 20.0
#: Phase 4.1: hard cap on distinct cache keys. Dashboard filter combinations
#: are a small finite set (~6 sections x filters); a cap prevents an unbounded
#: map when arbitrary filter strings are submitted (the pre-4.1 `_CACHE` grew
#: 7 -> 1,007 keys in a 1,000-key synthetic probe).
DEFAULT_CACHE_MAX_ENTRIES = 512


class _TTLCache:
    """Small, thread-safe TTL + bounded-LRU cache for dashboard query results.

    Phase 4.1. Each entry carries its own TTL (the old ``_cached`` honoured a
    per-call ttl; keep that contract), expired entries are swept on access,
    and insertion order (LRU) bounds the map at ``max_entries`` -- so a flood
    of distinct filter tuples cannot grow memory without bound (the pre-4.1
    ``_CACHE`` grew 7 -> 1,007 keys in a 1,000-key synthetic probe).
    """

    def __init__(self, max_entries: int = DEFAULT_CACHE_MAX_ENTRIES):
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._data: OrderedDict[tuple[Any, ...], tuple[float, float, Any]] = OrderedDict()

    def _sweep(self, now: float) -> None:
        stale = [k for k, (ts, ttl, _) in self._data.items() if (now - ts) >= ttl]
        for k in stale:
            self._data.pop(k, None)

    def get(self, key: tuple[Any, ...], *, force: bool = False) -> tuple[bool, Any]:
        """Return (hit, value) respecting each entry's TTL unless ``force``."""
        now = time.monotonic()
        with self._lock:
            if force:
                return False, None
            self._sweep(now)
            hit = self._data.get(key)
            if hit is not None and (now - hit[0]) < hit[1]:
                self._data.move_to_end(key)
                return True, hit[2]
            if hit is not None:
                self._data.pop(key, None)
            return False, None

    def put(self, key: tuple[Any, ...], value: Any, ttl: float) -> None:
        now = time.monotonic()
        with self._lock:
            self._sweep(now)
            self._data[key] = (now, ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_CACHE = _TTLCache()


@dataclass(frozen=True)
class DashboardFilters:
    days: int = 30
    country: str = "ALL"
    source: str = "ALL"
    language: str = "ALL"
    remote_type: str = "ALL"
    experience_level: str = "ALL"

    def cache_key(self, section: str) -> tuple[Any, ...]:
        return (
            section,
            self.days,
            self.country,
            self.source,
            self.language,
            self.remote_type,
            self.experience_level,
        )


def _cached(key: tuple[Any, ...], ttl: float, fn: Any, force: bool = False) -> Any:
    hit, value = _CACHE.get(key, force=force)
    if hit:
        return value
    val = fn()
    _CACHE.put(key, val, ttl)
    return val


def cache_clear() -> None:
    """Drop all cached dashboard results (used by tests and forced refreshes)."""
    _CACHE.clear()


#: Phase 4.4: closed-enum filter allowlists. Values come from the ref.* tables
#: (verified 2027-01-01); the server + queries only ever see "ALL" or one of
#: these, so a hand-crafted filter cannot force an arbitrary scan / cache key.
ALLOWED_REMOTE_TYPES = frozenset(
    {
        "Hybrid",
        "On-site",
        "Remote (City-restricted)",
        "Remote (Country-restricted)",
        "Remote (Global)",
        "Remote (Region-restricted)",
    }
)
ALLOWED_EXPERIENCE_LEVELS = frozenset(
    {
        "Entry-level",
        "Executive/C-level",
        "Junior",
        "Lead",
        "Mid-level",
        "Principal/Staff",
        "Senior",
    }
)
#: Open-ended strings (country/source/language): cap length so a huge payload
#: cannot bloat the cache key; exact sets come from the options endpoints and
#: are bounded by the cache.
MAX_FILTER_STRING_LEN = 64
MAX_DAYS = 3650  # ~10 years


def validate_filters(filters: DashboardFilters) -> DashboardFilters:
    """Sanitize dashboard filter inputs (Phase 4.4).

    - clamps ``days`` to ``[0, MAX_DAYS]``,
    - coerces unknown ``remote_type`` / ``experience_level`` to ``ALL``
      (an out-of-scope value no longer creates a distinct cache slot or a
      scan that can never match),
    - truncates oversized open-ended strings to ``ALL``.

    Values are still bound via ``:param`` in ``_build_where`` (never
    concatenated); this is a value-level gate.
    """
    return DashboardFilters(
        days=min(max(0, int(filters.days)), MAX_DAYS),
        country=filters.country if len(filters.country) <= MAX_FILTER_STRING_LEN else "ALL",
        source=filters.source if len(filters.source) <= MAX_FILTER_STRING_LEN else "ALL",
        language=filters.language if len(filters.language) <= MAX_FILTER_STRING_LEN else "ALL",
        remote_type=filters.remote_type if filters.remote_type in ALLOWED_REMOTE_TYPES else "ALL",
        experience_level=(filters.experience_level if filters.experience_level in ALLOWED_EXPERIENCE_LEVELS else "ALL"),
    )


def _build_where(filters: DashboardFilters) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}

    if filters.days > 0:
        clauses.append("j.first_scraped_at >= NOW() - (:days * INTERVAL '1 day')")
        params["days"] = int(filters.days)

    if filters.country and filters.country != "ALL":
        clauses.append("COALESCE(c.country_name, 'Unknown') = :country")
        params["country"] = filters.country

    if filters.source and filters.source != "ALL":
        clauses.append("s.source_code = :source")
        params["source"] = filters.source

    if filters.language and filters.language != "ALL":
        if filters.language == "__NULL__":
            clauses.append("(j.language_code IS NULL OR j.language_code = '')")
        else:
            clauses.append("j.language_code = :language")
            params["language"] = filters.language

    if filters.remote_type and filters.remote_type != "ALL":
        clauses.append("COALESCE(rwt.label, 'Unspecified') = :remote_type")
        params["remote_type"] = filters.remote_type

    if filters.experience_level and filters.experience_level != "ALL":
        clauses.append("COALESCE(el.label, 'Unspecified') = :experience_level")
        params["experience_level"] = filters.experience_level

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params


_BASE_JOINS = """
FROM core.jobs j
JOIN ref.sources s ON j.source_id = s.source_id
LEFT JOIN ref.locations loc ON j.location_id = loc.location_id
LEFT JOIN ref.countries c ON loc.country_id = c.country_id
LEFT JOIN ref.remote_work_types rwt ON j.remote_work_type_id = rwt.remote_work_type_id
LEFT JOIN ref.experience_levels el ON j.experience_level_id = el.experience_level_id
"""


def get_filter_options(force: bool = False) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        engine = get_engine()
        with engine.connect() as conn:
            meta = conn.execute(
                text("""
                SELECT COUNT(*) AS total_jobs,
                       MAX(first_scraped_at) AS max_first_scraped,
                       MAX(updated_at) AS max_updated
                FROM core.jobs
            """)
            ).one()

            countries = [
                r[0]
                for r in conn.execute(
                    text("""
                    SELECT c.country_name
                    FROM core.jobs j
                    JOIN ref.locations loc ON j.location_id = loc.location_id
                    JOIN ref.countries c ON loc.country_id = c.country_id
                    GROUP BY c.country_name
                    ORDER BY COUNT(*) DESC
                    LIMIT 120
                """)
                ).fetchall()
            ]

            sources = [
                r[0]
                for r in conn.execute(
                    text("""
                    SELECT s.source_code
                    FROM core.jobs j
                    JOIN ref.sources s ON j.source_id = s.source_id
                    GROUP BY s.source_code
                    ORDER BY COUNT(*) DESC
                """)
                ).fetchall()
            ]

            languages = [
                r[0]
                for r in conn.execute(
                    text("""
                    SELECT COALESCE(NULLIF(j.language_code, ''), '__NULL__') AS lang
                    FROM core.jobs j
                    GROUP BY 1
                    ORDER BY COUNT(*) DESC
                    LIMIT 60
                """)
                ).fetchall()
            ]

            remote_types = [
                r[0]
                for r in conn.execute(
                    text("""
                    SELECT COALESCE(rwt.label, 'Unspecified') AS label
                    FROM core.jobs j
                    LEFT JOIN ref.remote_work_types rwt ON j.remote_work_type_id = rwt.remote_work_type_id
                    GROUP BY 1
                    ORDER BY COUNT(*) DESC
                """)
                ).fetchall()
            ]

            experience_levels = [
                r[0]
                for r in conn.execute(
                    text("""
                    SELECT COALESCE(el.label, 'Unspecified') AS label
                    FROM core.jobs j
                    LEFT JOIN ref.experience_levels el ON j.experience_level_id = el.experience_level_id
                    GROUP BY 1
                    ORDER BY COUNT(*) DESC
                """)
                ).fetchall()
            ]

        return {
            "total_jobs_all_time": int(meta.total_jobs),
            "max_first_scraped": meta.max_first_scraped.isoformat() if meta.max_first_scraped else None,
            "max_updated": meta.max_updated.isoformat() if meta.max_updated else None,
            "countries": countries,
            "sources": sources,
            "languages": languages,
            "remote_types": remote_types,
            "experience_levels": experience_levels,
        }

    return _cached(("filter_options",), 60.0, _run, force=force)


def get_overview_metrics(filters: DashboardFilters, force: bool = False) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        where_sql, params = _build_where(filters)
        engine = get_engine()
        with engine.connect() as conn:
            kpis = conn.execute(
                text(f"""
                    SELECT
                        COUNT(*) AS filtered_jobs,
                        COUNT(DISTINCT s.source_code) AS active_sources,
                        COUNT(DISTINCT c.country_name) FILTER (WHERE c.country_name IS NOT NULL) AS countries_count,
                        COUNT(*) FILTER (
                            WHERE j.language_code = 'en'
                               OR (j.job_title_en IS NOT NULL AND j.job_title_en <> '')
                        ) AS translated_or_en_count,
                        COUNT(*) FILTER (
                            WHERE j.first_scraped_at >= NOW() - INTERVAL '24 hours'
                        ) AS last_24h_jobs,
                        COUNT(*) FILTER (
                            WHERE j.first_scraped_at >= NOW() - INTERVAL '7 days'
                        ) AS last_7d_jobs,
                        MAX(j.first_scraped_at) AS latest_scrape
                    {_BASE_JOINS}
                    {where_sql}
                """),
                params,
            ).one()

            salary_cnt = (
                conn.execute(
                    text(f"""
                    SELECT COUNT(DISTINCT sal.job_id)
                    {_BASE_JOINS}
                    JOIN salary.job_salaries sal ON sal.job_id = j.job_id AND sal.posting_date = j.posting_date
                    {where_sql + (" AND " if where_sql else "WHERE ")}(sal.salary_disclosed = TRUE OR sal.normalized_annual_min_usd IS NOT NULL)
                """),  # noqa: E501
                    params,
                ).scalar()
                or 0
            )

            daily = conn.execute(
                text(f"""
                    SELECT
                        TO_CHAR(DATE(j.first_scraped_at AT TIME ZONE 'Asia/Dhaka'), 'YYYY-MM-DD') AS dt,
                        COUNT(*) AS new_jobs,
                        COUNT(DISTINCT s.source_code) AS sources
                    {_BASE_JOINS}
                    {where_sql}
                    GROUP BY 1
                    ORDER BY 1 ASC
                """),
                params,
            ).fetchall()

            top_sources = conn.execute(
                text(f"""
                    SELECT s.source_code AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    {where_sql}
                    GROUP BY s.source_code
                    ORDER BY cnt DESC
                    LIMIT 15
                """),
                params,
            ).fetchall()

            top_countries = conn.execute(
                text(f"""
                    SELECT COALESCE(c.country_name, 'Unspecified') AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                    LIMIT 15
                """),
                params,
            ).fetchall()

            continents = conn.execute(
                text(f"""
                    SELECT COALESCE(c.continent, 'Unspecified') AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                """),
                params,
            ).fetchall()

        filtered_total = int(kpis.filtered_jobs or 0)
        return {
            "kpis": {
                "filtered_jobs": filtered_total,
                "active_sources": int(kpis.active_sources or 0),
                "countries_count": int(kpis.countries_count or 0),
                "translated_pct": round((kpis.translated_or_en_count / filtered_total * 100), 1)
                if filtered_total
                else 0.0,
                "salary_pct": round((salary_cnt / filtered_total * 100), 1) if filtered_total else 0.0,
                "salary_count": int(salary_cnt),
                "last_24h_jobs": int(kpis.last_24h_jobs or 0),
                "last_7d_jobs": int(kpis.last_7d_jobs or 0),
                "latest_scrape": kpis.latest_scrape.isoformat() if kpis.latest_scrape else None,
            },
            "daily_trend": [{"date": r.dt, "new_jobs": int(r.new_jobs), "sources": int(r.sources)} for r in daily],
            "top_sources": [{"label": r.label, "count": int(r.cnt)} for r in top_sources],
            "top_countries": [{"label": r.label, "count": int(r.cnt)} for r in top_countries],
            "continents": [{"label": r.label, "count": int(r.cnt)} for r in continents],
        }

    return _cached(filters.cache_key("overview"), DEFAULT_TTL_SECONDS, _run, force=force)


def get_skills_and_roles(filters: DashboardFilters, force: bool = False) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        where_sql, params = _build_where(filters)
        engine = get_engine()
        with engine.connect() as conn:
            top_skills = conn.execute(
                text(f"""
                    SELECT sk.normalized_skill_name AS label,
                           COALESCE(sc.category_name, 'Other') AS category,
                           COUNT(*) AS cnt
                    {_BASE_JOINS}
                    JOIN bridge.job_skills js ON js.job_id = j.job_id AND js.posting_date = j.posting_date
                    JOIN ref.skills sk ON js.skill_id = sk.skill_id
                    LEFT JOIN ref.skill_categories sc ON sk.skill_category_id = sc.skill_category_id
                    {where_sql}
                    GROUP BY 1, 2
                    ORDER BY cnt DESC
                    LIMIT 25
                """),
                params,
            ).fetchall()

            top_titles = conn.execute(
                text(f"""
                    SELECT COALESCE(njt.normalized_title, NULLIF(j.job_title_en, ''), j.job_title) AS label,
                           COUNT(*) AS cnt
                    {_BASE_JOINS}
                    LEFT JOIN ref.normalized_job_titles njt ON j.normalized_title_id = njt.normalized_title_id
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                    LIMIT 15
                """),
                params,
            ).fetchall()

            categories = conn.execute(
                text(f"""
                    SELECT COALESCE(jc.label, 'Unspecified') AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    LEFT JOIN ref.job_categories jc ON j.job_category_id = jc.job_category_id
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                    LIMIT 15
                """),
                params,
            ).fetchall()

            experience = conn.execute(
                text(f"""
                    SELECT COALESCE(el.label, 'Unspecified') AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                """),
                params,
            ).fetchall()

            education = conn.execute(
                text(f"""
                    SELECT COALESCE(ed.label, 'Unspecified') AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    LEFT JOIN ref.education_levels ed ON j.education_level_id = ed.education_level_id
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                """),
                params,
            ).fetchall()

            remote = conn.execute(
                text(f"""
                    SELECT COALESCE(rwt.label, 'Unspecified') AS label, COUNT(*) AS cnt
                    {_BASE_JOINS}
                    {where_sql}
                    GROUP BY 1
                    ORDER BY cnt DESC
                """),
                params,
            ).fetchall()

        return {
            "top_skills": [{"label": r.label, "category": r.category, "count": int(r.cnt)} for r in top_skills],
            "top_titles": [{"label": r.label, "count": int(r.cnt)} for r in top_titles],
            "categories": [{"label": r.label, "count": int(r.cnt)} for r in categories],
            "experience_levels": [{"label": r.label, "count": int(r.cnt)} for r in experience],
            "education_levels": [{"label": r.label, "count": int(r.cnt)} for r in education],
            "remote_types": [{"label": r.label, "count": int(r.cnt)} for r in remote],
        }

    return _cached(filters.cache_key("skills"), DEFAULT_TTL_SECONDS, _run, force=force)


def get_salary_insights(filters: DashboardFilters, force: bool = False) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        where_sql, params = _build_where(filters)
        extra = (
            "AND sal.normalized_annual_min_usd IS NOT NULL AND sal.normalized_annual_min_usd BETWEEN 1000 AND 1000000"
        )
        where_sal = f"{where_sql} {extra}" if where_sql else f"WHERE 1=1 {extra}"

        engine = get_engine()
        with engine.connect() as conn:
            summary = conn.execute(
                text(f"""
                    SELECT
                        COUNT(*) AS salary_rows,
                        PERCENTILE_CONT(0.5) WITHIN GROUP (
                            ORDER BY COALESCE(
                                (sal.normalized_annual_min_usd + sal.normalized_annual_max_usd) / 2.0,
                                sal.normalized_annual_min_usd
                            )
                        ) AS median_usd,
                        AVG(
                            COALESCE(
                                (sal.normalized_annual_min_usd + sal.normalized_annual_max_usd) / 2.0,
                                sal.normalized_annual_min_usd
                            )
                        ) AS mean_usd
                    {_BASE_JOINS}
                    JOIN salary.job_salaries sal ON sal.job_id = j.job_id AND sal.posting_date = j.posting_date
                    {where_sal}
                """),
                params,
            ).one()

            by_country = conn.execute(
                text(f"""
                    SELECT
                        COALESCE(c.country_name, 'Unspecified') AS label,
                        COUNT(*) AS cnt,
                        PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY sal.normalized_annual_min_usd) AS p25,
                        PERCENTILE_CONT(0.50) WITHIN GROUP (
                            ORDER BY COALESCE(
                                (sal.normalized_annual_min_usd + sal.normalized_annual_max_usd) / 2.0,
                                sal.normalized_annual_min_usd
                            )
                        ) AS median_usd,
                        PERCENTILE_CONT(0.75) WITHIN GROUP (
                            ORDER BY COALESCE(sal.normalized_annual_max_usd, sal.normalized_annual_min_usd)
                        ) AS p75
                    {_BASE_JOINS}
                    JOIN salary.job_salaries sal ON sal.job_id = j.job_id AND sal.posting_date = j.posting_date
                    {where_sal}
                    GROUP BY 1
                    HAVING COUNT(*) >= 5
                    ORDER BY median_usd DESC
                    LIMIT 15
                """),
                params,
            ).fetchall()

            by_category = conn.execute(
                text(f"""
                    SELECT
                        COALESCE(jc.label, 'Unspecified') AS label,
                        COUNT(*) AS cnt,
                        PERCENTILE_CONT(0.50) WITHIN GROUP (
                            ORDER BY COALESCE(
                                (sal.normalized_annual_min_usd + sal.normalized_annual_max_usd) / 2.0,
                                sal.normalized_annual_min_usd
                            )
                        ) AS median_usd
                    {_BASE_JOINS}
                    JOIN salary.job_salaries sal ON sal.job_id = j.job_id AND sal.posting_date = j.posting_date
                    LEFT JOIN ref.job_categories jc ON j.job_category_id = jc.job_category_id
                    {where_sal}
                    GROUP BY 1
                    HAVING COUNT(*) >= 5
                    ORDER BY median_usd DESC
                    LIMIT 15
                """),
                params,
            ).fetchall()

        return {
            "summary": {
                "salary_rows": int(summary.salary_rows or 0),
                "median_usd": round(float(summary.median_usd), 0) if summary.median_usd else 0,
                "mean_usd": round(float(summary.mean_usd), 0) if summary.mean_usd else 0,
            },
            "by_country": [
                {
                    "label": r.label,
                    "count": int(r.cnt),
                    "p25": round(float(r.p25), 0),
                    "median": round(float(r.median_usd), 0),
                    "p75": round(float(r.p75), 0),
                }
                for r in by_country
            ],
            "by_category": [
                {"label": r.label, "count": int(r.cnt), "median": round(float(r.median_usd), 0)} for r in by_category
            ],
        }

    return _cached(filters.cache_key("salaries"), DEFAULT_TTL_SECONDS, _run, force=force)


def get_pipeline_health(force: bool = False) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        engine = get_engine()
        with engine.connect() as conn:
            trans_daily = conn.execute(
                text("""
                SELECT
                    TO_CHAR(DATE(first_scraped_at AT TIME ZONE 'Asia/Dhaka'), 'YYYY-MM-DD') AS dt,
                    COUNT(*) FILTER (WHERE language_code = 'en') AS lang_en,
                    COUNT(*) FILTER (
                        WHERE language_code IS NOT NULL AND language_code <> '' AND language_code <> 'en'
                          AND job_title_en IS NOT NULL AND job_title_en <> ''
                    ) AS non_en_translated,
                    COUNT(*) FILTER (
                        WHERE language_code IS NULL OR language_code = ''
                    ) AS lang_null
                FROM core.jobs
                WHERE first_scraped_at >= NOW() - INTERVAL '14 days'
                GROUP BY 1
                ORDER BY 1 ASC
            """)
            ).fetchall()

            trans_by = conn.execute(
                text("""
                SELECT COALESCE(NULLIF(translated_by, ''), 'Untagged / Pending') AS label,
                       COUNT(*) AS cnt
                FROM core.jobs
                GROUP BY 1
                ORDER BY cnt DESC
                LIMIT 10
            """)
            ).fetchall()

            ci_shards = conn.execute(
                text("""
                SELECT
                    TO_CHAR(DATE(merged_at AT TIME ZONE 'Asia/Dhaka'), 'YYYY-MM-DD') AS dt,
                    COUNT(*) AS shard_count,
                    COALESCE(SUM(rows_in_shard), 0) AS in_shard,
                    COALESCE(SUM(rows_inserted), 0) AS inserted,
                    COALESCE(SUM(rows_conflict), 0) AS conflict
                FROM public.ci_merged_shards
                WHERE merged_at >= NOW() - INTERVAL '14 days'
                GROUP BY 1
                ORDER BY 1 DESC
            """)
            ).fetchall()

            latest_jobs = conn.execute(
                text("""
                SELECT
                    j.job_id,
                    s.source_code,
                    COALESCE(c.country_name, '—') AS country,
                    COALESCE(NULLIF(j.job_title_en, ''), j.job_title) AS title,
                    COALESCE(NULLIF(j.language_code, ''), 'pending') AS lang,
                    TO_CHAR(j.first_scraped_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI:SS') AS scraped_at
                FROM core.jobs j
                JOIN ref.sources s ON j.source_id = s.source_id
                LEFT JOIN ref.locations loc ON j.location_id = loc.location_id
                LEFT JOIN ref.countries c ON loc.country_id = c.country_id
                ORDER BY j.first_scraped_at DESC
                LIMIT 25
            """)
            ).fetchall()

        return {
            "translation_daily": [
                {
                    "date": r.dt,
                    "en": int(r.lang_en),
                    "translated": int(r.non_en_translated),
                    "pending": int(r.lang_null),
                }
                for r in trans_daily
            ],
            "translated_by": [{"label": r.label, "count": int(r.cnt)} for r in trans_by],
            "ci_shards": [
                {
                    "date": r.dt,
                    "shards": int(r.shard_count),
                    "in_shard": int(r.in_shard),
                    "inserted": int(r.inserted),
                    "conflict": int(r.conflict),
                }
                for r in ci_shards
            ],
            "latest_jobs": [
                {
                    "job_id": str(r.job_id),
                    "source": r.source_code,
                    "country": r.country,
                    "title": r.title,
                    "lang": r.lang,
                    "scraped_at": r.scraped_at,
                }
                for r in latest_jobs
            ],
        }

    return _cached(("pipeline",), DEFAULT_TTL_SECONDS, _run, force=force)


def get_daily_skill_demand(limit: int = 30, force: bool = False) -> dict[str, Any]:
    """Return top skills from analytics.skill_demand_daily aggregated across countries."""

    def _run() -> dict[str, Any]:
        with get_engine().connect() as conn:
            top_rows = conn.execute(
                text(
                    """
                    SELECT sk.skill_name, SUM(d.job_count) AS total_mentions
                    FROM analytics.skill_demand_daily d
                    JOIN ref.skills sk ON sk.skill_id = d.skill_id
                    GROUP BY sk.skill_name
                    ORDER BY total_mentions DESC
                    LIMIT :limit
                    """
                ),
                {"limit": limit},
            ).all()
            trend_rows = conn.execute(
                text(
                    """
                    SELECT to_char(stat_date, 'YYYY-MM-DD') AS dt, SUM(job_count) AS mentions
                    FROM analytics.skill_demand_daily
                    GROUP BY stat_date
                    ORDER BY stat_date DESC
                    LIMIT 90
                    """
                )
            ).all()
        return {
            "top_skills": [{"skill": r[0], "mentions": int(r[1])} for r in top_rows],
            "daily_mentions": [{"date": r[0], "mentions": int(r[1])} for r in reversed(trend_rows)],
        }

    return _cached(("daily_skill_demand", limit), DEFAULT_TTL_SECONDS, _run, force=force)


def get_ml_benchmark_summary() -> dict[str, Any]:
    """Return the latest saved ML benchmark JSON if present."""
    import json

    path = REPORTS_DIR / "ml_artifacts" / "salary_benchmark.json"
    if not path.is_file():
        return {"status": "not_run", "results": []}
    return json.loads(path.read_text(encoding="utf-8"))


def get_scraper_health(stale_hours: int = 6, force: bool = False) -> dict[str, Any]:
    """Return scraper session health, recent failures, stale ``running`` counts,
    the latest canary verdict summary, and the last scraper_logs rows (Phase 2B.4)."""

    def _latest_canary() -> dict[str, Any]:
        import json as _json

        # Anchored to the module; the canary runner writes reports/ under the
        # repo root, so a CWD-indifferent lookup never misses it.
        canaries = sorted(REPORTS_DIR.glob("canary_*.json"))
        if not canaries:
            return {"present": False, "counts": {}, "results": []}
        blob = _json.loads(canaries[-1].read_text(encoding="utf-8"))
        counts = dict(blob.get("counts") or {})
        results = blob.get("results") or []
        non_ok = [r for r in results if r.get("status") != "OK"]
        return {
            "present": True,
            "file": canaries[-1].name,
            "counts": counts,
            "total": len(results),
            "non_ok": [{"code": r.get("code"), "status": r.get("status")} for r in non_ok[:25]],
        }

    def _recent_logs(limit: int = 10) -> list[dict[str, Any]]:
        engine = get_engine()
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT log_level, message, logged_at FROM ops.scraper_logs ORDER BY logged_at DESC LIMIT :limit"),
                {"limit": limit},
            ).all()
        return [{"level": str(r[0]), "message": str(r[1]), "logged_at": str(r[2])} for r in rows]

    def _run() -> dict[str, Any]:
        engine = get_engine()
        with engine.connect() as conn:
            status_rows = conn.execute(
                text(
                    """
                    SELECT status, count(*)
                    FROM ops.scraping_sessions
                    GROUP BY status
                    ORDER BY count(*) DESC
                    """
                )
            ).all()
            stale_running = conn.execute(
                text(
                    """
                    SELECT count(*)
                    FROM ops.scraping_sessions
                    WHERE status = 'running'
                      AND started_at < now() - make_interval(hours => :hrs)
                    """
                ),
                {"hrs": stale_hours},
            ).scalar_one()
            recent_failures = conn.execute(
                text(
                    """
                    SELECT COALESCE(error_type, 'unknown') AS error_type,
                           http_status,
                           count(*)
                    FROM ops.failed_scrapes
                    WHERE NOT resolved
                    GROUP BY 1, 2
                    ORDER BY 3 DESC
                    LIMIT 10
                    """
                )
            ).all()
        return {
            "session_statuses": {str(r[0]): int(r[1]) for r in status_rows},
            "stale_running_sessions": int(stale_running),
            "stale_threshold_hours": int(stale_hours),
            "unresolved_failures": [
                {"error_type": str(r[0]), "http_status": r[1], "count": int(r[2])} for r in recent_failures
            ],
            "latest_canary": _latest_canary(),
            "recent_scraper_logs": _recent_logs(),
        }

    return _cached(("scraper_health", stale_hours), DEFAULT_TTL_SECONDS, _run, force=force)


def reap_stale_scraping_sessions(stale_hours: int = 6, *, dry_run: bool = True) -> dict[str, Any]:
    """Identify (and optionally mark failed) ``ops.scraping_sessions`` stuck in ``running``."""
    engine = get_engine()
    if dry_run:
        with engine.connect() as conn:
            count = conn.execute(
                text(
                    """
                    SELECT count(*)
                    FROM ops.scraping_sessions
                    WHERE status = 'running'
                      AND started_at < now() - make_interval(hours => :hrs)
                    """
                ),
                {"hrs": stale_hours},
            ).scalar_one()
        return {"dry_run": True, "stale_hours": stale_hours, "would_reap": int(count), "reaped": 0}

    with engine.begin() as conn:
        res = conn.execute(
            text(
                """
                UPDATE ops.scraping_sessions
                SET status = 'failed',
                    finished_at = COALESCE(finished_at, now())
                WHERE status = 'running'
                  AND started_at < now() - make_interval(hours => :hrs)
                """
            ),
            {"hrs": stale_hours},
        )
        reaped = int(res.rowcount or 0)
    return {"dry_run": False, "stale_hours": stale_hours, "would_reap": reaped, "reaped": reaped}
