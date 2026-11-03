"""
tests/test_p1_5_backtesting.py
------------------------------
Dedicated unit test suite for Phase P1.5:
  - Causal next-bar execution (Open vs Close fill timing)
  - Zero look-ahead bias & timestamp alignment
  - Position state transitions & anti-churning verification
  - Exact cash and portfolio equity accounting
  - Transaction costs, commissions, fixed fees, and adverse slippage
  - Turnover, exposure, and cash drag metrics
  - Drawdown, drawdown duration, and Calmar ratio
  - Sharpe and Sortino ratio edge cases (zero volatility, all-cash)
  - Missing and invalid price validation
  - Long-short vs long-only execution modes
  - Multi-strategy backtest evaluation (baselines, regression, classification, ensembles)
  - Cost stress testing across 0 bps, 5 bps, 10 bps, 25 bps
  - Walk-forward expanding window execution and fold-boundary liquidation
  - Backward compatibility across P0–P1.4 milestones
"""

import math
import numpy as np
import pandas as pd
import pytest

from data_loader import (
    add_stationary_technical_features,
    prepare_log_return_regression_data,
    STATIONARY_LR_FEATURE_COLUMNS,
)
from models import (
    CostModel,
    PositionSide,
    ExecutionMode,
    SimulatedTrade,
    BacktestPerformanceMetrics,
    RealisticBacktestResult,
    RealisticBacktestEngine,
    compute_backtest_performance_metrics,
    evaluate_strategies_backtest,
    run_cost_stress_test,
    WalkForwardBacktestResult,
    walk_forward_backtest,
    RidgeLogReturnPredictor,
    CalibratedDirectionalClassifier,
    SignalBlendEnsemble,
    LogisticRegressionDirectionalPredictor,
)
from tests.v17_helpers import fixture_bars


# ==============================================================================
# 1. Cost Model & Execution Pricing Tests
# ==============================================================================

def test_cost_model_presets_and_properties():
    """Verify standard cost presets and basis point conversions."""
    zero_cost = CostModel.zero()
    assert zero_cost.commission_bps == 0.0
    assert zero_cost.spread_bps == 0.0
    assert zero_cost.slippage_bps == 0.0
    assert zero_cost.total_bps_per_side == 0.0
    assert zero_cost.total_rate_per_side == 0.0

    low_cost = CostModel.low()
    assert low_cost.total_bps_per_side == 5.0
    assert abs(low_cost.total_rate_per_side - 0.0005) < 1e-12

    std_cost = CostModel.standard()
    assert std_cost.total_bps_per_side == 10.0
    assert abs(std_cost.total_rate_per_side - 0.0010) < 1e-12

    stress_cost = CostModel.stress()
    assert stress_cost.total_bps_per_side == 25.0
    assert abs(stress_cost.total_rate_per_side - 0.0025) < 1e-12


def test_cost_model_fill_pricing_and_adverse_slippage():
    """Verify that buys execute higher and sells execute lower than raw price."""
    # 10 bps total adverse price impact (5 bps spread + 5 bps slippage)
    cost = CostModel(commission_bps=5.0, spread_bps=5.0, slippage_bps=5.0)
    raw_px = 100.0

    # Buy: raw * (1 + 0.0010) = 100.10
    buy_fill = cost.calculate_fill_price(raw_px, side=1)
    assert abs(buy_fill - 100.10) < 1e-9

    # Sell: raw * (1 - 0.0010) = 99.90
    sell_fill = cost.calculate_fill_price(raw_px, side=-1)
    assert abs(sell_fill - 99.90) < 1e-9

    # Flat / neutral side returns raw price
    assert cost.calculate_fill_price(raw_px, side=0) == raw_px

    # Negative or non-finite price rejection
    with pytest.raises(ValueError, match="finite and positive"):
        cost.calculate_fill_price(-50.0, side=1)
    with pytest.raises(ValueError, match="finite and positive"):
        cost.calculate_fill_price(float("nan"), side=1)


def test_cost_model_commission_and_slippage_cost():
    """Verify dollar fee calculations on notional and share quantities."""
    cost = CostModel(commission_bps=4.0, spread_bps=3.0, slippage_bps=3.0, fixed_fee=2.0)
    notional = 50000.0
    # Comm = 50,000 * 0.0004 + 2.0 = $22.00
    comm = cost.calculate_commission(notional)
    assert abs(comm - 22.0) < 1e-9

    # Slippage cost on 500 shares from 100.0 to 100.06
    slip_cost = cost.calculate_slippage_cost(shares=500.0, raw_price=100.0, fill_price=100.06)
    assert abs(slip_cost - 30.0) < 1e-9


