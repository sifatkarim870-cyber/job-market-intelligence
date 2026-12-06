"""Raw data model for a single Ajira TZ vacancy."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawAjiraTzJob:
    """Minimal parsed representation of one Ajira Portal Tanzania vacancy."""

    vacancy_id: int
    scheme_id: int | None
    scheme_code_no: str | None  # vacancy title / post name
    employer_id: int | None
    employer_name: str | None
    duties_html: str | None
    qualifications_html: str | None
    salary_scale_name: str | None
    open_date: str | None  # ISO datetime string e.g. "2026-11-13T00:00"
    close_date: str | None
    no_of_post: int | None
    status_text: str | None
    raw: dict = field(default_factory=dict, repr=False)
