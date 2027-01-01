"""Tree-model local explanation via leave-one-feature-out ablation (P3.7).

``explain_linear_prediction`` (explainer.py) gives exact additive attributions
for the Ridge baseline, but the best salary model is a
``HistGradientBoostingRegressor`` with no ``coef_``. This module provides a
small, dependency-free attribution path for tree models: it evaluates the
full-row prediction and the prediction with each encoded feature replaced by
its training-average value, and reports the difference as that feature's
contribution. This is an ablation approximation, NOT exact SHAP-style
additivity (documented limitation -- a future pass can swap in shap's
TreeExplainer if exact additive attributions are required).
"""

from __future__ import annotations

import numpy as np
from sklearn.base import BaseEstimator

from job_market_intel.xai.explainer import FeatureContribution, LocalExplanation


def explain_tree_prediction(
    regressor: BaseEstimator,
    x_vec: np.ndarray,
    background: np.ndarray,
    feature_names: list[str],
    *,
    top_k: int = 10,
) -> LocalExplanation:
    """Ablation attribution for a fitted tree regressor on one dense row.

    ``x_vec`` is one already-feature-transformed row and ``background`` the
    training-mean transformed vector of the same shape. ``base_value`` is the
    prediction at the background, ``prediction`` the full-row prediction, and
    each feature's contribution is
    ``prediction - prediction(feature set to its background value)`` (log-space
    when the regressor was trained on ``log1p`` targets, as the salary model
    is).
    """
    x_vec = np.asarray(x_vec, dtype=float).ravel()
    background = np.asarray(background, dtype=float).ravel()
    if x_vec.shape != background.shape:
        raise ValueError(f"background shape {background.shape} != row shape {x_vec.shape}")
    if len(feature_names) != x_vec.size:
        raise ValueError(f"feature_names length {len(feature_names)} != row size {x_vec.size}")

    pred = float(np.asarray(regressor.predict(x_vec.reshape(1, -1)))[0])
    base = float(np.asarray(regressor.predict(background.reshape(1, -1)))[0])

    contributions: list[tuple[str, float]] = []
    for j in range(x_vec.size):
        perturbed = x_vec.copy()
        perturbed[j] = background[j]
        pred_perturbed = float(np.asarray(regressor.predict(perturbed.reshape(1, -1)))[0])
        contributions.append((feature_names[j], pred - pred_perturbed))

    ranked = sorted(contributions, key=lambda t: abs(t[1]), reverse=True)[:top_k]
    return LocalExplanation(
        base_value=base,
        prediction=pred,
        top_contributions=[FeatureContribution(feature=name, contribution=value) for name, value in ranked],
        all_contributions_sum=float(sum(v for _, v in contributions)),
        # Phase 5.5: explicit label -- ablation is approximate, NOT SHAP.
        method="ablation_approximate_not_shap",
    )
