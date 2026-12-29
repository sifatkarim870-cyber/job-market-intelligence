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


def evaluate_demand_forecasts(
    daily_df: pd.DataFrame,
    *,
    skill_col: str = "skill_name",
    country_col: str = "country_code",
    date_col: str = "stat_date",
    value_col: str = "job_count",
    horizon_days: int = 7,
    min_points: int | None = None,
    max_series: int | None = None,
) -> dict:
    """Backtest the demand forecast per skill×country series (P3.3).

    Each (skill, country) series with enough daily points is forecast over the
    last ``horizon_days`` and scored by seasonal-naive and Ridge MAE. The old
    benchmark path only evaluated ``SUM(job_count)`` across all skills, so a
    single noisy aggregate hid per-segment behaviour entirely.

    Returns ``{"evaluations": [...], "summary": {...}}`` where ``evaluations``
    are ordered by series ``job_count`` descending (top ``max_series`` kept)
    and each entry carries the segment's backtest metrics plus the absolute
    error of the better model's held-out forecast.
    """
    min_points = min_points if min_points is not None else horizon_days + 14
    if min_points < horizon_days + 7:
        raise ValueError(f"min_points must be >= {horizon_days + 7}")
    if daily_df.empty:
        return {"evaluations": [], "summary": {}}

    frame = daily_df[[skill_col, country_col, date_col, value_col]].copy()
    frame[date_col] = pd.to_datetime(frame[date_col])
    frame[value_col] = frame[value_col].astype(float)

    evaluations: list[dict] = []
    for (skill, country), group in frame.groupby([skill_col, country_col], sort=True):
        series = group.sort_values(date_col)
        if len(series) < min_points:
            continue
        try:
            result = forecast_skill_demand(
                series,
                skill_name=f"{skill} / {country}",
                date_col=date_col,
                value_col=value_col,
                horizon_days=horizon_days,
            )
        except ValueError:
            continue
        evaluations.append(
            {
                "skill_name": skill,
                "country_code": country,
                "points": len(series),
                "series_job_count": float(series[value_col].sum()),
                "horizon_days": horizon_days,
                "naive_lag7_mae": result.naive_lag7_mae,
                "ridge_dow_mae": result.ridge_dow_mae,
                "better_mae": min(result.naive_lag7_mae, result.ridge_dow_mae),
                "forecast_values": result.forecast_values,
            }
        )

    evaluations.sort(key=lambda e: e["series_job_count"], reverse=True)
    if max_series is not None and max_series > 0:
        evaluations = evaluations[:max_series]

    summary = {}
    if evaluations:
        naive = np.asarray([e["naive_lag7_mae"] for e in evaluations], dtype=float)
        ridge = np.asarray([e["ridge_dow_mae"] for e in evaluations], dtype=float)
        summary = {
            "n_series": len(evaluations),
            "naive_lag7_mae_mean": float(naive.mean()),
            "naive_lag7_mae_median": float(np.median(naive)),
            "ridge_dow_mae_mean": float(ridge.mean()),
            "ridge_dow_mae_median": float(np.median(ridge)),
            "ridge_beats_naive": int((ridge < naive).sum()),
        }
    return {"evaluations": evaluations, "summary": summary}
