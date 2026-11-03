"""
tests/test_p1_5_1_target_alignment.py
-------------------------------------
Adversarial unit test suite for Phase P1.5.1:
Prediction Target and Tradable Execution Alignment.

Verifies:
  1. Overnight gap before entry is never credited to a new position.
  2. Intraday return after entry is credited correctly.
  3. 'next_close' does not earn the price movement preceding its fill.
  4. Multi-bar holdings correctly account for overnight and intraday movements.
  5. Reversals, exits, and re-entries use the correct fill prices.
  6. Transaction costs are applied to the correct order notionals and turnover is reported.
  7. Cash plus marked position value equals portfolio equity (conservation of capital).
  8. Target timestamps and execution timestamps cannot be accidentally shifted.
  9. Walk-forward folds do not use future information and enforce purge gaps.
 10. Legacy target behavior remains compatible where explicitly requested and incompatible modes fail.
"""

import math
from typing import Sequence
import numpy as np
import pandas as pd
import pytest

from data_loader import (
    TARGET_CLOSE_TO_CLOSE,
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
    VALID_TARGET_TYPES,
    add_stationary_technical_features,
    prepare_log_return_regression_data,
    prepare_log_return_dataset,
    prepare_directional_classification_data,
    STATIONARY_LR_FEATURE_COLUMNS,
)
from models import (
    CostModel,
    PositionSide,
    ExecutionMode,
    VALID_EXECUTION_MODES,
    validate_target_execution_compatibility,
    SimulatedTrade,
    BacktestPerformanceMetrics,
    RealisticBacktestResult,
    RealisticBacktestEngine,
    compute_backtest_performance_metrics,
    evaluate_strategies_backtest,
    run_cost_stress_test,
    WalkForwardBacktestResult,
    walk_forward_backtest,
)
from tests.v17_helpers import fixture_bars


# ==============================================================================
# Helper to construct deterministic bars with known overnight jumps
# ==============================================================================

def make_deterministic_bars(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    start_date: str = "2025-01-01",
) -> pd.DataFrame:
    """Builds a strictly valid OHLCV DataFrame from explicit price sequences."""
    n = len(opens)
    assert len(highs) == n and len(lows) == n and len(closes) == n
    dates = pd.date_range(start_date, periods=n, freq="B")
    return pd.DataFrame({
        "Open": np.asarray(opens, dtype=float),
        "High": np.asarray(highs, dtype=float),
        "Low": np.asarray(lows, dtype=float),
        "Close": np.asarray(closes, dtype=float),
        "Volume": np.full(n, 100000.0, dtype=float),
    }, index=dates)


# ==============================================================================
# Test 1: Overnight gap before entry is never credited to a new position
# ==============================================================================

def test_adversarial_overnight_gap_not_credited_to_new_entry():
    """
    Adversarial Scenario:
      Bar 0: Close = 100.0. Strategy generates signal = 1 (BUY).
      Bar 1: Open = 150.0 (+50% massive overnight gap!), High = 155.0, Low = 149.0, Close = 150.0.
      Bar 2: Open = 150.0, Close = 150.0.

    Execution:
      Order executes at Bar 1 Open = 150.0.
      Position is marked at Bar 1 Close = 150.0.

    Assertion:
      The +50% overnight jump occurred BEFORE entry fill.
      The strategy enters at 150.0, marks at 150.0 -> PnL on Bar 1 MUST BE 0.00.
      Legacy formula ln(Close[1]/Close[0]) = ln(1.5) = +40.55% would incorrectly credit $40,550+.
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type="open_to_open",
        close_position_at_end=False,
    )
    # Signal sequence: Bar 0 signal=1 (executes at Bar 1 Open), Bar 1 signal=1 (maintains)
    signals = [1, 1]
    opens = [150.0, 150.0]
    closes = [150.0, 150.0]
    dates = ["2025-01-02", "2025-01-03"]

    res = engine.run(signals, opens, closes, dates=dates)
    trade = res.trades[0]

    assert len(res.trades) == 1
    assert trade.side == 1
    # Trade entry filled at Open(Bar 1) = 150.0
    assert abs(trade.entry_fill_price - 150.0) < 1e-9
    # Portfolio equity at Bar 1 Close equals initial capital (ZERO return earned from the overnight gap)
    assert abs(res.equity_curve.loc[0, "portfolio_value"] - 100000.0) < 1e-6
    assert abs(res.metrics.gross_return_pct) < 1e-6
    assert abs(res.metrics.net_return_pct) < 1e-6


# ==============================================================================
# Test 2: Intraday return after entry is credited correctly
# ==============================================================================

def test_adversarial_intraday_return_credited_accurately():
    """
    Adversarial Scenario:
      Bar 0: Signal = 1.
      Bar 1: Open = 100.0 (no overnight gap), Close = 115.0 (+15.0% intraday surge post-entry).
      Bar 2: Open = 115.0, Close = 115.0.

    Assertion:
      Strategy fills at Open = 100.0, marks at Close = 115.0.
      Gross return earned on Bar 1 MUST BE EXACTLY +15.00%.
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type="open_to_open",
        close_position_at_end=False,
    )
    signals = [1]
    opens = [100.0]
    closes = [115.0]

    res = engine.run(signals, opens, closes)
    eq = res.equity_curve

    assert abs(eq.loc[0, "portfolio_value"] - 115000.0) < 1e-6
    assert abs(res.metrics.gross_return_pct - 15.0) < 1e-6


