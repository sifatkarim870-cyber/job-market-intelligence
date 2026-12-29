"""Machine learning components: datasets, features, topic clustering, and forecasting."""

from __future__ import annotations

from job_market_intel.ml.datasets import load_salary_dataset, temporal_train_val_test_split
from job_market_intel.ml.demand_forecast import (
    ForecastEvaluation,
    evaluate_demand_forecasts,
    forecast_skill_demand,
)
from job_market_intel.ml.features import build_salary_feature_transformer
from job_market_intel.ml.salary_model import ModelBenchmarkResult, train_and_evaluate_salary_models
from job_market_intel.ml.topics import TopicClusterSummary, extract_skill_cooccurrence, fit_occupation_topics

__all__ = [
    "ForecastEvaluation",
    "ModelBenchmarkResult",
    "TopicClusterSummary",
    "build_salary_feature_transformer",
    "evaluate_demand_forecasts",
    "extract_skill_cooccurrence",
    "fit_occupation_topics",
    "forecast_skill_demand",
    "load_salary_dataset",
    "temporal_train_val_test_split",
    "train_and_evaluate_salary_models",
]
