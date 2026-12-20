"""Salary prediction training, benchmarking, and persistence (Step 4.3)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.dummy import DummyRegressor
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, r2_score, root_mean_squared_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer

from job_market_intel.ml.datasets import temporal_train_val_test_split
from job_market_intel.ml.features import build_salary_feature_transformer


@dataclass(frozen=True)
class ModelBenchmarkResult:
    model_name: str
    val_mae_usd: float
    val_rmse_usd: float
    val_r2_log: float
    test_mae_usd: float
    test_rmse_usd: float
    test_r2_log: float


def _to_dense(x: Any) -> Any:
    return x.toarray() if hasattr(x, "toarray") else x


def _eval_log_preds(y_true_usd: np.ndarray, y_pred_log: np.ndarray) -> tuple[float, float, float]:
    y_true_log = np.log1p(y_true_usd)
    y_pred_usd = np.expm1(np.clip(y_pred_log, 0.0, 15.0))
    mae = float(mean_absolute_error(y_true_usd, y_pred_usd))
    rmse = float(root_mean_squared_error(y_true_usd, y_pred_usd))
    r2 = float(r2_score(y_true_log, y_pred_log))
    return mae, rmse, r2


def train_and_evaluate_salary_models(
    df: pd.DataFrame,
    *,
    artifact_dir: Path | None = None,
    random_state: int = 42,
) -> tuple[Pipeline, list[ModelBenchmarkResult]]:
    """Train Dummy, Ridge, and HistGradientBoostingRegressor on log1p(annual_mid_usd)."""
    if len(df) < 30:
        raise ValueError(f"Need >= 30 rows to train/evaluate salary models, got {len(df)}")

    train_df, val_df, test_df = temporal_train_val_test_split(df)
    y_train = np.log1p(train_df["annual_mid_usd"].to_numpy(dtype=float))
    y_val_usd = val_df["annual_mid_usd"].to_numpy(dtype=float)
    y_test_usd = test_df["annual_mid_usd"].to_numpy(dtype=float)

    candidates: list[tuple[str, Pipeline]] = [
        (
            "dummy_median",
            Pipeline(
                [
                    ("features", build_salary_feature_transformer()),
                    ("reg", DummyRegressor(strategy="median")),
                ]
            ),
        ),
        (
            "ridge_l2",
            Pipeline(
                [
                    ("features", build_salary_feature_transformer()),
                    ("reg", Ridge(alpha=1.0, random_state=random_state)),
                ]
            ),
        ),
        (
            "hist_gbrt",
            Pipeline(
                [
                    ("features", build_salary_feature_transformer(max_title_features=150, max_skill_features=100)),
                    ("dense", FunctionTransformer(_to_dense, accept_sparse=True)),
                    ("reg", HistGradientBoostingRegressor(max_depth=6, max_iter=100, random_state=random_state)),
                ]
            ),
        ),
    ]

    results: list[ModelBenchmarkResult] = []
    best_name = ""
    best_pipeline: Pipeline | None = None
    best_val_mae = float("inf")

    for name, pipe in candidates:
        pipe.fit(train_df, y_train)
        val_mae, val_rmse, val_r2 = _eval_log_preds(y_val_usd, pipe.predict(val_df))
        test_mae, test_rmse, test_r2 = _eval_log_preds(y_test_usd, pipe.predict(test_df))
        results.append(
            ModelBenchmarkResult(
                model_name=name,
                val_mae_usd=val_mae,
                val_rmse_usd=val_rmse,
                val_r2_log=val_r2,
                test_mae_usd=test_mae,
                test_rmse_usd=test_rmse,
                test_r2_log=test_r2,
            )
        )
        if val_mae < best_val_mae:
            best_val_mae = val_mae
            best_name = name
            best_pipeline = pipe

    assert best_pipeline is not None
    if artifact_dir is not None:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        joblib.dump(best_pipeline, artifact_dir / "salary_model.joblib")
        (artifact_dir / "salary_benchmark.json").write_text(
            json.dumps({"best_model": best_name, "results": [asdict(r) for r in results]}, indent=2),
            encoding="utf-8",
        )

    return best_pipeline, results