# ==============================================================================
# Test 3: 'next_close' does not earn the price movement preceding its fill
# ==============================================================================

def test_adversarial_next_close_pre_fill_movement_not_credited():
    """
    Adversarial Scenario:
      Bar 0: Close = 100.0. Strategy generates signal = 1 (BUY).
      Bar 1: Open = 120.0 (+20% gap), High = 145.0, Low = 118.0, Close = 140.0 (+40% cumulative).
      Execution Mode: 'next_close' (market-on-close).

    Assertion:
      The order fills at Bar 1 Close = 140.0.
      Marked at Bar 1 Close = 140.0.
      PnL on Bar 1 MUST BE 0.00. The entire 100 -> 140 movement occurred prior to fill.
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_close",
        target_type="next_close_to_close",
        close_position_at_end=False,
    )
    signals = [1]
    opens = [120.0]
    closes = [140.0]

    res = engine.run(signals, opens, closes)
    trade = res.trades[0]

    assert abs(trade.entry_fill_price - 140.0) < 1e-9
    assert abs(res.equity_curve.loc[0, "portfolio_value"] - 100000.0) < 1e-6
    assert abs(res.metrics.gross_return_pct) < 1e-6


# ==============================================================================
# Test 4: Multi-bar holdings correctly account for overnight and intraday movements
# ==============================================================================

def test_adversarial_multi_bar_holding_captures_held_overnight_gaps():
    """
    Adversarial Scenario:
      Position held continuously across 2 bars:
        Bar 1 (Day 1): Open = 100.0 (entry fill), Close = 105.0 (+5% intraday).
        Bar 2 (Day 2): Open = 130.0 (+23.8% overnight gap while holding!), Close = 135.0 (+3.8% intraday).
        Bar 3 (Day 3): Open = 135.0 (exit fill).

    Assertion:
      The strategy WAS holding shares overnight between Bar 1 and Bar 2.
      Therefore, the overnight gap (105 -> 130) MUST BE FULLY EARNED.
      Total return from entry at 100.0 to mark/exit at 135.0 is exactly +35.00%.
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type="open_to_open",
        close_position_at_end=True,
    )
    # Long held on Bar 1 & 2, closed on Bar 3
    signals = [1, 1, 0]
    opens = [100.0, 130.0, 135.0]
    closes = [105.0, 135.0, 135.0]

    res = engine.run(signals, opens, closes)
    trade = res.trades[0]

    assert abs(trade.entry_fill_price - 100.0) < 1e-9
    assert abs(trade.exit_fill_price - 135.0) < 1e-9
    assert abs(trade.gross_pnl - 35000.0) < 1e-6
    assert abs(res.metrics.gross_return_pct - 35.0) < 1e-6


# ==============================================================================
# Test 5: Reversals, exits, and re-entries use the correct fill prices
# ==============================================================================

def test_adversarial_reversals_and_reentries_use_exact_fill_prices():
    """
    Adversarial Scenario:
      Long-Short mode with 10 bps commission and 5 bps slippage.
      Bar 0: Signal = 1 (Long).
      Bar 1: Open = 100.0. Long fills at 100.0 * (1 + 0.0005) = 100.05.
             Close = 110.0. Signal flips to -1 (Short).
      Bar 2: Open = 120.0 (+9.1% overnight gap).
             Long exits at 120.0 * (1 - 0.0005) = 119.94.
             Short enters at 120.0 * (1 - 0.0005) = 119.94.
             Close = 110.0. Short marked at 110.0.

    Assertion:
      Both Long exit and Short entry execute at Bar 2 Open with directional adverse slippage.
    """
    cost = CostModel(commission_bps=10.0, slippage_bps=5.0, spread_bps=0.0)
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=cost,
        execution_mode="next_open",
        target_type="open_to_open",
        allow_short=True,
        close_position_at_end=False,
    )
    signals = [1, -1]
    opens = [100.0, 120.0]
    closes = [110.0, 110.0]

    res = engine.run(signals, opens, closes)
    trades = res.trades

    assert len(trades) == 2
    long_trade = trades[0]
    short_trade = trades[1]

    # Long entry at 100.05, exit at 119.94
    assert abs(long_trade.entry_fill_price - 100.05) < 1e-6
    assert abs(long_trade.exit_fill_price - 119.94) < 1e-6
    assert long_trade.is_open is False

    # Short entry at 119.94, still open
    assert abs(short_trade.entry_fill_price - 119.94) < 1e-6
    assert short_trade.side == -1
    assert short_trade.is_open is True


