"""Short-horizon skill demand forecasting over analytics.skill_demand_daily
(Step 4.3; Phase 5.3 adds the recursive rolling-origin backtest)."""

from __future__ import annotations

from dataclasses import dataclass, field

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


# ---------------------------------------------------------------------------
# Phase 5.3: recursive multi-horizon backtest with rolling origins.
#
# The Step-4.3 protocol above is single-origin and direct (test lags come from
# observed values). The 5.3 protocol trains a Ridge (trend + day-of-week +
# lag-1 + lag-7) at several past origins and, from each, *recursively* rolls
# the forecast h steps ahead -- predicted values feed back as lags once the
# observed series runs out -- so the model must survive its own errors. Each
# series is scored against per-series naive baselines (lag-7 and lag-1) over
# exactly the same (origin, step) grid.
# ---------------------------------------------------------------------------

DEFAULT_N_ORIGINS = 3


@dataclass(frozen=True)
class RecursiveBacktestResult:
    skill_name: str
    horizon_days: int
    n_origins: int
    naive_lag7_mae: float
    naive_lag1_mae: float
    ridge_recursive_mae: float
    ridge_beats_naive7: bool
    ridge_beats_naive1: bool
    per_origin: list = field(default_factory=list)  # list[dict] per origin step-grid MAE
    forecast_values: list[float] = field(default_factory=list)  # last origin's recursive preds


def _dow_onehot(dates: pd.Series, idx: int) -> list[float]:
    return [1.0 if dates.iloc[idx].day_of_week == d else 0.0 for d in range(7)]


def _recursive_feature_row(trend: int, lag1: float, lag7: float, dates: pd.Series, k: int) -> list[float]:
    return [float(trend), float(lag1), float(lag7), *_dow_onehot(dates, k)]


def recursive_rolling_backtest(
    daily_df: pd.DataFrame,
    *,
    skill_name: str = "skill",
    date_col: str = "stat_date",
    value_col: str = "job_count",
    horizon_days: int = 7,
    n_origins: int = DEFAULT_N_ORIGINS,
    min_train_days: int = 14,
    alpha: float = 1.0,
    upper_clip_multiplier: float = 4.0,
) -> RecursiveBacktestResult:
    """Recursive multi-horizon backtest with ``n_origins`` rolling origins.

    ``y[0..n-1]`` is a daily count series; the last ``n_origins * horizon``
    points are the test grid. For each origin ``o`` in
    ``[n - m*h, n-(m-1)*h, ..., n-h]``:

    * fit Ridge(trend, day-of-week, lag-1, lag-7) on ``y[:o]``,
    * recursively predict the ``h`` next points (once inside the forecast
      window, a lag refers to the model's *own* previous prediction, so the
      model must work off its errors),
    * score against observed values.

    Predictions are clipped to ``[0, max(1.0, upper_clip_multiplier *
    max(y[:o]))]`` per origin: the unclipped recursive trend extrapolation
    blows up on short rising series (the live 2027-01-01 run had a
    43.7M-prediction on a 10-count series until the clip was added -- the v1
    path only clipped the lower bound). The clip uses only training data, so
    it leaks nothing from the held-out window.

    Baselines are the same-window seasonal lag-7 naive and lag-1 naive
    (observed lags only). MAEs aggregate over every (origin, step) pair; a
    series is skipped (raises) if it is too short for ``min_train_days +
    n_origins * horizon`` points.
    """
    if horizon_days < 1:
        raise ValueError("horizon_days must be >= 1")
    if n_origins < 1:
        raise ValueError("n_origins must be >= 1")
    if min_train_days < 7:
        raise ValueError("min_train_days must be >= 7 (lag-7 features)")

    ordered = daily_df.sort_values(date_col).reset_index(drop=True)
    dates = pd.to_datetime(ordered[date_col])
    y = ordered[value_col].to_numpy(dtype=float)
    n = len(y)
    needed = min_train_days + n_origins * horizon_days
    if n < needed:
        raise ValueError(f"Need >= {needed} points for {n_origins} origins x {horizon_days}d, got {n}")

    origins = [n - (n_origins - j) * horizon_days for j in range(n_origins)]
    origins = [max(o, 7) for o in origins]  # lag-7 features need y >= 0
    # All origins are < n, so the full window below is <= n.

    naive7_all: list[float] = []
    naive1_all: list[float] = []
    ridge_all: list[float] = []
    per_origin: list[dict] = []

    for o in origins:
        train_y = y[:o]
        train_idx = np.arange(7, o)
        X = np.asarray(
            [
                _recursive_feature_row(int(i), float(train_y[i - 1]), float(train_y[i - 7]), dates, int(i))
                for i in train_idx
            ],
            dtype=float,
        )
        model = Ridge(alpha=alpha)
        model.fit(X, train_y[7:o])

        # Scale clip from TRAINING data only (documented in the docstring);
        # prevents recursive trend extrapolation from exploding upward.
        clip_upper = max(1.0, upper_clip_multiplier * float(train_y.max(initial=0.0)))

        # Recursive step-ahead over [o, o+h). `vals` starts as observed; once
        # a future point is predicted we overwrite it so deeper lags resolve
        # against the model's own outputs.
        vals = list(y)
        preds: list[float] = []
        for t in range(1, horizon_days + 1):
            k = o + t - 1
            lag1 = vals[k - 1] if k - 1 >= 0 else 0.0
            lag7 = vals[k - 7] if k - 7 >= 0 else 0.0
            feat = _recursive_feature_row(o + t, lag1, lag7, dates, k)
            p = min(clip_upper, max(0.0, float(model.predict(np.asarray([feat]))[0])))
            preds.append(p)
            vals[k] = p  # future lags now see the prediction
        actual = y[o : o + horizon_days]

        ridge_all.extend(preds)
        naive7_all.extend(float(y[k - 7]) for k in range(o, o + horizon_days))
        naive1_all.extend(float(y[k - 1]) for k in range(o, o + horizon_days))
        per_origin.append(
            {
                "origin_idx": int(o),
                "ridge_mae": float(mean_absolute_error(actual, preds)),
                "naive_lag7_mae": float(
                    mean_absolute_error(actual, [float(y[i - 7]) for i in range(o, o + horizon_days)])
                ),
                "naive_lag1_mae": float(
                    mean_absolute_error(actual, [float(y[i - 1]) for i in range(o, o + horizon_days)])
                ),
            }
        )

    actual_all = [v for o in origins for v in y[o : o + horizon_days]]
    ridge_mae_all = float(mean_absolute_error(actual_all, ridge_all))
    naive7_mae_all = float(mean_absolute_error(actual_all, naive7_all))
    naive1_mae_all = float(mean_absolute_error(actual_all, naive1_all))

    return RecursiveBacktestResult(
        skill_name=skill_name,
        horizon_days=horizon_days,
        n_origins=n_origins,
        naive_lag7_mae=naive7_mae_all,
        naive_lag1_mae=naive1_mae_all,
        ridge_recursive_mae=ridge_mae_all,
        ridge_beats_naive7=ridge_mae_all < naive7_mae_all,
        ridge_beats_naive1=ridge_mae_all < naive1_mae_all,
        per_origin=[{**po, "origin_date": str(dates.iloc[po["origin_idx"]].date())} for po in per_origin],
        forecast_values=[round(float(v), 2) for v in preds],
    )


