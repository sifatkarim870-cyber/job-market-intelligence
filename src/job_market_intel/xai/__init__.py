"""Explainable AI components: additive feature attribution and permutation importance."""

from __future__ import annotations

from job_market_intel.xai.explainer import (
    FeatureContribution,
    LocalExplanation,
    compute_global_permutation_importance,
    explain_linear_prediction,
)
from job_market_intel.xai.tree_explainer import explain_tree_prediction

__all__ = [
    "FeatureContribution",
    "LocalExplanation",
    "compute_global_permutation_importance",
    "explain_linear_prediction",
    "explain_tree_prediction",
]