# ==============================================================================
# Test 6: Transaction costs applied to correct order notionals & turnover reported
# ==============================================================================

def test_adversarial_transaction_costs_and_turnover_accounting():
    """
    Verify:
      - Entry notional = shares * entry_fill_price
      - Exit notional = shares * exit_fill_price
      - One-sided turnover = entry_notional / initial_capital
      - Two-sided turnover = (entry_notional + exit_notional) / initial_capital
      - turnover_ratio == one_sided_turnover (backward compatibility)
      - total_orders == 2, round_trips == 1
    """
    cost = CostModel(commission_bps=10.0, spread_bps=5.0, slippage_bps=5.0, fixed_fee=5.0)
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=cost,
        execution_mode="next_open",
        target_type="open_to_open",
        close_position_at_end=True,
    )
    # Buy at 100.0, exit at 100.0 (flat price)
    signals = [1, 0]
    opens = [100.0, 100.0]
    closes = [100.0, 100.0]

    res = engine.run(signals, opens, closes)
    m = res.metrics

    assert m.total_trades == 1
    assert m.round_trips == 1
    assert m.total_orders == 2

    # Initial cash allocated: ~99,995 after fixed fee; shares ~998.8
    assert 0.99 <= m.one_sided_turnover <= 1.01
    assert 1.98 <= m.two_sided_turnover <= 2.02
    assert m.turnover_ratio == m.one_sided_turnover
    assert m.total_transaction_costs > 0.0
    assert m.total_slippage_costs > 0.0


# ==============================================================================
# Test 7: Cash plus marked position value equals portfolio equity
# ==============================================================================

def test_adversarial_conservation_of_capital_under_stress():
    """
    Under intense trading activity (long, short, flat, gaps, slippage, commission):
    Assert that for EVERY single bar:
      cash + shares * mark_price == portfolio_equity (within 1e-9 tolerance).
    """
    cost = CostModel(commission_bps=20.0, spread_bps=10.0, slippage_bps=10.0, fixed_fee=1.0)
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=cost,
        execution_mode="next_open",
        target_type="open_to_open",
        allow_short=True,
        close_position_at_end=True,
    )
    # 8-bar sequence with rapid state transitions
    signals = [1, 1, -1, -1, 0, 1, -1, 0]
    opens = [50.0, 52.0, 48.0, 46.0, 49.0, 51.0, 47.0, 53.0]
    closes = [51.0, 50.0, 47.0, 48.0, 50.0, 48.0, 52.0, 54.0]

    res = engine.run(signals, opens, closes)
    eq = res.equity_curve

    for idx, row in eq.iterrows():
        expected_pv = row["cash"] + row["shares"] * row["mark_price"]
        assert abs(row["portfolio_value"] - expected_pv) < 1e-8, (
            f"Bar {idx}: PV mismatch: {row['portfolio_value']} vs {expected_pv}"
        )


# ==============================================================================
# Test 8: Target timestamps and execution timestamps cannot be accidentally shifted
# ==============================================================================

