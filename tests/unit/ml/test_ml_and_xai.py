"""Unit tests for Phase 4 ML and XAI modules."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline

from job_market_intel.ml.datasets import temporal_train_val_test_split
from job_market_intel.ml.demand_forecast import forecast_skill_demand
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

    imp = compute_global_permutation_importance(
        best_pipe,
        val_df,
        np.log1p(val_df["annual_mid_usd"].to_numpy()),
        n_repeats=2,
    )
    assert len(imp) == len(val_df.columns)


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
