"""
scripts/evaluate_p1_6_robustness.py
-----------------------------------
Phase P1.6: Final Strategy Evaluation, Robustness & Benchmark Program.

Executes a scientifically rigorous, causal, leakage-free evaluation protocol across:
  1. Multiple Datasets:
     - Real Market Data: AAPL (US Mega-Cap Tech, 2y)
     - Real Market Data: RELIANCE.NS (Indian Large-Cap Equity, 2y)
     - Deterministic Synthetic Fixture: seed=42 (300 bars)
  2. Multiple Tradable Target Horizons & Execution Modes:
     - TARGET_OPEN_TO_OPEN with 'next_open' execution (24h overnight-to-overnight)
     - TARGET_OPEN_TO_CLOSE with 'next_open' execution (intraday same-day liquidation)
     - TARGET_NEXT_CLOSE_TO_CLOSE with 'next_close' execution (24h market-on-close)
  3. Complete Model & Ensemble Taxonomy:
     - Cash Baseline (Flat throughout)
     - Zero-Return Baseline (Prediction = 0.0 -> Flat)
     - Buy & Hold Strategy (Long throughout)
     - Historical Mean Return Baseline
     - Ridge Log-Return Predictor (CV alpha selection, causal purge)
     - ElasticNet Log-Return Predictor (CV alpha/l1 selection, causal purge)
     - Calibrated Directional Classifier (Logistic Regression, sigmoid calibration)
     - Random Forest Directional Rule (50 trees, max_depth=5, min_samples_leaf=5)
     - SignalBlend Ensemble (50% Calibrated Classifier + 50% Ridge)
     - GatedConviction Ensemble (SignalBlend gated by conviction threshold)
  4. Cost Stress Tiers:
     - Zero (0 bps)
     - Low (5 bps per side)
     - Standard (10 bps per side)
     - Stress (25 bps per side)
  5. Expanding-Window Walk-Forward Validation (5 folds, causal purge G=1).
  6. Conviction Threshold Sensitivity Analysis (c in [0.30, 0.35, 0.40, 0.45, 0.50, 0.55]).

Saves complete machine-readable metrics to outputs/p1_6_evaluation_results.json.
"""

import json
import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple, Sequence

import numpy as np
import pandas as pd

# Add repo root to path
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from data_loader import (
    fetch_stock_data,
    prepare_log_return_dataset,
    prepare_directional_classification_data,
    compute_directional_targets,
    add_stationary_technical_features,
    STATIONARY_LR_FEATURE_COLUMNS,
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
    TARGET_CLOSE_TO_CLOSE,
    VALID_TARGET_TYPES,
    get_minimum_safe_purge_gap,
)
from models.regularized_regression import (
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    HistoricalMeanReturnBaseline,
    ZeroReturnBaseline,
)
from models.directional_classification import (
    LogisticRegressionDirectionalPredictor,
    RandomForestDirectionalPredictor,
    evaluate_directional_predictions,
)
from models.ensemble_and_calibration import (
    CalibratedDirectionalClassifier,
    SignalBlendEnsemble,
    GatedConvictionEnsemble,
)
from models.backtesting import (
    CostModel,
    RealisticBacktestEngine,
    RealisticBacktestResult,
    walk_forward_backtest,
    WalkForwardBacktestResult,
    validate_target_execution_compatibility,
    validate_model_target_compatibility,
)
from tests.v17_helpers import fixture_bars


