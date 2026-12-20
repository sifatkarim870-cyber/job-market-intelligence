"""Parser for Jobsplus (Malta) vacancy detail HTML fragments."""

from __future__ import annotations

import html
import re
from datetime import datetime
from typing import Any

from bs4 import BeautifulSoup
from loguru import logger

from job_market_intel.cleaning.common import CleanedJob
from job_market_intel.scrapers.jobsplus_mt.models import RawJobsplusMtJob


class JobsplusMtParser:
    """Extracts structured CleanedJob records from Jobsplus Malta HTML fragments."""

    @staticmethod
    def _clean_text(text: str | None) -> str:
        if not text:
            return ""
        unescaped = html.unescape(text)
        return " ".join(unescaped.split()).strip()

    @staticmethod
    def _parse_date(date_str: str | None) -> str | None:
        """Parse '25 December 2026' or DD/MM/YYYY into YYYY-MM-DD."""
        if not date_str:
            return None
        cleaned = " ".join(date_str.split()).strip()
        for fmt in ("%d %B %Y", "%d %b %Y", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return None

    @staticmethod
    def _parse_salary(salary_text: str | None) -> tuple[float | None, float | None, bool, str, str]:
        """Parse '€7.00 - €10.00 hour' or '€25,000 - €30,000 year'."""
        if not salary_text:
            return None, None, False, "EUR", "yearly"

        lower = salary_text.lower()
        pay_period = "yearly"
        if "hour" in lower or "/hr" in lower:
            pay_period = "hourly"
        elif "week" in lower:
            pay_period = "weekly"
        elif "month" in lower:
            pay_period = "monthly"
        elif "year" in lower or "annum" in lower:
            pay_period = "yearly"

        nums = re.findall(r"(\d[\d,]*\.?\d*)", salary_text)
        parsed_nums: list[float] = []
        for n in nums:
            try:
                val = float(n.replace(",", ""))
                if val > 0:
                    parsed_nums.append(val)
            except ValueError:
                continue

        if not parsed_nums:
            return None, None, False, "EUR", pay_period
        if len(parsed_nums) == 1:
            return parsed_nums[0], parsed_nums[0], True, "EUR", pay_period
        return (
            min(parsed_nums[0], parsed_nums[1]),
            max(parsed_nums[0], parsed_nums[1]),
            True,
            "EUR",
            pay_period,
        )

    def parse_job(self, raw: RawJobsplusMtJob) -> CleanedJob:  # noqa: C901
        """Parse raw Jobsplus Malta HTML fragment into a CleanedJob instance."""
        soup = BeautifulSoup(raw.html_content, "html.parser")

        # 1. Title & Salary
        title_box = soup.select_one(".job-list-content-area__wrapper__detail__title")
        title = ""
        salary_raw = ""
        if title_box:
            h2 = title_box.find("h2")
            h3 = title_box.find("h3")
            title = self._clean_text(h2.get_text() if h2 else None)
            salary_raw = self._clean_text(h3.get_text() if h3 else None)
        if not title:
            title = f"Jobsplus Vacancy {raw.job_id}"

        salary_min, salary_max, salary_disclosed, currency_iso_code, pay_period = self._parse_salary(salary_raw)

        # 2. Tag list (employment type, location, closing date)
        emp_type_raw = ""
        location = "Malta"
        closing_date: str | None = None

        for li in soup.select("ul.tag-list-b > li"):
            txt = self._clean_text(li.get_text())
            icon = li.find("i")
            raw_cls = icon.get("class") if icon else None
            icon_cls = " ".join(raw_cls) if isinstance(raw_cls, list) else str(raw_cls or "")
            if "fa-clock" in icon_cls:
                emp_type_raw = txt
            elif "fa-map-pin" in icon_cls and txt:
                location = txt
                if "malta" not in location.lower() and "gozo" not in location.lower():
                    location = f"{location}, Malta"
            elif "fa-calendar-alt" in icon_cls:
                closing_date = self._parse_date(txt)

        emp_type_code = "full_time"
        emp_lower = emp_type_raw.lower()
        if "part" in emp_lower:
            emp_type_code = "part_time"
        elif "contract" in emp_lower or "definite" in emp_lower:
            emp_type_code = "contract"
        elif "intern" in emp_lower or "apprentice" in emp_lower:
            emp_type_code = "internship"

        # 3. Company
        company = self._clean_text(raw.company_hint) or "Confidential Employer"

        # 4. Description (top-level <p> blocks before accordion-list)
        desc_parts: list[str] = []
        for child in soup.find_all("p", recursive=False):
            t = self._clean_text(child.get_text("\n"))
            if t:
                desc_parts.append(t)
        if not desc_parts:
            # Fallback: all <p> outside .accordion-list
            acc = soup.select_one("ul.accordion-list")
            acc_ps = set(acc.find_all("p")) if acc else set()
            for p in soup.find_all("p"):
                if p not in acc_ps:
                    t = self._clean_text(p.get_text("\n"))
                    if t and "cannot apply for this vacancy" not in t.lower():
                        desc_parts.append(t)

        desc_text = "\n\n".join(desc_parts).strip() or title
        words = len(desc_text.split())

        # 5. Competencies / Skills from accordion
        skills: list[str] = []
        for li in soup.select("ul.accordion-list li"):
            txt = self._clean_text(li.get_text())
            if txt and len(txt) < 60 and "profile" not in txt.lower() and "language" not in txt.lower():
                if txt not in skills and len(skills) < 10:
                    skills.append(txt)

        raw_payload: dict[str, Any] = {
            "url": raw.url,
            "job_id": raw.job_id,
            "title": title,
            "company": company,
            "location": location,
            "salary_raw": salary_raw,
            "employment_type_raw": emp_type_raw,
            "closing_date": closing_date,
        }

        return CleanedJob(
            source_job_id=raw.job_id,
            job_title=title,
            company_name=company,
            company_logo_url=None,
            skills=skills,
            location_cleaned=location,
            salary_min=salary_min,
            salary_max=salary_max,
            salary_disclosed=salary_disclosed,
            description_clean=desc_text,
            word_count=words,
            apply_url=raw.url,
            original_url=raw.url,
            posting_date=None,
            closing_date=closing_date,
            data_quality_score=0.95 if words > 20 else 0.75,
            raw_payload=raw_payload,
            currency_iso_code=currency_iso_code,
            pay_period=pay_period,
            employment_type_code=emp_type_code,
        )

    def parse_jobs(self, raw_jobs: list[RawJobsplusMtJob]) -> list[CleanedJob]:
        """Batch-parse raw Jobsplus Malta job fragments into CleanedJob instances."""
        cleaned: list[CleanedJob] = []
        for raw in raw_jobs:
            try:
                job = self.parse_job(raw)
                cleaned.append(job)
            except Exception as exc:
                logger.warning("Error parsing Jobsplus Malta vacancy {}: {}", raw.job_id, exc)
        return cleaned
