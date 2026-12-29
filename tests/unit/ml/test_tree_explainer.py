"""P3.7: tree-model explanation path (ablation attribution)."""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from job_market_intel.xai import explain_tree_prediction


def _fit():
    rng = np.random.default_rng(7)
    x = rng.normal(size=(400, 2))
    y = 20000 + 8000 * x[:, 0] + 3000 * x[:, 1] ** 2 + rng.normal(scale=100, size=400)
    reg = HistGradientBoostingRegressor(max_depth=3, max_iter=50, random_state=42).fit(x, y)
    return reg, x


def test_tree_explanation_is_deterministic_and_matches_prediction():
    reg, x = _fit()
    x_vec = x[17]
    background = x.mean(axis=0)
    names = ["annual_min_usd", "annual_max_usd"]

    first = explain_tree_prediction(reg, x_vec, background, names, top_k=5)
    second = explain_tree_prediction(reg, x_vec, background, names, top_k=5)

    assert first.prediction == float(reg.predict(x_vec.reshape(1, -1))[0])
    assert first.prediction == second.prediction
    assert [(c.feature, c.contribution) for c in first.top_contributions] == [
        (c.feature, c.contribution) for c in second.top_contributions
    ]
    assert len(first.top_contributions) == 2
    assert all(np.isfinite(c.contribution) for c in first.top_contributions)


def test_tree_explanation_rejects_wrong_background_or_names():
    reg, x = _fit()
    with np.testing.assert_raises(ValueError):
        explain_tree_prediction(reg, x[0], np.zeros(3), ["a", "b"], top_k=5)
    with np.testing.assert_raises(ValueError):
        explain_tree_prediction(reg, x[0], np.zeros(2), ["a"], top_k=5)


def test_tree_explanation_on_plain_dataframe_pipeline_prediction():
    reg, x = _fit()
    row = pd.DataFrame([x[3]], columns=["a", "b"])
    # The explainer works on raw vectors; sanitize via numpy conversion here.
    vec = row.to_numpy(dtype=float).ravel()
    expl = explain_tree_prediction(reg, vec, x.mean(axis=0), ["a", "b"], top_k=1)
    assert len(expl.top_contributions) == 1
    assert expl.all_contributions_sum is not None