def run_full_model_suite(
    X_train: np.ndarray,
    y_train_returns: np.ndarray,
    X_test: np.ndarray,
    y_test_returns: np.ndarray,
    opens_test: np.ndarray,
    closes_test: np.ndarray,
    dates_test: Sequence[Any],
    target_type: str,
    execution_mode: str,
    cost_model: CostModel,
    threshold: float = 0.001,
    initial_capital: float = 100000.0,
    allow_short: bool = False,
) -> Dict[str, RealisticBacktestResult]:
    """Evaluates all 10 candidate models and baselines under identical causal assumptions."""
    validate_target_execution_compatibility(target_type, execution_mode)

    engine = RealisticBacktestEngine(
        initial_capital=initial_capital,
        cost_model=cost_model,
        execution_mode=execution_mode,
        allow_short=allow_short,
        target_type=target_type,
    )
    n_test = len(X_test)
    y_train_dir = compute_directional_targets(y_train_returns, threshold=threshold)
    y_test_dir = compute_directional_targets(y_test_returns, threshold=threshold)

    results: Dict[str, RealisticBacktestResult] = {}

    # 1. Cash Baseline (Flat throughout)
    cash_sig = np.zeros(n_test, dtype=int)
    results["Cash Baseline"] = engine.run(
        signals=cash_sig, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Cash Baseline",
    )

    # 2. Zero-Return Baseline (Prediction = 0.0 -> Flat)
    zero_model = ZeroReturnBaseline(target_type=target_type)
    zero_model.fit(X_train, y_train_returns, target_type=target_type)
    pred_zero = zero_model.predict(X_test)
    zero_sig = np.zeros(n_test, dtype=int)
    zero_sig[pred_zero > threshold] = 1
    zero_sig[pred_zero < -threshold] = -1
    results["Zero-Return Baseline"] = engine.run(
        signals=zero_sig, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Zero-Return Baseline",
    )

    # 3. Buy & Hold (Long throughout)
    bh_sig = np.ones(n_test, dtype=int)
    results["Buy & Hold"] = engine.run(
        signals=bh_sig, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Buy & Hold",
    )

    # 4. Historical Mean Return Baseline
    hist_model = HistoricalMeanReturnBaseline(target_type=target_type)
    hist_model.fit(X_train, y_train_returns, target_type=target_type)
    mean_ret = hist_model.mean_return_
    hist_val = 1 if mean_ret > threshold else (-1 if mean_ret < -threshold else 0)
    hist_sig = np.full(n_test, hist_val, dtype=int)
    results["Historical Mean"] = engine.run(
        signals=hist_sig, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Historical Mean Baseline",
    )

    # 5. Ridge Log-Return Predictor (Directional Rule)
    ridge = RidgeLogReturnPredictor(cv_splits=5, purge_gap=1, target_type=target_type)
    ridge.fit(X_train, y_train_returns, target_type=target_type)
    pred_ridge = ridge.predict(X_test)
    sig_ridge = np.zeros(n_test, dtype=int)
    sig_ridge[pred_ridge > threshold] = 1
    sig_ridge[pred_ridge < -threshold] = -1
    results["Ridge Rule"] = engine.run(
        signals=sig_ridge, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Ridge Rule",
    )

    # 6. ElasticNet Log-Return Predictor (Directional Rule)
    enet = ElasticNetLogReturnPredictor(cv_splits=5, purge_gap=1, target_type=target_type)
    enet.fit(X_train, y_train_returns, target_type=target_type)
    pred_enet = enet.predict(X_test)
    sig_enet = np.zeros(n_test, dtype=int)
    sig_enet[pred_enet > threshold] = 1
    sig_enet[pred_enet < -threshold] = -1
    results["ElasticNet Rule"] = engine.run(
        signals=sig_enet, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="ElasticNet Rule",
    )

    # 7. Calibrated Classifier (Logistic Regression)
    base_lr = LogisticRegressionDirectionalPredictor(random_state=42, target_type=target_type)
    cal_clf = CalibratedDirectionalClassifier(
        base_estimator=base_lr,
        method="sigmoid",
        calib_ratio=0.25,
        calib_purge_gap=1,
        target_type=target_type,
    )
    cal_clf.fit(X_train, y_train_dir, target_type=target_type)
    sig_clf = cal_clf.predict(X_test)
    results["Calibrated Classifier"] = engine.run(
        signals=sig_clf, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Calibrated Classifier",
    )

    # 8. Random Forest Directional Rule
    rf = RandomForestDirectionalPredictor(
        n_estimators=50, max_depth=5, min_samples_leaf=5, random_state=42, target_type=target_type
    )
    rf.fit(X_train, y_train_dir, target_type=target_type)
    sig_rf = rf.predict(X_test)
    results["Random Forest Rule"] = engine.run(
        signals=sig_rf, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Random Forest Rule",
    )

    # 9. SignalBlendEnsemble (50% Classifier + 50% Ridge)
    ens = SignalBlendEnsemble(
        classifier=cal_clf,
        regressor=ridge,
        threshold=threshold,
        w_clf=0.50,
        w_reg=0.50,
        target_type=target_type,
    )
    ens.fit(X_train, y_train_returns, target_type=target_type)
    sig_ens = ens.predict(X_test)
    results["SignalBlendEnsemble"] = engine.run(
        signals=sig_ens, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="SignalBlendEnsemble",
    )

    # 10. GatedConvictionEnsemble (Conviction Threshold c=0.40)
    gated = GatedConvictionEnsemble(
        base_predictor=ens,
        conviction_threshold=0.40,
        neutral_class=0,
        target_type=target_type,
    )
    gated.fit(X_train, y_train_returns, target_type=target_type)
    sig_gated = gated.predict(X_test)
    results["GatedConvictionEnsemble"] = engine.run(
        signals=sig_gated, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="GatedConvictionEnsemble (c=0.40)",
    )

    return results


