"""Short-horizon skill demand forecasting over analytics.skill_demand_daily (Step 4.3)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error


@dataclass(frozen=True)
class ForecastEvaluation:
    skill_name: str
    horizon_days: int
    naive_lag7_mae: float
    ridge_dow_mae: float
    forecast_values: list[float]


def forecast_skill_demand(
    daily_df: pd.DataFrame,
    *,
    skill_name: str = "skill",
    date_col: str = "stat_date",
    value_col: str = "job_count",
    horizon_days: int = 7,
) -> ForecastEvaluation:
    """Benchmark 7-day seasonal-naive vs Ridge(trend + day-of-week) on daily counts."""
    ordered = daily_df.sort_values(date_col).reset_index(drop=True)
    if len(ordered) < horizon_days + 14:
        raise ValueError(f"Need >= {horizon_days + 14} daily points, got {len(ordered)}")

    dates = pd.to_datetime(ordered[date_col])
    y = ordered[value_col].to_numpy(dtype=float)
    n = len(y)
    split = n - horizon_days

    # Baseline 1: seasonal lag-7 naive
    naive_preds = np.array([y[i - 7] for i in range(split, n)], dtype=float)
    naive_mae = float(mean_absolute_error(y[split:], naive_preds))

    # Model: trend + day-of-week one-hot + lag-1 + lag-7
    def _make_X(idx_range: range) -> np.ndarray:
        rows = []
        for idx in idx_range:
            dow = [1.0 if dates.iloc[idx].day_of_week == d else 0.0 for d in range(7)]
            lag1 = y[idx - 1]
            lag7 = y[idx - 7]
            rows.append([float(idx), lag1, lag7, *dow])
        return np.asarray(rows, dtype=float)

    train_idx = range(7, split)
    X_train = _make_X(train_idx)
    y_train = y[7:split]
    model = Ridge(alpha=1.0)
    model.fit(X_train, y_train)

    X_test = _make_X(range(split, n))
    ridge_preds = np.clip(model.predict(X_test), 0.0, None)
    ridge_mae = float(mean_absolute_error(y[split:], ridge_preds))

    return ForecastEvaluation(
        skill_name=skill_name,
        horizon_days=horizon_days,
        naive_lag7_mae=naive_mae,
        ridge_dow_mae=ridge_mae,
        forecast_values=[round(float(v), 2) for v in ridge_preds],
    )