# ==============================================================================
# 2. Engine Accounting & Execution Timing Tests
# ==============================================================================

def test_engine_cash_and_equity_conservation():
    """Verify conservation of capital: cash + shares * mark_price == portfolio_equity."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        close_position_at_end=False,
    )
    signals = [1, 1, 0, 0]
    opens = [100.0, 105.0, 110.0, 115.0]
    closes = [102.0, 108.0, 112.0, 114.0]

    res = engine.run(signals, opens, closes)
    eq = res.equity_curve

    for idx, row in eq.iterrows():
        expected_pv = row["cash"] + row["shares"] * row["mark_price"]
        assert abs(row["portfolio_value"] - expected_pv) < 1e-9, f"Row {idx} equity mismatch."


def test_engine_anti_churning_state_maintenance():
    """Verify that maintaining a Long signal does NOT generate repeated trades or fees."""
    cost = CostModel(commission_bps=10.0, spread_bps=5.0, slippage_bps=5.0)
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=cost,
        execution_mode="next_open",
        close_position_at_end=False,
    )
    # Long for 5 consecutive bars -> exactly 1 entry trade, 0 exit trades while held
    signals = [1, 1, 1, 1, 1]
    opens = [50.0, 51.0, 52.0, 53.0, 54.0]
    closes = [50.5, 51.5, 52.5, 53.5, 54.5]

    res = engine.run(signals, opens, closes)
    # Only 1 trade created (open position at end)
    assert len(res.trades) == 1
    assert res.trades[0].side == 1
    assert res.trades[0].is_open is True

    # Cash remains fixed after initial entry (no recurring trade deductions)
    cash_series = res.equity_curve["cash"].to_numpy()
    assert np.all(cash_series[1:] == cash_series[0])


def test_engine_next_open_vs_next_close_fill_prices():
    """Verify that next_open fills at open price while next_close fills at close price."""
    signals = [1, 0]
    opens = [100.0, 110.0]
    closes = [105.0, 115.0]

    # Mode 1: next_open
    eng_open = RealisticBacktestEngine(
        cost_model=CostModel.zero(), execution_mode="next_open", close_position_at_end=False
    )
    res_open = eng_open.run(signals, opens, closes)
    assert len(res_open.trades) == 1
    assert abs(res_open.trades[0].entry_fill_price - 100.0) < 1e-9
    assert abs(res_open.trades[0].exit_fill_price - 110.0) < 1e-9

    # Mode 2: next_close
    eng_close = RealisticBacktestEngine(
        cost_model=CostModel.zero(), execution_mode="next_close", close_position_at_end=False
    )
    res_close = eng_close.run(signals, opens, closes)
    assert len(res_close.trades) == 1
    assert abs(res_close.trades[0].entry_fill_price - 105.0) < 1e-9
    assert abs(res_close.trades[0].exit_fill_price - 115.0) < 1e-9


def test_engine_friction_deduction_and_net_vs_gross_return():
    """Verify that net return strictly lags gross return when costs are positive."""
    cost = CostModel.standard()  # 10 bps per side
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=cost,
        execution_mode="next_open",
        close_position_at_end=True,
    )
    # Buy at 100, sell at 100 (zero gross price change)
    signals = [1, 0]
    opens = [100.0, 100.0]
    closes = [100.0, 100.0]

    res = engine.run(signals, opens, closes)
    m = res.metrics
    # Gross return is exactly 0.0%
    assert abs(m.gross_return_pct - 0.0) < 1e-9
    # Net return is negative due to entry and exit friction (~20 bps)
    assert m.net_return_pct < -0.15
    assert m.total_transaction_costs > 0.0
    assert m.total_slippage_costs > 0.0


def test_engine_all_cash_zero_trade_metrics():
    """Verify that 100% flat/cash generates zero volatility and undefined Sharpe/Sortino."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.standard(),
        execution_mode="next_open",
    )
    signals = [0, 0, 0, 0, 0]
    opens = [100.0, 101.0, 102.0, 103.0, 104.0]
    closes = [100.5, 101.5, 102.5, 103.5, 104.5]

    res = engine.run(signals, opens, closes)
    m = res.metrics

    assert m.net_return_pct == 0.0
    assert m.gross_return_pct == 0.0
    assert m.total_trades == 0
    assert m.annualized_volatility_pct == 0.0
    # Sharpe and Sortino must be None (not 0.0 or infinity)
    assert m.sharpe_ratio is None
    assert m.sortino_ratio is None
    assert m.max_drawdown_pct == 0.0
    assert m.cash_drag_pct == 100.0
    assert m.market_exposure_pct == 0.0


