"""Configuration settings for Burza rada HZZ (Croatia) scraper."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class BurzaradaHrSettings(BaseSettings):
    """Runtime configuration for Burza rada HZZ scraper."""

    model_config = SettingsConfigDict(
        env_prefix="BURZARADA_HR_",
        case_sensitive=False,
        extra="ignore",
    )

    base_url: str = "https://burzarada.hzz.hr"
    search_url: str = "https://burzarada.hzz.hr/Posloprimac_RadnaMjesta.aspx"
    max_pages: int = 15
    max_jobs_per_run: int = 100
    request_timeout: float = 25.0
    rate_limit_delay: float = 0.4
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
