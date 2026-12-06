"""Parser for Burza rada HZZ (Croatia) vacancy detail pages."""

from __future__ import annotations

import html
import re
from datetime import datetime
from typing import Any

from bs4 import BeautifulSoup
from loguru import logger

from job_market_intel.cleaning.common import CleanedJob
from job_market_intel.scrapers.burzarada_hr.models import RawBurzaradaHrJob


class BurzaradaHrParser:
    """Extracts structured CleanedJob records from Burza rada HZZ raw HTML pages."""

    @staticmethod
    def _clean_text(text: str | None) -> str:
        if not text:
            return ""
        unescaped = html.unescape(text)
        return " ".join(unescaped.split()).strip()

    @staticmethod
    def _parse_croatian_date(date_str: str | None) -> str | None:
        """Parse DD.MM.YYYY. into YYYY-MM-DD."""
        if not date_str:
            return None
        match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", date_str)
        if not match:
            return None
        try:
            dt = datetime(int(match.group(3)), int(match.group(2)), int(match.group(1)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            return None

    def parse_job(self, raw: RawBurzaradaHrJob) -> CleanedJob:  # noqa: C901
        """Parse raw Burza rada HZZ HTML into a CleanedJob instance."""
        soup = BeautifulSoup(raw.html_content, "html.parser")
        main = soup.find("main") or soup.find(id=re.compile(r"MainContent", re.I)) or soup.body or soup
        lines = [line.strip() for line in main.get_text("\n").split("\n") if line.strip()]

        # 1. Job Title (first non-empty line inside MainContent)
        title = self._clean_text(lines[0]) if lines else ""
        if not title and soup.title:
            title = self._clean_text((soup.title.string or "").split("|")[0])
        if not title:
            title = f"Radno mjesto {raw.job_id}"

        # 2. Extract structured key-value lines
        location: str | None = None
        company: str | None = None
        emp_type_raw: str | None = None
        hours_raw: str | None = None
        valid_from_raw: str | None = None
        valid_to_raw: str | None = None
        desc_lines: list[str] = []
        in_desc = False

        for idx, line in enumerate(lines):
            lower_line = line.lower()
            next_val = lines[idx + 1] if idx + 1 < len(lines) else None

            if lower_line == "mjesto rada:" and next_val:
                location = self._clean_text(next_val)
            elif lower_line == "vrsta zaposlenja:" and next_val:
                emp_type_raw = self._clean_text(next_val)
            elif lower_line == "radno vrijeme:" and next_val:
                hours_raw = self._clean_text(next_val)
            elif "vrijedi od:" in lower_line and next_val:
                valid_from_raw = self._clean_text(next_val)
            elif "vrijedi do:" in lower_line and next_val:
                valid_to_raw = self._clean_text(next_val)
            elif lower_line == "poslodavac:" and next_val:
                company = self._clean_text(next_val)
                in_desc = False
            elif lower_line in ("opis posla:", "opis poslova:"):
                in_desc = True
            elif in_desc:
                if lower_line in ("poslodavac", "poslodavac:", "kontakt:", "kontakt"):
                    in_desc = False
                else:
                    desc_lines.append(line)

        if not company:
            company = "Confidential Employer"

        if location:
            if "hrvatska" not in location.lower() and "croatia" not in location.lower():
                location = f"{location}, Croatia"
        else:
            location = "Croatia"

        # 3. Dates
        posting_date = self._parse_croatian_date(valid_from_raw)
        closing_date = self._parse_croatian_date(valid_to_raw)

        # 4. Employment Type
        emp_type_code = "full_time"
        combined_type = f"{emp_type_raw or ''} {hours_raw or ''}".lower()
        if "nepuno" in combined_type or "pola" in combined_type:
            emp_type_code = "part_time"
        elif "neodređeno" in combined_type or "puno radno vrijeme" in combined_type:
            emp_type_code = "full_time"
        elif "određeno" in combined_type or "sezonski" in combined_type:
            emp_type_code = "contract"
        elif "pripravnik" in combined_type or "stručno osposobljavanje" in combined_type:
            emp_type_code = "internship"

        # 5. Description
        desc_text = "\n".join(desc_lines).strip()
        if not desc_text:
            desc_text = title
            if emp_type_raw:
                desc_text += f" | {emp_type_raw}"
            if hours_raw:
                desc_text += f" | {hours_raw}"

        words = len(desc_text.split())

        # 6. Skills (basic keyword extraction)
        skills: list[str] = []
        for word in re.findall(r"[A-Za-z#+]{2,}", desc_text):
            w_lower = word.lower()
            if w_lower in (
                "python",
                "java",
                "sql",
                "excel",
                "word",
                "autocad",
                "sap",
                "engleski",
                "njemački",
                "marketing",
                "prodaja",
                "logistika",
            ):
                norm = word.capitalize()
                if norm not in skills:
                    skills.append(norm)

        sections: dict[str, Any] = {
            "employment_type_raw": emp_type_raw,
            "working_hours_raw": hours_raw,
            "description": desc_text,
        }

        raw_payload = {
            "url": raw.url,
            "job_id": raw.job_id,
            "title": title,
            "company": company,
            "location": location,
            "sections": sections,
        }

        return CleanedJob(
            source_job_id=raw.job_id,
            job_title=title,
            company_name=company,
            company_logo_url=None,
            skills=skills,
            location_cleaned=location,
            salary_min=None,
            salary_max=None,
            salary_disclosed=False,
            description_clean=desc_text,
            word_count=words,
            apply_url=raw.url,
            original_url=raw.url,
            posting_date=posting_date,
            closing_date=closing_date,
            data_quality_score=0.95 if words > 20 else 0.75,
            raw_payload=raw_payload,
            currency_iso_code="EUR",
            pay_period="monthly",
            employment_type_code=emp_type_code,
        )

    def parse_jobs(self, raw_jobs: list[RawBurzaradaHrJob]) -> list[CleanedJob]:
        """Batch-parse raw Burza rada HZZ job pages into CleanedJob instances."""
        cleaned: list[CleanedJob] = []
        for raw in raw_jobs:
            try:
                job = self.parse_job(raw)
                cleaned.append(job)
            except Exception as exc:
                logger.warning("Error parsing Burza rada HZZ vacancy {}: {}", raw.job_id, exc)
        return cleaned
