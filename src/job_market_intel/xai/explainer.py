"""Explainable AI (XAI) feature attribution and provenance reporting (Step 4.4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from sklearn.inspection import permutation_importance
from sklearn.pipeline import Pipeline


@dataclass(frozen=True)
class FeatureContribution:
    feature: str
    contribution: float


@dataclass(frozen=True)
class LocalExplanation:
    base_value: float
    prediction: float
    top_contributions: list[FeatureContribution]
    all_contributions_sum: float
    #: Phase 5.5: self-describing attribution method so reports/artifacts never
    #: masquerade as SHAP. Consumers must respect this label.
    method: str = ""


def explain_linear_prediction(
    pipeline: Pipeline,
    row_df: pd.DataFrame,
    background_mean: np.ndarray | None = None,
    *,
    top_k: int = 10,
) -> LocalExplanation:
    """Compute exact SHAP-equivalent additive attributions for a linear Pipeline.

    For a linear regressor ``y = intercept + w^T x``, the attribution of feature
    ``i`` relative to background expectation ``E[x]`` is ``w_i * (x_i - E[x_i])``.
    By linearity, ``base_value + sum(all_contributions) == prediction`` exactly.
    This is the exact SHAP value for linear models (method label
    ``exact_additive_linear_shap_equivalent``). For tree/forest models the
    ablations in :func:`explain_tree_prediction` are only an approximation and
    are labelled as such -- SHAP itself is not a dependency of this package.
    """
    features_step = pipeline.named_steps["features"]
    reg_step = pipeline.named_steps["reg"]
    if not hasattr(reg_step, "coef_"):
        raise TypeError("explain_linear_prediction requires a linear estimator with coef_")

    x_mat = features_step.transform(row_df.iloc[[0]])
    x_vec = np.asarray(x_mat.toarray() if hasattr(x_mat, "toarray") else x_mat, dtype=float).ravel()
    coef = np.asarray(reg_step.coef_, dtype=float).ravel()
    intercept = float(np.asarray(reg_step.intercept_).ravel()[0])

    bg = np.zeros_like(x_vec) if background_mean is None else np.asarray(background_mean, dtype=float).ravel()
    base_value = float(intercept + np.dot(coef, bg))
    contribs = coef * (x_vec - bg)
    pred = float(pipeline.predict(row_df.iloc[[0]])[0])

    names = list(features_step.get_feature_names_out())
    ranked_idx = np.argsort(np.abs(contribs))[::-1][:top_k]
    top = [FeatureContribution(feature=str(names[i]), contribution=float(contribs[i])) for i in ranked_idx]

    return LocalExplanation(
        base_value=base_value,
        prediction=pred,
        top_contributions=top,
        all_contributions_sum=float(contribs.sum()),
        method="exact_additive_linear_shap_equivalent",
    )


def compute_global_permutation_importance(
    pipeline: Pipeline,
    X_val: pd.DataFrame,
    y_val: np.ndarray,
    *,
    n_repeats: int = 5,
    random_state: int = 42,
) -> list[dict[str, Any]]:
    """Compute model-agnostic permutation importance on raw input columns."""
    res = permutation_importance(
        pipeline,
        X_val,
        y_val,
        n_repeats=n_repeats,
        random_state=random_state,
        scoring="neg_mean_absolute_error",
    )
    cols = list(X_val.columns)
    items = [
        {
            "feature": cols[i],
            "importance_mean": float(res.importances_mean[i]),
            "importance_std": float(res.importances_std[i]),
            # Phase 5.5: explicit method so a consumer cannot mistake
            # permutation importance for SHAP.
            "method": "permutation_importance",
        }
        for i in range(len(cols))
    ]
    items.sort(key=lambda d: d["importance_mean"], reverse=True)
    return items
