"""Configuration settings for Jobsplus (Malta) scraper."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class JobsplusMtSettings(BaseSettings):
    """Runtime configuration for Jobsplus Malta scraper."""

    model_config = SettingsConfigDict(
        env_prefix="JOBSPLUS_MT_",
        case_sensitive=False,
        extra="ignore",
    )

    base_url: str = "https://jobsplus.gov.mt"
    list_endpoint: str = "https://jobsplus.gov.mt/Umbraco/Surface/Vacancy/GetVacancyListData"
    detail_endpoint: str = "https://jobsplus.gov.mt/Umbraco/Surface/Vacancy/GetVacancyData"
    max_pages: int = 10
    max_jobs_per_run: int = 100
    request_timeout: float = 25.0
    rate_limit_delay: float = 0.4
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
