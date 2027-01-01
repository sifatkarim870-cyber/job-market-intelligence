"""Unit tests for Phase 4 ML and XAI modules."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline

from job_market_intel.ml.datasets import temporal_train_val_test_split
from job_market_intel.ml.demand_forecast import evaluate_demand_forecasts, forecast_skill_demand
from job_market_intel.ml.features import build_salary_feature_transformer
from job_market_intel.ml.salary_model import train_and_evaluate_salary_models
from job_market_intel.ml.topics import fit_occupation_topics
from job_market_intel.xai.explainer import (
    compute_global_permutation_importance,
    explain_linear_prediction,
)


def _synthetic_salary_df(n: int = 80) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    base_date = date(2026, 8, 1)
    rows = []
    for i in range(n):
        is_senior = i % 3 == 0
        title = "Senior Data Engineer" if is_senior else "Junior Data Analyst"
        skills = "python | sql | spark" if is_senior else "excel | sql"
        country = "US" if i % 2 == 0 else "DE"
        salary = 140000.0 if is_senior else 65000.0
        if country == "DE":
            salary *= 0.85
        salary += float(rng.normal(0, 2000))
        rows.append(
            {
                "job_id": i + 1,
                "posting_date": base_date + timedelta(days=i),
                "title": title,
                "country_code": country,
                "remote_work_type": "Remote" if i % 2 == 0 else "Onsite",
                "employment_type": "Full-time",
                "experience_level": "Senior" if is_senior else "Entry",
                "experience_years_min": 5 if is_senior else 1,
                "is_managerial": 0,
                "annual_mid_usd": salary,
                "skills_text": skills,
            }
        )
    return pd.DataFrame(rows)


def test_temporal_split_has_no_future_leakage() -> None:
    df = _synthetic_salary_df(60)
    train, val, test = temporal_train_val_test_split(df)
    assert len(train) + len(val) + len(test) == 60
    assert train["posting_date"].max() <= val["posting_date"].min()
    assert val["posting_date"].max() <= test["posting_date"].min()


def test_salary_models_and_xai_additivity(tmp_path) -> None:
    df = _synthetic_salary_df(90)
    best_pipe, results = train_and_evaluate_salary_models(df, artifact_dir=tmp_path)
    assert len(results) == 3
    assert (tmp_path / "salary_model.joblib").is_file()
    assert (tmp_path / "salary_benchmark.json").is_file()

    # Fit a Ridge pipeline directly to verify exact linear XAI additivity.
    train_df, val_df, _ = temporal_train_val_test_split(df)
    ridge_pipe = Pipeline(
        [
            ("features", build_salary_feature_transformer()),
            ("reg", Ridge(alpha=1.0)),
        ]
    )
    ridge_pipe.fit(train_df, np.log1p(train_df["annual_mid_usd"].to_numpy()))

    X_train_trans = ridge_pipe.named_steps["features"].transform(train_df)
    bg_mean = np.asarray(X_train_trans.mean(axis=0)).ravel()
    expl = explain_linear_prediction(ridge_pipe, val_df.iloc[[0]], background_mean=bg_mean, top_k=5)
    assert abs((expl.base_value + expl.all_contributions_sum) - expl.prediction) < 1e-6
    assert len(expl.top_contributions) == 5
    # Phase 5.5: the linear attribution is exact and must say so.
    assert expl.method == "exact_additive_linear_shap_equivalent"

    imp = compute_global_permutation_importance(
        best_pipe,
        val_df,
        np.log1p(val_df["annual_mid_usd"].to_numpy()),
        n_repeats=2,
    )
    assert len(imp) == len(val_df.columns)
    assert all(d["method"] == "permutation_importance" for d in imp)  # Phase 5.5


def test_tree_explanation_is_labelled_ablation_not_shap() -> None:
    """Phase 5.5: the HGBRT explanation must not present as SHAP."""
    from sklearn.ensemble import HistGradientBoostingRegressor

    from job_market_intel.xai.tree_explainer import explain_tree_prediction

    rng = np.random.default_rng(7)
    X = rng.normal(size=(60, 4))
    y = 2.0 * X[:, 0] - 1.0 * X[:, 1] + 0.5
    model = HistGradientBoostingRegressor(max_depth=2, max_iter=20, random_state=1)
    model.fit(X, y)

    expl = explain_tree_prediction(model, X[0], X.mean(axis=0), [f"f{i}" for i in range(4)], top_k=2)
    assert expl.method == "ablation_approximate_not_shap"  # never 'shap'
    assert expl.base_value is not None
    assert all("shap" not in c.feature.lower() for c in expl.top_contributions)


def test_occupation_topics_and_demand_forecast() -> None:
    titles = [
        "Senior Python Engineer",
        "Backend Python Developer",
        "Data Scientist",
        "Machine Learning Engineer",
        "Registered Nurse",
        "Staff Nurse",
    ] * 5
    topics, sil = fit_occupation_topics(titles, n_topics=3)
    assert len(topics) >= 1
    assert sil is not None

    daily = pd.DataFrame(
        {
            "stat_date": [date(2026, 9, 1) + timedelta(days=i) for i in range(30)],
            "job_count": [10 + (i % 7) for i in range(30)],
        }
    )
    ev = forecast_skill_demand(daily, skill_name="Python", horizon_days=7)
    assert len(ev.forecast_values) == 7
    assert ev.ridge_dow_mae >= 0.0


def _daily_for(skill: str, country: str, days: int, base: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "skill_name": [skill] * days,
            "country_code": [country] * days,
            "stat_date": pd.date_range("2026-09-01", periods=days, freq="D"),
            "job_count": [base + (i % 7) for i in range(days)],
        }
    )


def test_per_skill_country_backtest_reports_each_series() -> None:
    daily = pd.concat(
        [
            _daily_for("Python", "US", 30, 100),
            _daily_for("Python", "DE", 30, 60),
            _daily_for("SQL", "US", 30, 80),
            _daily_for("short_series", "US", 15, 50),  # below min_points -> skipped
        ],
        ignore_index=True,
    )
    result = evaluate_demand_forecasts(daily, max_series=10)
    evals = result["evaluations"]
    keys = {(e["skill_name"], e["country_code"]) for e in evals}
    assert ("Python", "US") in keys
    assert ("Python", "DE") in keys
    assert ("SQL", "US") in keys
    assert ("short_series", "US") not in keys
    assert result["summary"]["n_series"] == 3
    for e in evals:
        assert len(e["forecast_values"]) == 7
        assert e["naive_lag7_mae"] >= 0 and e["ridge_dow_mae"] >= 0


def test_per_skill_country_backtest_orders_by_volume_and_caps() -> None:
    daily = pd.concat([_daily_for(f"skill_{i}", "US", 30, 10 + i) for i in range(6)], ignore_index=True)
    result = evaluate_demand_forecasts(daily, max_series=3)
    assert len(result["evaluations"]) == 3
    volumes = [e["series_job_count"] for e in result["evaluations"]]
    assert volumes == sorted(volumes, reverse=True)


def test_per_skill_country_backtest_validates_min_points() -> None:
    daily = _daily_for("Python", "US", 30, 100)
    with pytest.raises(ValueError, match="min_points"):
        evaluate_demand_forecasts(daily, min_points=3)
    empty = evaluate_demand_forecasts(daily.head(0))
    assert empty == {"evaluations": [], "summary": {}}