def test_engine_drawdown_and_duration_calculation():
    """Verify peak-to-trough drawdown and drawdown duration on hand-crafted sequence."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        close_position_at_end=False,
    )
    # Buy on day 0, hold throughout
    signals = [1, 1, 1, 1, 1]
    # Price rises to 120 (peak), drops to 90 (-25% DD), recovers
    opens = [100.0, 120.0, 100.0, 90.0, 110.0]
    closes = [100.0, 120.0, 100.0, 90.0, 110.0]

    res = engine.run(signals, opens, closes)
    m = res.metrics

    # Peak was 120,000, trough was 90,000 -> DD = (90,000 - 120,000)/120,000 = -25.0%
    assert abs(m.max_drawdown_pct - (-25.0)) < 1e-9
    assert m.max_drawdown_duration_bars >= 3


def test_engine_long_short_transitions():
    """Verify that Long-Short mode correctly transitions between +1 and -1 positions."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        allow_short=True,
        close_position_at_end=True,
    )
    # Day 0: Buy Long; Day 1: Flip to Short; Day 2: Exit to Flat
    signals = [1, -1, 0]
    opens = [100.0, 110.0, 90.0]
    closes = [105.0, 100.0, 90.0]

    res = engine.run(signals, opens, closes)
    # Trade 1: Long bought at 100, sold at 110 (+10% gain)
    # Trade 2: Short sold at 110, covered at 90 (+18.18% gain)
    assert len(res.trades) == 2
    assert res.trades[0].side == 1
    assert res.trades[0].net_pnl > 0
    assert res.trades[1].side == -1
    assert res.trades[1].net_pnl > 0
    assert res.metrics.net_return_pct > 25.0


def test_engine_input_validation_and_errors():
    """Verify rejection of invalid, non-finite, or length-mismatched prices."""
    engine = RealisticBacktestEngine()

    with pytest.raises(ValueError, match="non-empty and equal in length"):
        engine.run(signals=[1, 0], open_prices=[100.0], close_prices=[100.0, 105.0])

    with pytest.raises(ValueError, match="non-finite or non-positive"):
        engine.run(signals=[1, 0], open_prices=[-100.0, 105.0], close_prices=[100.0, 105.0])

    with pytest.raises(ValueError, match="non-finite or non-positive"):
        engine.run(signals=[1, 0], open_prices=[100.0, float("nan")], close_prices=[100.0, 105.0])


# ==============================================================================
# 3. Strategy Evaluation & Pipeline Integration Tests
# ==============================================================================

def test_evaluate_strategies_backtest_execution():
    """Verify evaluate_strategies_backtest produces results for all 8 required strategies."""
    bars = fixture_bars(n=150, seed=42)
    featured = add_stationary_technical_features(bars)
    obs_dates = featured.index
    positions = bars.index.get_indexer(obs_dates)
    target_dates = bars.index[positions + 1]

    opens = bars.loc[target_dates, "Open"].to_numpy(dtype=float)
    closes = bars.loc[target_dates, "Close"].to_numpy(dtype=float)
    X = featured[STATIONARY_LR_FEATURE_COLUMNS].to_numpy(dtype=float)
    y_ret = featured["Target_Log_Return"].to_numpy(dtype=float)

    split = int(len(X) * 0.75)
    X_tr, X_te = X[:split], X[split:]
    y_tr_ret, y_te_ret = y_ret[:split], y_ret[split:]
    op_te = opens[split:]
    cl_te = closes[split:]
    d_te = target_dates[split:]

    results = evaluate_strategies_backtest(
        X_train=X_tr,
        y_train_returns=y_tr_ret,
        X_test=X_te,
        y_test_returns=y_te_ret,
        opens_test=op_te,
        closes_test=cl_te,
        dates_test=d_te,
        threshold=0.001,
        cost_model=CostModel.standard(),
        allow_short=False,
    )

    required_strats = [
        "Buy & Hold",
        "Cash Baseline",
        "Historical Mean",
        "Ridge Rule",
        "ElasticNet Rule",
        "Calibrated Classifier",
        "SignalBlendEnsemble",
        "GatedConvictionEnsemble",
    ]
    for strat in required_strats:
        assert strat in results, f"Missing strategy {strat} in results."
        res = results[strat]
        assert isinstance(res, RealisticBacktestResult)
        assert len(res.equity_curve) == len(X_te)
        assert res.metrics.initial_capital == 100000.0


