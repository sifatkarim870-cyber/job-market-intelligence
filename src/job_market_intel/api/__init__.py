"""Authenticated REST API layer exposing job-market analytics and ML benchmarks."""

from __future__ import annotations

from job_market_intel.api.auth import AuthenticatedCaller, authenticate_api_key, verify_api_key_hash
from job_market_intel.api.server import ApiRequestHandler, serve_api

__all__ = [
    "ApiRequestHandler",
    "AuthenticatedCaller",
    "authenticate_api_key",
    "serve_api",
    "verify_api_key_hash",
]
