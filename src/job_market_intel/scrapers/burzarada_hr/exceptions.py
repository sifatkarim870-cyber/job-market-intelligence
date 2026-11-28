"""Exceptions for the Burza rada HZZ (Croatia) scraper."""

from __future__ import annotations


class BurzaradaHrError(Exception):
    """Base exception for all Burza rada HZZ scraper errors."""


class BurzaradaHrFetchError(BurzaradaHrError):
    """Raised when HTTP request to Burza rada fails or returns non-200."""


class BurzaradaHrParseError(BurzaradaHrError):
    """Raised when vacancy HTML cannot be parsed."""
