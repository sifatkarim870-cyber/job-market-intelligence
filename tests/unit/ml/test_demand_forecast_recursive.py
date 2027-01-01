"""Phase 5.3: unit tests for the recursive rolling-origin demand backtest."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from job_market_intel.ml.demand_forecast import (
    evaluate_demand_forecasts_recursive,
    recursive_rolling_backtest,
)


def _series(n: int, base: list[float], noise: float = 0.5) -> pd.DataFrame:
    start = date(2025, 1, 1)
    days = [start + timedelta(days=i) for i in range(n)]
    values = [float(base[i % len(base)]) + (i % 3) * noise for i in range(n)]
    return pd.DataFrame({"stat_date": days, "job_count": values})


def test_recursive_backtest_on_weekly_seasonality():
    # Deterministic weekly pattern: lag-7 naive is near-perfect, lag-1 is bad,
    # and Ridge (with day-of-week features) must be competitive.
    df = _series(60, [50, 40, 45, 35, 55, 60, 70])
    r = recursive_rolling_backtest(df, horizon_days=7, n_origins=3)
    assert r.horizon_days == 7 and r.n_origins == 3
    assert len(r.per_origin) == 3
    assert len(r.forecast_values) == 7
    assert r.ridge_recursive_mae < 5.0  # dow features capture the pattern
    assert r.naive_lag1_mae > r.naive_lag7_mae  # weekly beats daily naive
    assert r.ridge_beats_naive1 is True
    assert all(0 <= p for p in r.forecast_values)  # clipped non-negative


def test_recursive_backtest_requires_enough_points():
    df = _series(20, [50, 40, 45, 35, 55, 60, 70])
    with pytest.raises(ValueError):
        recursive_rolling_backtest(df, horizon_days=7, n_origins=3)


def test_recursive_backtest_uses_rolling_origins():
    # With n_origins=4 the test coverage is 28 days; all origins must be in
    # the past relative to the series end.
    df = _series(80, [50, 40, 45, 35, 55, 60, 70])
    r = recursive_rolling_backtest(df, horizon_days=7, n_origins=4)
    assert len(r.per_origin) == 4
    last_origin = max(po["origin_idx"] for po in r.per_origin)
    assert last_origin == 80 - 7  # the last origin foregoes the final week
    assert r.ridge_recursive_mae >= 0.0


def test_evaluate_recursive_per_series_summary():
    rows = []
    for skill in ("Python", "SQL"):
        for i in range(60):
            rows.append(
                {
                    "skill_name": skill,
                    "country_code": "US",
                    "stat_date": date(2025, 1, 1) + timedelta(days=i),
                    "job_count": float([50, 40, 45, 35, 55, 60, 70][i % 7]),
                }
            )
    df = pd.DataFrame(rows)
    out = evaluate_demand_forecasts_recursive(df, max_series=5)
    assert len(out["evaluations"]) == 2
    s = out["summary"]
    assert s["n_series"] == 2
    assert s["protocol"] == "recursive_rolling_origins"
    assert s["n_origins"] == 3
    assert 0 <= s["ridge_beats_naive1"] <= 2
    assert s["ridge_beats_naive_total"] >= 0


def test_recursive_backtest_rejects_bad_args():
    df = _series(60, [50, 40, 45, 35, 55, 60, 70])
    with pytest.raises(ValueError):
        recursive_rolling_backtest(df, horizon_days=0)
    with pytest.raises(ValueError):
        recursive_rolling_backtest(df, n_origins=0)
    with pytest.raises(ValueError):
        recursive_rolling_backtest(df, min_train_days=3)


def test_recursive_is_stable_across_calls():
    # No hidden randomness: identical input -> identical result.
    df = _series(60, [50, 40, 45, 35, 55, 60, 70], noise=1.3)
    a = recursive_rolling_backtest(df)
    b = recursive_rolling_backtest(df)
    assert a.ridge_recursive_mae == pytest.approx(b.ridge_recursive_mae)
    assert np.allclose(a.forecast_values, b.forecast_values)


def test_recursive_upper_clip_prevents_explosion():
    """Phase 5.3 regression: a steeply-rising short series must not let the
    recursive trend extrapolation produce absurd predictions (the live run
    hit a 43.7M forecast on a ~10-count series before the clip)."""
    values = [1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 11.0, 15.0, 20.0, 26.0] * 6  # exponential-ish rise
    start = date(2025, 1, 1)
    df = pd.DataFrame({"stat_date": [start + timedelta(days=i) for i in range(len(values))], "job_count": values})
    r = recursive_rolling_backtest(df, horizon_days=7, n_origins=3)
    assert r.ridge_recursive_mae < 10_000.0
    assert max(r.forecast_values) < 26.0 * 4 + 1  # clipped to 4x training max (+1 slack)


def test_recursive_upper_clip_bounds_forecast_values():
    # The clip's contract: every prediction lies in [0, 4 * training max].
    values = [1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 11.0, 15.0, 20.0, 26.0] * 6
    start = date(2025, 1, 1)
    df = pd.DataFrame({"stat_date": [start + timedelta(days=i) for i in range(len(values))], "job_count": values})
    r = recursive_rolling_backtest(df, horizon_days=7, n_origins=3)
    cap = 26.0 * 4
    assert all(0.0 <= v <= cap + 1e-6 for v in r.forecast_values)  # clipped to 4x training max
