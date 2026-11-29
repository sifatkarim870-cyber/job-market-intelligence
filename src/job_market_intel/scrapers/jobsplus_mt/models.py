"""Data models for the Jobsplus (Malta) scraper."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RawJobsplusMtJob(BaseModel):
    """Raw HTML payload and metadata for a single Jobsplus Malta vacancy."""

    model_config = ConfigDict(frozen=True)

    url: str
    job_id: str
    html_content: str
    company_hint: str | None = None


class JobsplusMtPipelineRunResult(BaseModel):
    """Execution summary for a Jobsplus Malta scraper run."""

    raw_count: int = Field(default=0)
    parsed_count: int = Field(default=0)
    validation_passed: bool = Field(default=False)
    cleaned_count: int = Field(default=0)
    inserted_count: int = Field(default=0)
    updated_count: int = Field(default=0)
    unchanged_count: int = Field(default=0)
    failed_count: int = Field(default=0)
    session_id: int | None = Field(default=None)
    issues: list[str] = Field(default_factory=list)