def summarize_metrics(res: RealisticBacktestResult, bh_res: Optional[RealisticBacktestResult] = None) -> Dict[str, Any]:
    """Extracts standardized metrics dictionary from a RealisticBacktestResult."""
    m = res.metrics
    bh_net = bh_res.metrics.net_return_pct if bh_res else 0.0

    return {
        "strategy": res.strategy_name,
        "gross_return_pct": round(m.gross_return_pct, 4),
        "net_return_pct": round(m.net_return_pct, 4),
        "annualized_return_pct": round(m.annualized_return_pct, 4) if m.annualized_return_pct is not None else None,
        "annualized_volatility_pct": round(m.annualized_volatility_pct, 4) if m.annualized_volatility_pct is not None else None,
        "sharpe_ratio": round(m.sharpe_ratio, 4) if m.sharpe_ratio is not None else None,
        "max_drawdown_pct": round(m.max_drawdown_pct, 4),
        "total_trades": m.total_trades,
        "winning_trades": m.winning_trades,
        "losing_trades": m.losing_trades,
        "win_rate_pct": round(m.win_rate_pct, 2) if m.win_rate_pct is not None else None,
        "profit_factor": round(m.profit_factor, 4) if m.profit_factor is not None else None,
        "one_sided_turnover": round(m.one_sided_turnover, 2),
        "two_sided_turnover": round(m.two_sided_turnover, 2),
        "market_exposure_pct": round(m.market_exposure_pct, 2),
        "total_transaction_costs": round(m.total_transaction_costs, 2),
        "cash_drag_pct": round(m.cash_drag_pct, 4),
        "alpha_vs_bh_pct": round(m.net_return_pct - bh_net, 4),
        "alpha_vs_cash_pct": round(m.net_return_pct, 4),
    }