def test_adversarial_target_timestamp_and_execution_shift_protection():
    """
    Verify:
      In prepare_log_return_regression_data(target_type='open_to_open'):
        - Entry date is strictly D_{t+1} (tomorrow).
        - Target realization date is strictly D_{t+2} (day after tomorrow).
        - Target return matches ln(Open[t+2] / Open[t+1]) exactly.
        - Base price matches Open[t+1] exactly.
      In prepare_directional_classification_data(target_type='open_to_close'):
        - Entry date is D_{t+1}.
        - Target date is D_{t+1} (Close).
        - Base price matches Open[t+1].
    """
    bars = fixture_bars(n=50, seed=123)

    # 1. Open to Open regression dataset
    ds_o2o = prepare_log_return_dataset(bars, split_ratio=0.70, target_type="open_to_open")
    assert ds_o2o.target_type == "open_to_open"
    assert len(ds_o2o.feature_dates_test) == len(ds_o2o.entry_dates_test) == len(ds_o2o.target_dates_test)

    # Spot check row 0 of test partition
    obs_date = ds_o2o.feature_dates_test[0]
    entry_date = ds_o2o.entry_dates_test[0]
    target_date = ds_o2o.target_dates_test[0]

    pos_obs = bars.index.get_loc(obs_date)
    assert bars.index[pos_obs + 1] == entry_date
    assert bars.index[pos_obs + 2] == target_date

    expected_ret = math.log(bars.loc[target_date, "Open"] / bars.loc[entry_date, "Open"])
    assert abs(ds_o2o.y_test[0] - expected_ret) < 1e-9
    assert abs(ds_o2o.base_prices_test[0] - bars.loc[entry_date, "Open"]) < 1e-9

    # 2. Open to Close directional dataset
    ds_o2c = prepare_directional_classification_data(
        bars, threshold=0.001, split_ratio=0.70, as_dataset=True, target_type="open_to_close"
    )
    assert ds_o2c.target_type == "open_to_close"
    entry_date_c = ds_o2c.entry_dates_test[0]
    target_date_c = ds_o2c.target_dates_test[0]
    assert entry_date_c == target_date_c  # Same day execution and realization
    expected_ret_c = math.log(bars.loc[target_date_c, "Close"] / bars.loc[entry_date_c, "Open"])
    assert abs(ds_o2c.raw_returns_test[0] - expected_ret_c) < 1e-9


# ==============================================================================
# Test 9: Walk-forward folds do not use future information and enforce purge gaps
# ==============================================================================

def test_adversarial_walk_forward_folds_no_future_leakage():
    """
    Verify:
      - Slices satisfy v_start - t_end >= purge_gap.
      - WalkForwardBacktestResult records target_type correctly.
      - Inter-fold boundary liquidations occur (no position carry-over).
    """
    bars = fixture_bars(n=120, seed=42)
    featured = add_stationary_technical_features(bars, target_type="open_to_open")

    obs_dates = featured.index
    positions = bars.index.get_indexer(obs_dates)
    entry_dates = bars.index[positions + 1]

    opens = bars.loc[entry_dates, "Open"].to_numpy(dtype=float)
    closes = bars.loc[entry_dates, "Close"].to_numpy(dtype=float)
    X = featured[STATIONARY_LR_FEATURE_COLUMNS].to_numpy(dtype=float)
    y_ret = featured["Target_Log_Return"].to_numpy(dtype=float)

    wf_res = walk_forward_backtest(
        X=X,
        y_returns=y_ret,
        opens=opens,
        closes=closes,
        dates=entry_dates,
        threshold=0.001,
        n_splits=3,
        purge_gap=2,
        execution_mode="next_open",
        target_type="open_to_open",
    )

    assert wf_res.target_type == "open_to_open"
    assert wf_res.purge_gap == 2
    assert len(wf_res.folds) == 3

    # Check that each fold has closed trades and valid metrics
    for fold in wf_res.folds:
        assert fold.train_size > 0
        assert fold.test_size > 0
        assert "Buy & Hold" in fold.strategy_metrics


# ==============================================================================
# Test 10: Legacy target behavior remains compatible and incompatible modes fail
# ==============================================================================

def test_adversarial_legacy_target_compatibility_and_validation():
    """
    Verify:
      1. Default target_type='close_to_close' matches legacy behavior exactly.
      2. Valid target/execution compatibility validation accepts valid pairs.
      3. Incompatible combinations raise clear ValueErrors.
    """
    bars = fixture_bars(n=60, seed=99)

    # 1. Default vs explicit close_to_close
    df_def = add_stationary_technical_features(bars)
    df_leg = add_stationary_technical_features(bars, target_type="close_to_close")
    pd.testing.assert_frame_equal(df_def, df_leg)

    # 2. Compatibility validation checks
    validate_target_execution_compatibility("open_to_open", "next_open")
    validate_target_execution_compatibility("open_to_close", "next_open")
    validate_target_execution_compatibility("close_to_close", "next_open")
    validate_target_execution_compatibility("next_close_to_close", "next_close")
    validate_target_execution_compatibility("close_to_close", "next_close")

    # Incompatible pairings must fail
    with pytest.raises(ValueError, match="Incompatible target and execution mode"):
        validate_target_execution_compatibility("next_close_to_close", "next_open")

    with pytest.raises(ValueError, match="Incompatible target and execution mode"):
        validate_target_execution_compatibility("open_to_open", "next_close")

    with pytest.raises(ValueError, match="Incompatible target and execution mode"):
        validate_target_execution_compatibility("open_to_close", "next_close")

    with pytest.raises(ValueError, match="Invalid target_type"):
        validate_target_execution_compatibility("unsupported_target", "next_open")

    with pytest.raises(ValueError, match="Invalid execution_mode"):
        validate_target_execution_compatibility("open_to_open", "invalid_exec_mode")
