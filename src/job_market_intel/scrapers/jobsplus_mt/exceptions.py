"""Exceptions for the Jobsplus (Malta) scraper."""

from __future__ import annotations


class JobsplusMtError(Exception):
    """Base exception for all Jobsplus Malta scraper errors."""


class JobsplusMtFetchError(JobsplusMtError):
    """Raised when HTTP request to Jobsplus fails or returns non-200."""


class JobsplusMtParseError(JobsplusMtError):
    """Raised when vacancy HTML cannot be parsed."""
