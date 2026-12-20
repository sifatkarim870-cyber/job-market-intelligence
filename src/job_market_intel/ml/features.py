"""Deterministic feature engineering for job-market ML models."""

from __future__ import annotations

from sklearn.compose import ColumnTransformer
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import OneHotEncoder, StandardScaler

CATEGORICAL_COLS = ("country_code", "remote_work_type", "employment_type", "experience_level")
NUMERIC_COLS = ("experience_years_min", "is_managerial")


def build_salary_feature_transformer(
    *, max_title_features: int = 300, max_skill_features: int = 200
) -> ColumnTransformer:
    """Build a scikit-learn ColumnTransformer for job-posting salary prediction."""
    return ColumnTransformer(
        transformers=[
            (
                "title_tfidf",
                TfidfVectorizer(max_features=max_title_features, ngram_range=(1, 2), lowercase=True),
                "title",
            ),
            (
                "skills_tfidf",
                TfidfVectorizer(max_features=max_skill_features, token_pattern=r"[^|]+", lowercase=True),
                "skills_text",
            ),
            (
                "cat",
                OneHotEncoder(handle_unknown="ignore"),
                list(CATEGORICAL_COLS),
            ),
            (
                "num",
                StandardScaler(with_mean=False),
                list(NUMERIC_COLS),
            ),
        ],
        remainder="drop",
    )
