"""Phase 5.3: live recursive demand-forecast backtest + model card (read-only).

Loads every skill x country series from ``analytics.skill_demand_daily``,
runs the recursive rolling-origin backtest (3 origins x 7-day horizon) per
series, and emits two artifacts:

* ``reports/demand_forecast_backtest_<date>.json``  - per-series evaluations + summary
* ``reports/demand_forecast_model_card_<date>.json`` - the model card (also
  updated in ``reports/current_demand_forecast_model_card.json`` for the
  Phase 5.6 artifact registry to fingerprint)

The model card documents what the model is, how it was evaluated, the data
window, and the acceptance rule ("forecast beats or defers to the per-series
naive baseline"). Read-only against the DB; needs no token.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import subprocess
import sys

import pandas as pd
from sqlalchemy import text

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from job_market_intel.db.engine import get_engine  # noqa: E402
from job_market_intel.ml.demand_forecast import (  # noqa: E402
    DEFAULT_N_ORIGINS,
    evaluate_demand_forecasts_recursive,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
MODEL_CARD_CURRENT = REPORTS / "current_demand_forecast_model_card.json"

_SERIES_SQL = """
SELECT sk.skill_name, COALESCE(c.iso_code_2, 'UNK') AS country_code,
       d.stat_date, d.job_count
FROM analytics.skill_demand_daily d
JOIN ref.skills sk ON sk.skill_id = d.skill_id
LEFT JOIN ref.countries c ON c.country_id = d.country_id
"""


def git_revision() -> str:
    rev = (
        subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        or "unknown"
    )
    dirty = (
        subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True, text=True).stdout.strip()
        != ""
    )
    return f"{rev}-dirty" if dirty else rev


def load_series() -> pd.DataFrame:
    with get_engine().connect() as conn:
        rows = conn.execute(text(_SERIES_SQL)).all()
    return pd.DataFrame(
        [{"skill_name": r[0], "country_code": r[1], "stat_date": r[2], "job_count": int(r[3])} for r in rows]
    )


def model_card(out: dict, git_rev: str, window: tuple, horizon: int, n_origins: int) -> dict:
    summary = out["summary"]
    beats_best = summary.get("ridge_beats_naive_total", 0)
    n_series = summary.get("n_series", 0)
    return {
        "artifact_version": git_rev,
        "model": {
            "estimator": "Ridge(alpha=1.0)",
            "target": "daily job_count per skill x country series",
            "features": ["trend index", "lag-1 count", "lag-7 count", "day-of-week one-hot x7"],
            "feature_note": "counts clipped to [0, max(1, 4 * training max)] at predict time "
            "(upper clip added 2027-01-01 to bound recursive trend extrapolation)",
        },
        "evaluation_protocol": {
            "name": "recursive_multi_horizon_rolling_origins",
            "horizon_days": horizon,
            "n_origins": n_origins,
            "origins": "n-h, n-2h, ..., n-mh (last m*h points are the test grid)",
            "recursion": (
                "once inside the forecast window, lag features resolve to the model's own previous predictions"
            ),
            "baselines": ["naive lag-7 (seasonal)", "naive lag-1 (persistence)"],
            "acceptance": "forecast beats or defers to the per-series naive baseline",
        },
        "data": {
            "source": "analytics.skill_demand_daily (joined ref.skills / ref.countries)",
            "window": [str(window[0]), str(window[1])],
            "n_series_evaluated": n_series,
        },
        "results": {
            "ridge_beats_naive7": summary.get("ridge_beats_naive7", 0),
            "ridge_beats_naive1": summary.get("ridge_beats_naive1", 0),
            "ridge_beats_best_naive": beats_best,
            "ridge_defers_to_naive": summary.get("ridge_defers_to_naive", 0),
            "naive_lag7_mae_mean": summary.get("naive_lag7_mae_mean", None),
            "naive_lag7_mae_median": summary.get("naive_lag7_mae_median", None),
            "naive_lag1_mae_median": summary.get("naive_lag1_mae_median", None),
            "ridge_recursive_mae_mean": summary.get("ridge_recursive_mae_mean", None),
            "ridge_recursive_mae_median": summary.get("ridge_recursive_mae_median", None),
            "ridge_mae_p95": summary.get("ridge_mae_p95", None),
        },
        "conclusion": (
            f"recursive Ridge beats the best per-series naive on {beats_best}/{n_series} series "
            f"({round(100 * beats_best / n_series, 1)}%); deployment policy: default to the per-series "
            "naive and use the model only where it wins the backtest"
        ),
        "caveats": [
            "single origin-style fits per series; no cross-validation over hyper-parameters",
            "counts are raw postings, not seasonally adjusted",
            "evaluations limited to series with >= 35 daily points (min_train 14 + 3x7)",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--max-series", type=int, default=0, help="cap on series evaluated (0 = all)")
    ap.add_argument("--n-origins", type=int, default=DEFAULT_N_ORIGINS)
    args = ap.parse_args(argv)

    daily = load_series()
    window = (daily["stat_date"].min(), daily["stat_date"].max())
    print(f"loaded {len(daily)} daily rows across series; window {window[0]}..{window[1]}")

    out = evaluate_demand_forecasts_recursive(daily, max_series=args.max_series or None, n_origins=args.n_origins)
    s = out["summary"]
    n = s.get("n_series", 0)
    if n:
        print(
            f"{n} series backtested: ridge_beats_naive7={s['ridge_beats_naive7']}/{n}, "
            f"ridge_beats_naive1={s['ridge_beats_naive1']}/{n}, "
            f"ridge_beats_either={s['ridge_beats_naive_total']}/{n}, "
            f"ridge_mae_mean={s['ridge_recursive_mae_mean']:.2f} vs naive7_mean={s['naive_lag7_mae_mean']:.2f}"
        )

    date_str = _dt.datetime.now(_dt.UTC).date().isoformat()
    REPORTS.mkdir(parents=True, exist_ok=True)
    bt = REPORTS / f"demand_forecast_backtest_{date_str}.json"
    bt.write_text(json.dumps(out, indent=2, sort_keys=True, default=str), encoding="utf-8")

    rev = git_revision()
    card = model_card(out, rev, window, horizon=7, n_origins=args.n_origins)
    mc = REPORTS / f"demand_forecast_model_card_{date_str}.json"
    mc.write_text(json.dumps(card, indent=2, sort_keys=True, default=str), encoding="utf-8")
    MODEL_CARD_CURRENT.write_text(json.dumps(card, indent=2, sort_keys=True, default=str), encoding="utf-8")

    print(f"wrote {bt.relative_to(ROOT)} and {mc.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