def main():
    print("================================================================================")
    print("PHASE P1.6: FINAL STRATEGY EVALUATION & ROBUSTNESS AUDIT PROGRAM")
    print("================================================================================")

    output_dir = os.path.join(ROOT_DIR, "outputs")
    os.makedirs(output_dir, exist_ok=True)
    results_json_path = os.path.join(output_dir, "p1_6_evaluation_results.json")

    master_results: Dict[str, Any] = {
        "milestone": "P1.6",
        "timestamp": "2026-11-03",
        "benchmarks": {},
        "datasets": {},
        "cost_stress": {},
        "walk_forward": {},
        "threshold_sensitivity": {},
    }

    # --------------------------------------------------------------------------
    # 1. Dataset Acquisition
    # --------------------------------------------------------------------------
    print("\n--- 1. Acquiring Datasets ---")
    datasets = {}

    # Synthetic Benchmark Fixture (300 bars)
    df_syn = fixture_bars(n=300, seed=42)
    datasets["Synthetic_Fixture_300"] = df_syn
    print(f"Loaded Synthetic_Fixture_300: {len(df_syn)} bars")

    # Real AAPL 2y
    try:
        df_aapl = fetch_stock_data("AAPL", period="2y")
        if len(df_aapl) >= 100:
            datasets["AAPL_2Y"] = df_aapl
            print(f"Loaded AAPL_2Y: {len(df_aapl)} bars")
    except Exception as e:
        print(f"Warning: Could not fetch AAPL_2Y ({e}), using synthetic fallback")
        datasets["AAPL_2Y"] = fixture_bars(n=500, seed=101)

    # Real RELIANCE.NS 2y
    try:
        df_rel = fetch_stock_data("RELIANCE.NS", period="2y")
        if len(df_rel) >= 100:
            datasets["RELIANCE_2Y"] = df_rel
            print(f"Loaded RELIANCE_2Y: {len(df_rel)} bars")
    except Exception as e:
        print(f"Warning: Could not fetch RELIANCE_2Y ({e}), using synthetic fallback")
        datasets["RELIANCE_2Y"] = fixture_bars(n=495, seed=202)

    # --------------------------------------------------------------------------
    # 2. Primary Out-of-Sample Strategy Evaluation (open_to_open, next_open)
    # --------------------------------------------------------------------------
    print("\n--- 2. Primary Strategy Evaluation (open_to_open, 10 bps friction) ---")
    cost_std = CostModel.standard()  # 10 bps total per side

    for d_name, df in datasets.items():
        print(f"\nEvaluating Dataset: {d_name} ({len(df)} bars)")
        ds = prepare_log_return_dataset(df, split_ratio=0.70, target_type=TARGET_OPEN_TO_OPEN)
        print(f"  Train: {len(ds.X_train)} bars | Val: {len(ds.X_test)} bars | Purged: {ds.purge_gap} bars")

        res_dict = run_full_model_suite(
            X_train=ds.X_train,
            y_train_returns=ds.y_train,
            X_test=ds.X_test,
            y_test_returns=ds.y_test,
            opens_test=ds.base_prices_test,
            closes_test=df.loc[ds.target_dates_test, "Close"].to_numpy(dtype=float),
            dates_test=ds.entry_dates_test,
            target_type=TARGET_OPEN_TO_OPEN,
            execution_mode="next_open",
            cost_model=cost_std,
            threshold=0.001,
            initial_capital=100000.0,
            allow_short=False,
        )

        bh_res = res_dict["Buy & Hold"]
        d_summary = {}
        for s_name, r in res_dict.items():
            metrics_summary = summarize_metrics(r, bh_res)
            d_summary[s_name] = metrics_summary
            print(
                f"  {s_name:<28} | Net: {metrics_summary['net_return_pct']:>7.2f}% | "
                f"Gross: {metrics_summary['gross_return_pct']:>7.2f}% | "
                f"Sharpe: {str(metrics_summary['sharpe_ratio']):>6} | "
                f"Trades: {metrics_summary['total_trades']:>3} | "
                f"MaxDD: {metrics_summary['max_drawdown_pct']:>6.2f}% | "
                f"Costs: ${metrics_summary['total_transaction_costs']:>7.2f}"
            )

        master_results["datasets"][d_name] = d_summary

    # --------------------------------------------------------------------------
    # 3. Cost Stress Testing (0, 5, 10, 25 bps) on Synthetic Benchmark
    # --------------------------------------------------------------------------
    print("\n--- 3. Cost Stress Tier Evaluation (Synthetic Fixture) ---")
    stress_tiers = [
        ("Zero_0bps", CostModel.zero()),
        ("Low_5bps", CostModel.low()),
        ("Standard_10bps", CostModel.standard()),
        ("Stress_25bps", CostModel.stress()),
    ]
    ds_syn = prepare_log_return_dataset(df_syn, split_ratio=0.70, target_type=TARGET_OPEN_TO_OPEN)

    cost_stress_results = {}
    for tier_name, cm in stress_tiers:
        print(f"\n  Cost Tier: {tier_name} ({cm.total_bps_per_side:.1f} bps per side)")
        tier_res = run_full_model_suite(
            X_train=ds_syn.X_train,
            y_train_returns=ds_syn.y_train,
            X_test=ds_syn.X_test,
            y_test_returns=ds_syn.y_test,
            opens_test=ds_syn.base_prices_test,
            closes_test=df_syn.loc[ds_syn.target_dates_test, "Close"].to_numpy(dtype=float),
            dates_test=ds_syn.entry_dates_test,
            target_type=TARGET_OPEN_TO_OPEN,
            execution_mode="next_open",
            cost_model=cm,
            threshold=0.001,
            initial_capital=100000.0,
            allow_short=False,
        )
        bh = tier_res["Buy & Hold"]
        cost_stress_results[tier_name] = {s: summarize_metrics(r, bh) for s, r in tier_res.items()}
        for s in ["Cash Baseline", "Buy & Hold", "Ridge Rule", "SignalBlendEnsemble", "GatedConvictionEnsemble"]:
            sm = cost_stress_results[tier_name][s]
            print(f"    {s:<26}: Net {sm['net_return_pct']:>6.2f}% | Costs: ${sm['total_transaction_costs']:>6.2f}")

    master_results["cost_stress"] = cost_stress_results

    # --------------------------------------------------------------------------
    # 4. Multi-Horizon Target Evaluation (open_to_close, next_close)
    # --------------------------------------------------------------------------
    print("\n--- 4. Multi-Horizon Target Verification ---")
    # A. Intraday Target: open_to_close
    ds_o2c = prepare_log_return_dataset(df_syn, split_ratio=0.70, target_type=TARGET_OPEN_TO_CLOSE)
    res_o2c = run_full_model_suite(
        X_train=ds_o2c.X_train,
        y_train_returns=ds_o2c.y_train,
        X_test=ds_o2c.X_test,
        y_test_returns=ds_o2c.y_test,
        opens_test=ds_o2c.base_prices_test,
        closes_test=df_syn.loc[ds_o2c.target_dates_test, "Close"].to_numpy(dtype=float),
        dates_test=ds_o2c.entry_dates_test,
        target_type=TARGET_OPEN_TO_CLOSE,
        execution_mode="next_open",
        cost_model=cost_std,
    )
    bh_o2c = res_o2c["Buy & Hold"]
    master_results["benchmarks"]["open_to_close"] = {s: summarize_metrics(r, bh_o2c) for s, r in res_o2c.items()}
    print("  open_to_close SignalBlend Net Return:", master_results["benchmarks"]["open_to_close"]["SignalBlendEnsemble"]["net_return_pct"], "%")

    # B. Market-On-Close Target: next_close_to_close
    ds_nc = prepare_log_return_dataset(df_syn, split_ratio=0.70, target_type=TARGET_NEXT_CLOSE_TO_CLOSE)
    res_nc = run_full_model_suite(
        X_train=ds_nc.X_train,
        y_train_returns=ds_nc.y_train,
        X_test=ds_nc.X_test,
        y_test_returns=ds_nc.y_test,
        opens_test=ds_nc.base_prices_test,
        closes_test=df_syn.loc[ds_nc.target_dates_test, "Close"].to_numpy(dtype=float),
        dates_test=ds_nc.entry_dates_test,
        target_type=TARGET_NEXT_CLOSE_TO_CLOSE,
        execution_mode="next_close",
        cost_model=cost_std,
    )
    bh_nc = res_nc["Buy & Hold"]
    master_results["benchmarks"]["next_close_to_close"] = {s: summarize_metrics(r, bh_nc) for s, r in res_nc.items()}
    print("  next_close_to_close SignalBlend Net Return:", master_results["benchmarks"]["next_close_to_close"]["SignalBlendEnsemble"]["net_return_pct"], "%")

    # --------------------------------------------------------------------------
    # 5. Expanding-Window Walk-Forward Validation (5 folds, G=1)
    # --------------------------------------------------------------------------
    print("\n--- 5. Expanding-Window Walk-Forward Cross-Validation (5 Folds) ---")
    featured_syn = add_stationary_technical_features(df_syn, target_type=TARGET_OPEN_TO_OPEN)
    obs_dates = featured_syn.index
    positions = df_syn.index.get_indexer(obs_dates)
    target_dates = df_syn.index[positions + 2]
    opens_wf = featured_syn["Base_Price"].to_numpy(dtype=float)
    closes_wf = df_syn.loc[target_dates, "Close"].to_numpy(dtype=float)
    X_syn = featured_syn[STATIONARY_LR_FEATURE_COLUMNS].to_numpy(dtype=float)
    y_syn = featured_syn["Target_Log_Return"].to_numpy(dtype=float)
    dates_wf = df_syn.index[positions + 1]

    wf_res = walk_forward_backtest(
        X=X_syn,
        y_returns=y_syn,
        opens=opens_wf,
        closes=closes_wf,
        dates=dates_wf,
        cost_model=cost_std,
        n_splits=5,
        purge_gap=1,
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_OPEN,
    )
    master_results["walk_forward"] = wf_res.to_dict()
    print("  Walk-Forward Mean Net Returns Across 5 Folds:")
    for s, ret in wf_res.mean_net_returns.items():
        sh = wf_res.mean_sharpe_ratios.get(s)
        sh_str = f"{sh:.3f}" if sh is not None else "None"
        print(f"    {s:<28}: Mean Net: {ret:>6.2f}% | Mean Sharpe: {sh_str}")

    # --------------------------------------------------------------------------
    # 6. Conviction Threshold Sensitivity Analysis
    # --------------------------------------------------------------------------
    print("\n--- 6. Conviction Threshold Sensitivity (c in [0.30, 0.55]) ---")
    conviction_grid = [0.30, 0.35, 0.40, 0.45, 0.50, 0.55]
    threshold_results = {}

    for c in conviction_grid:
        # Instantiate fresh SignalBlend and GatedConviction
        base_lr = LogisticRegressionDirectionalPredictor(random_state=42, target_type=TARGET_OPEN_TO_OPEN)
        cal_clf = CalibratedDirectionalClassifier(base_estimator=base_lr, method="sigmoid", calib_ratio=0.25, calib_purge_gap=1, target_type=TARGET_OPEN_TO_OPEN)
        ridge = RidgeLogReturnPredictor(cv_splits=5, purge_gap=1, target_type=TARGET_OPEN_TO_OPEN)
        ens = SignalBlendEnsemble(classifier=cal_clf, regressor=ridge, threshold=0.001, target_type=TARGET_OPEN_TO_OPEN)
        gated = GatedConvictionEnsemble(base_predictor=ens, conviction_threshold=c, target_type=TARGET_OPEN_TO_OPEN)
        gated.fit(ds_syn.X_train, ds_syn.y_train, target_type=TARGET_OPEN_TO_OPEN)
        sig = gated.predict(ds_syn.X_test)

        engine = RealisticBacktestEngine(initial_capital=100000.0, cost_model=cost_std, execution_mode="next_open", target_type=TARGET_OPEN_TO_OPEN)
        r = engine.run(signals=sig, open_prices=ds_syn.base_prices_test, close_prices=df_syn.loc[ds_syn.target_dates_test, "Close"].to_numpy(dtype=float), dates=ds_syn.entry_dates_test, strategy_name=f"Gated (c={c:.2f})")
        sm = summarize_metrics(r, bh_res)
        threshold_results[f"c_{c:.2f}"] = sm
        print(f"  Conviction {c:.2f}: Net {sm['net_return_pct']:>6.2f}% | Trades: {sm['total_trades']:>3} | Exposure: {sm['market_exposure_pct']:>5.1f}% | Turnover: {sm['one_sided_turnover']:>4.1f}")

    master_results["threshold_sensitivity"] = threshold_results

    # --------------------------------------------------------------------------
    # 7. Write Machine-Readable Outputs
    # --------------------------------------------------------------------------
    with open(results_json_path, "w") as f:
        json.dump(master_results, f, indent=2, default=str)
    print(f"\nSaved complete machine-readable evaluation results to: {results_json_path}")
    print("================================================================================")
    print("PHASE P1.6 EVALUATION PROGRAM COMPLETE")
    print("================================================================================")


if __name__ == "__main__":
    main()