def evaluate_demand_forecasts_recursive(
    daily_df: pd.DataFrame,
    *,
    skill_col: str = "skill_name",
    country_col: str = "country_code",
    date_col: str = "stat_date",
    value_col: str = "job_count",
    horizon_days: int = 7,
    n_origins: int = DEFAULT_N_ORIGINS,
    min_points: int | None = None,
    max_series: int | None = None,
    upper_clip_multiplier: float = 4.0,
) -> dict:
    """Phase 5.3: per-series recursive rolling-origin backtest.

    Same shape as :func:`evaluate_demand_forecasts` but each series is scored
    with the recursive multi-origin protocol, and the summary aggregates
    ridge-vs-naive wins per series (the honest "forecast beats or defers to
    naive" claim the plan requires) with a robust mean+median pair.
    """
    min_points = min_points if min_points is not None else 14 + n_origins * horizon_days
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
            r = recursive_rolling_backtest(
                series,
                skill_name=f"{skill} / {country}",
                date_col=date_col,
                value_col=value_col,
                horizon_days=horizon_days,
                n_origins=n_origins,
                upper_clip_multiplier=upper_clip_multiplier,
            )
        except (ValueError, FloatingPointError):
            continue
        evaluations.append(
            {
                "skill_name": skill,
                "country_code": country,
                "points": len(series),
                "series_job_count": float(series[value_col].sum()),
                "horizon_days": horizon_days,
                "n_origins": n_origins,
                "naive_lag7_mae": r.naive_lag7_mae,
                "naive_lag1_mae": r.naive_lag1_mae,
                "ridge_recursive_mae": r.ridge_recursive_mae,
                "ridge_beats_naive7": r.ridge_beats_naive7,
                "ridge_beats_naive1": r.ridge_beats_naive1,
            }
        )

    evaluations.sort(key=lambda e: e["series_job_count"], reverse=True)
    if max_series is not None and max_series > 0:
        evaluations = evaluations[:max_series]

    summary = {}
    if evaluations:
        n7 = np.asarray([e["naive_lag7_mae"] for e in evaluations], dtype=float)
        n1 = np.asarray([e["naive_lag1_mae"] for e in evaluations], dtype=float)
        rg = np.asarray([e["ridge_recursive_mae"] for e in evaluations], dtype=float)
        best_naive = np.minimum(n7, n1)
        summary = {
            "n_series": len(evaluations),
            "protocol": "recursive_rolling_origins",
            "n_origins": n_origins,
            "horizon_days": horizon_days,
            "ridge_beats_naive7": int((rg < n7).sum()),
            "ridge_beats_naive1": int((rg < n1).sum()),
            "ridge_beats_naive_total": int((rg < best_naive).sum()),
            "ridge_defers_to_naive": int((rg >= best_naive).sum()),
            # robust + mean pair: the mean is skewed by rare exploding
            # series (upper clip added 2027-01-01), so report median too.
            "naive_lag7_mae_mean": float(n7.mean()),
            "naive_lag7_mae_median": float(np.median(n7)),
            "naive_lag1_mae_mean": float(n1.mean()),
            "naive_lag1_mae_median": float(np.median(n1)),
            "ridge_recursive_mae_mean": float(rg.mean()),
            "ridge_recursive_mae_median": float(np.median(rg)),
            "ridge_mae_p95": float(np.percentile(rg, 95)),
        }
    return {"evaluations": evaluations, "summary": summary}