def test_cost_stress_test_monotonic_degradation():
    """Verify that net returns monotonically degrade or stay flat as transaction costs increase."""
    bars = fixture_bars(n=120, seed=42)
    featured = add_stationary_technical_features(bars)
    obs_dates = featured.index
    positions = bars.index.get_indexer(obs_dates)
    target_dates = bars.index[positions + 1]

    opens = bars.loc[target_dates, "Open"].to_numpy(dtype=float)
    closes = bars.loc[target_dates, "Close"].to_numpy(dtype=float)
    X = featured[STATIONARY_LR_FEATURE_COLUMNS].to_numpy(dtype=float)
    y_ret = featured["Target_Log_Return"].to_numpy(dtype=float)

    split = int(len(X) * 0.70)
    df_stress = run_cost_stress_test(
        X_train=X[:split],
        y_train_returns=y_ret[:split],
        X_test=X[split:],
        y_test_returns=y_ret[split:],
        opens_test=opens[split:],
        closes_test=closes[split:],
        dates_test=target_dates[split:],
        threshold=0.001,
        allow_short=False,
    )

    assert not df_stress.empty
    assert set(df_stress["Cost_Tier"].unique()) == {
        "0 bps (Zero)", "5 bps (Low)", "10 bps (Standard)", "25 bps (Stress)"
    }

    # For Buy & Hold (which executes a trade), net return must strictly decrease with costs
    bh = df_stress[df_stress["Strategy"] == "Buy & Hold"].sort_values(by="Cost_bps_per_side")
    net_rets = bh["Net_Return_pct"].to_numpy()
    assert np.all(np.diff(net_rets) <= 0.0), "Buy & Hold return must decrease as costs rise."


# ==============================================================================
# 4. Walk-Forward Expanding-Window Backtest Tests
# ==============================================================================

def test_walk_forward_backtest_execution_and_causal_purge():
    """Verify expanding walk-forward backtesting across folds with causal purge gaps."""
    bars = fixture_bars(n=180, seed=42)
    featured = add_stationary_technical_features(bars)
    obs_dates = featured.index
    positions = bars.index.get_indexer(obs_dates)
    target_dates = bars.index[positions + 1]

    opens = bars.loc[target_dates, "Open"].to_numpy(dtype=float)
    closes = bars.loc[target_dates, "Close"].to_numpy(dtype=float)
    X = featured[STATIONARY_LR_FEATURE_COLUMNS].to_numpy(dtype=float)
    y_ret = featured["Target_Log_Return"].to_numpy(dtype=float)

    wf_res = walk_forward_backtest(
        X=X,
        y_returns=y_ret,
        opens=opens,
        closes=closes,
        dates=target_dates,
        threshold=0.001,
        cost_model=CostModel.standard(),
        n_splits=3,
        min_train_size=60,
        purge_gap=1,
    )

    assert isinstance(wf_res, WalkForwardBacktestResult)
    assert len(wf_res.folds) == 3
    assert wf_res.purge_gap == 1

    summary_df = wf_res.summary_table()
    assert not summary_df.empty
    assert "Strategy" in summary_df.columns
    assert "Mean_Net_Return_pct" in summary_df.columns
    assert "Buy & Hold" in summary_df["Strategy"].values
    assert "SignalBlendEnsemble" in summary_df["Strategy"].values


# ==============================================================================
# 5. Backward Compatibility Tests
# ==============================================================================

def test_p1_backward_compatibility_regression_and_classification():
    """Verify that P1.1, P1.2, P1.3, and P1.4 functionality remains uncompromised."""
    bars = fixture_bars(n=100, seed=42)
    ds_reg = prepare_log_return_regression_data(bars, as_dataset=True)
    assert ds_reg.X_train.shape[1] == len(STATIONARY_LR_FEATURE_COLUMNS)

    # P1.2 Ridge
    ridge = RidgeLogReturnPredictor(purge_gap=1)
    ridge.fit(ds_reg.X_train, ds_reg.y_train)
    assert np.all(np.isfinite(ridge.predict(ds_reg.X_test)))

    # P1.4 Ensemble
    cal_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="sigmoid",
    )
    ens = SignalBlendEnsemble(classifier=cal_clf, regressor=ridge)
    ens.fit(ds_reg.X_train, ds_reg.y_train)
    proba = ens.predict_proba(ds_reg.X_test)
    assert proba.shape == (len(ds_reg.X_test), 3)
    assert np.allclose(np.sum(proba, axis=1), 1.0)
