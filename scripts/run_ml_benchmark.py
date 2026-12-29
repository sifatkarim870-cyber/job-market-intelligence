"""Run Phase 4 ML & XAI benchmarks against the live PostgreSQL database."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text

from job_market_intel.db.session import get_session
from job_market_intel.ml import (
    evaluate_demand_forecasts,
    extract_skill_cooccurrence,
    fit_occupation_topics,
    load_salary_dataset,
    temporal_train_val_test_split,
    train_and_evaluate_salary_models,
)
from job_market_intel.ml.features import build_salary_feature_transformer
from job_market_intel.xai import compute_global_permutation_importance, explain_linear_prediction


def main() -> int:
    artifact_dir = Path("reports/ml_artifacts")
    with get_session() as session:
        df = load_salary_dataset(session, limit=25000)
        print(f"Loaded {len(df):,} USD-normalized salary postings.")
        best_pipe, results = train_and_evaluate_salary_models(df, artifact_dir=artifact_dir)
        for r in results:
            print(
                f"  {r.model_name:14s} | val_mae=${r.val_mae_usd:,.0f} | "
                f"test_mae=${r.test_mae_usd:,.0f} | test_r2_log={r.test_r2_log:.3f}"
            )

        train_df, val_df, _ = temporal_train_val_test_split(df)
        ridge_pipe = Pipeline([("features", build_salary_feature_transformer()), ("reg", Ridge(alpha=1.0))])
        ridge_pipe.fit(train_df, np.log1p(train_df["annual_mid_usd"].to_numpy()))
        bg_mean = np.asarray(ridge_pipe.named_steps["features"].transform(train_df).mean(axis=0)).ravel()
        expl = explain_linear_prediction(ridge_pipe, val_df.iloc[[0]], background_mean=bg_mean, top_k=5)
        print(f"Sample XAI explanation: pred_log={expl.prediction:.3f}, base={expl.base_value:.3f}")
        for c in expl.top_contributions:
            print(f"    {c.feature}: {c.contribution:+.4f}")

        imp = compute_global_permutation_importance(
            best_pipe, val_df.iloc[:1000], np.log1p(val_df.iloc[:1000]["annual_mid_usd"].to_numpy()), n_repeats=3
        )
        print("Top global permutation features:", [(d["feature"], round(d["importance_mean"], 4)) for d in imp[:5]])

        cooc = extract_skill_cooccurrence(session, top_n=10)
        print(f"Top skill co-occurrence pairs ({len(cooc)}):")
        for _, row in cooc.head(5).iterrows():
            print(f"    {row['skill_a']} + {row['skill_b']}: {int(row['pair_count']):,} (PMI={row['pmi']:.2f})")

        topics, sil = fit_occupation_topics(df["title"].tolist()[:5000], n_topics=10)
        print(f"Occupation topics: {len(topics)} clusters (silhouette={sil:.3f})")

        import pandas as pd

        # P3.3: evaluate the demand forecast PER skill x country series instead
        # of the old single SUM(job_count) across all skills.
        daily_rows = session.execute(
            text(
                """
                SELECT sk.skill_name, COALESCE(c.iso_code_2, 'UNK') AS country_code,
                       d.stat_date, d.job_count
                FROM analytics.skill_demand_daily d
                JOIN ref.skills sk ON sk.skill_id = d.skill_id
                LEFT JOIN ref.countries c ON c.country_id = d.country_id
                """
            )
        ).all()
        if daily_rows:
            daily_df = pd.DataFrame(
                [
                    {
                        "skill_name": r[0],
                        "country_code": r[1],
                        "stat_date": r[2],
                        "job_count": int(r[3]),
                    }
                    for r in daily_rows
                ]
            )
            evals = evaluate_demand_forecasts(daily_df, max_series=25)
            s = evals["summary"]
            print(
                f"Demand backtest per skill x country: {s.get('n_series', 0)} series; "
                f"ridge_mae_mean={s.get('ridge_dow_mae_mean', float('nan')):.1f}, "
                f"naive_mae_mean={s.get('naive_lag7_mae_mean', float('nan')):.1f}, "
                f"ridge_beats_naive={s.get('ridge_beats_naive', 0)}/{s.get('n_series', 0)}"
            )
            for e in evals["evaluations"][:5]:
                print(
                    f"    {e['skill_name']:<24} {e['country_code']:<3} | naive_mae={e['naive_lag7_mae']:.1f} "
                    f"ridge_mae={e['ridge_dow_mae']:.1f} (n={e['points']}, total={int(e['series_job_count']):,})"
                )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
