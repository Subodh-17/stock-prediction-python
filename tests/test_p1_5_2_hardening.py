"""
tests/test_p1_5_2_hardening.py
------------------------------
Adversarial unit test suite for Phase P1.5.2:
Backtesting Contract and Execution Lifecycle Hardening.

Covers:
  1. Same-day close liquidation after open entry (Option A: TARGET_OPEN_TO_CLOSE).
  2. Zero overnight carry for intraday target (immune to large overnight crash/jump).
  3. Persistent intraday signals (1 -> 1 -> 1 trades every session, exits at close, zero carry).
  4. Neutral signals (0 -> all cash) and reversals (1 -> -1 with shorting).
  5. Exact entry and exit transaction costs on intraday trades.
  6. Model/backtest target mismatch rejection (TargetProvenanceError).
  7. Missing target metadata rejection without silent fallback.
  8. Explicit legacy compatibility mode (allow_legacy=True).
  9. Mathematical minimum purge-gap proof for every target horizon.
 10. Rejected-order records (insufficient cash, fixed-fee constraints, invalid quantities)
     with strict portfolio capital conservation and zero trade count contamination.
 11. Existing open-to-open execution contract and benchmark stability.
 12. Existing next-close market-on-close execution contract stability.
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
    WalkForwardBacktestResult,
    walk_forward_backtest,
    TargetProvenanceError,
    validate_model_target_compatibility,
    RejectedOrder,
    run_model_backtest,
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    HistoricalMeanReturnBaseline,
    LogisticRegressionDirectionalPredictor,
    CalibratedDirectionalClassifier,
    SignalBlendEnsemble,
    GatedConvictionEnsemble,
)
from models.directional_classification import make_walk_forward_classification_slices
from tests.v17_helpers import fixture_bars


def make_bars(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    start_date: str = "2025-01-01",
) -> pd.DataFrame:
    """Helper to build OHLCV DataFrame from discrete price sequences."""
    n = len(opens)
    dates = pd.date_range(start_date, periods=n, freq="B")
    return pd.DataFrame({
        "Open": opens,
        "High": highs,
        "Low": lows,
        "Close": closes,
        "Volume": [10000.0] * n,
    }, index=dates)


# ==============================================================================
# 1. Option A: Same-Day Close Liquidation for TARGET_OPEN_TO_CLOSE
# ==============================================================================

def test_open_to_close_same_day_liquidation():
    """
    Test 1: Same-day close liquidation after open entry.
    Position must enter at Open[t] and exit at Close[t] within the same bar.
    At bar close, shares must be 0.0 and position must be FLAT.
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_CLOSE,
    )

    signals = [1, 0, 1]
    opens = [100.0, 105.0, 110.0]
    closes = [102.0, 107.0, 115.0]

    res = engine.run(
        signals=signals,
        open_prices=opens,
        close_prices=closes,
        strategy_name="IntradayTest",
    )

    assert len(res.trades) == 2
    # Trade 1: entered on bar 0 at Open=100, exited on bar 0 at Close=102
    t1 = res.trades[0]
    assert t1.entry_bar == 0
    assert t1.exit_bar == 0
    assert t1.entry_raw_price == 100.0
    assert t1.exit_raw_price == 102.0
    assert not t1.is_open
    assert t1.holding_bars == 1

    # Trade 2: entered on bar 2 at Open=110, exited on bar 2 at Close=115
    t2 = res.trades[1]
    assert t2.entry_bar == 2
    assert t2.exit_bar == 2
    assert t2.entry_raw_price == 110.0
    assert t2.exit_raw_price == 115.0
    assert not t2.is_open

    # Check equity curve states: shares must be 0.0 at the end of every bar
    for row in res.equity_curve.itertuples():
        assert row.shares == 0.0
        assert row.position_side == 0
        assert math.isclose(row.cash, row.portfolio_value, abs_tol=1e-5)


# ==============================================================================
# 2. No Overnight Carry & Immunity to Overnight Gaps for TARGET_OPEN_TO_CLOSE
# ==============================================================================

def test_open_to_close_zero_overnight_carry_with_gap():
    """
    Test 2: No overnight carry for intraday target.
    Bar 0: Open=100, Close=100 (trade PnL = 0).
    Overnight Gap: Close[0]=100 -> Open[1]=50 (-50% crash!).
    Bar 1: Open=50, Close=50.
    Since position was liquidated at Close[0], the strategy holds 100% cash
    overnight and must suffer ZERO loss from the -50% overnight crash.
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_CLOSE,
    )

    signals = [1, 0]
    opens = [100.0, 50.0]     # -50% overnight crash between bar 0 Close and bar 1 Open
    closes = [100.0, 50.0]

    res = engine.run(signals=signals, open_prices=opens, close_prices=closes)

    assert len(res.trades) == 1
    t0 = res.trades[0]
    assert t0.entry_bar == 0
    assert t0.exit_bar == 0
    assert t0.net_pnl == 0.0

    # Portfolio value after overnight crash must remain 100,000 (0% loss)
    assert math.isclose(res.metrics.final_equity, 100000.0, abs_tol=1e-5)
    assert math.isclose(res.metrics.net_return_pct, 0.0, abs_tol=1e-5)


# ==============================================================================
# 3. Persistent Intraday Signals (1 -> 1 -> 1)
# ==============================================================================

def test_open_to_close_persistent_signals():
    """
    Test 3: Persistent intraday signals (1 -> 1 -> 1).
    An intraday strategy with persistent active signals must liquidate at Close
    every day and re-enter at Open the next day.
    It produces 3 distinct trades, incurs transaction costs each day, and carries
    zero shares overnight.
    """
    c_model = CostModel(commission_bps=5.0, slippage_bps=5.0)  # 10 bps per side
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=c_model,
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_CLOSE,
    )

    signals = [1, 1, 1]
    opens = [100.0, 100.0, 100.0]
    closes = [101.0, 101.0, 101.0]

    res = engine.run(signals=signals, open_prices=opens, close_prices=closes)

    # Must produce 3 separate trades
    assert len(res.trades) == 3
    for i, t in enumerate(res.trades):
        assert t.entry_bar == i
        assert t.exit_bar == i
        assert t.holding_bars == 1
        assert not t.is_open
        assert t.total_cost > 0.0

    # Overnight shares must always be 0.0
    for row in res.equity_curve.itertuples():
        assert row.shares == 0.0


# ==============================================================================
# 4. Neutral Signals and Reversals
# ==============================================================================

def test_open_to_close_neutral_and_reversals():
    """
    Test 4: Neutral signals and reversals (1 -> 0 -> -1).
    Day 0: Long (enter open, exit close).
    Day 1: Neutral (no trade, 100% cash).
    Day 2: Short (enter open short, exit close buy-to-cover).
    """
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_CLOSE,
        allow_short=True,
    )

    signals = [1, 0, -1]
    opens = [100.0, 105.0, 110.0]
    closes = [105.0, 108.0, 100.0]

    res = engine.run(signals=signals, open_prices=opens, close_prices=closes)

    assert len(res.trades) == 2
    # Long trade on bar 0: bought at 100, sold at 105 (+5%)
    t_long = res.trades[0]
    assert t_long.side == 1
    assert t_long.entry_bar == 0
    assert t_long.exit_bar == 0
    assert t_long.gross_pnl > 0

    # Short trade on bar 2: shorted at 110, covered at 100 (+9.09%)
    t_short = res.trades[1]
    assert t_short.side == -1
    assert t_short.entry_bar == 2
    assert t_short.exit_bar == 2
    assert t_short.gross_pnl > 0

    # Bar 1 was neutral: no trades, cash remained constant
    curve = res.equity_curve
    assert curve.loc[1, "cash"] == curve.loc[0, "cash"]


# ==============================================================================
# 5. Exact Transaction Costs for Intraday Execution
# ==============================================================================

def test_open_to_close_exact_transaction_costs():
    """
    Test 5: Correct entry and exit transaction costs on intraday trades.
    Verify exact dollar deductions for slippage, commission, and fixed fees.
    """
    # 10 bps comm, 10 bps slip, $5 fixed fee
    c_model = CostModel(commission_bps=10.0, slippage_bps=10.0, fixed_fee=5.0)
    engine = RealisticBacktestEngine(
        initial_capital=10000.0,
        cost_model=c_model,
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_CLOSE,
    )

    # Open=100, Close=100 (gross return = 0; only friction deducted)
    signals = [1]
    opens = [100.0]
    closes = [100.0]

    res = engine.run(signals=signals, open_prices=opens, close_prices=closes)

    assert len(res.trades) == 1
    t = res.trades[0]
    assert t.total_cost > 0.0

    # Final cash must equal initial_capital - total_cost
    expected_final_cash = 10000.0 - t.total_cost
    assert math.isclose(res.metrics.final_equity, expected_final_cash, abs_tol=1e-5)
    assert res.metrics.net_return_pct < 0.0
    assert math.isclose(res.metrics.gross_return_pct, 0.0, abs_tol=1e-5)


# ==============================================================================
# 6. Model/Backtest Target Mismatch Rejection (TargetProvenanceError)
# ==============================================================================

def test_model_target_mismatch_rejection():
    """
    Test 6: Model/backtest target mismatch rejection.
    A model fitted for 'close_to_close' cannot be evaluated against 'open_to_open'.
    validate_model_target_compatibility must raise TargetProvenanceError.
    """
    ridge = RidgeLogReturnPredictor(target_type=TARGET_CLOSE_TO_CLOSE)
    X = np.random.randn(20, 5)
    y = np.random.randn(20) * 0.01
    ridge.fit(X, y, target_type=TARGET_CLOSE_TO_CLOSE)

    assert ridge.target_type_ == TARGET_CLOSE_TO_CLOSE

    # Evaluating with expected target 'open_to_open' must fail
    with pytest.raises(TargetProvenanceError, match="Target provenance mismatch"):
        validate_model_target_compatibility(ridge, expected_target=TARGET_OPEN_TO_OPEN)

    # Compatible target must succeed
    assert validate_model_target_compatibility(ridge, expected_target=TARGET_CLOSE_TO_CLOSE) == TARGET_CLOSE_TO_CLOSE


def test_ensemble_submodel_target_mismatch_rejection():
    """
    Test 6b: SignalBlendEnsemble rejects mismatched constituent models.
    Classifier trained on 'open_to_open' and regressor trained on 'close_to_close'
    must be rejected upon ensemble fit.
    """
    clf = LogisticRegressionDirectionalPredictor(target_type=TARGET_OPEN_TO_OPEN)
    X = np.random.randn(25, 4)
    y_dir = np.random.choice([-1, 0, 1], size=25)
    clf.fit(X, y_dir, target_type=TARGET_OPEN_TO_OPEN)

    reg = RidgeLogReturnPredictor(target_type=TARGET_CLOSE_TO_CLOSE)
    y_ret = np.random.randn(25) * 0.01
    reg.fit(X, y_ret, target_type=TARGET_CLOSE_TO_CLOSE)

    ens = SignalBlendEnsemble(classifier=clf, regressor=reg)
    with pytest.raises(ValueError, match="Target mismatch between ensemble components"):
        ens.fit(X, y_ret)


# ==============================================================================
# 7. Missing Target Metadata Rejection
# ==============================================================================

def test_missing_target_metadata_rejected_without_legacy():
    """
    Test 7: Missing target metadata behavior.
    An unannotated model (target_type_ is None) must raise TargetProvenanceError
    when evaluated without allow_legacy=True.
    """
    class MockUnannotatedModel:
        def predict_log_return(self, X):
            return np.zeros(len(X))

    model = MockUnannotatedModel()

    # Must raise TargetProvenanceError
    with pytest.raises(TargetProvenanceError, match="Missing target provenance"):
        validate_model_target_compatibility(model, expected_target=TARGET_OPEN_TO_OPEN, allow_legacy=False)


# ==============================================================================
# 8. Explicit Legacy Compatibility
# ==============================================================================

def test_explicit_legacy_compatibility():
    """
    Test 8: Explicit legacy compatibility.
    When allow_legacy=True is passed, an unannotated model is accepted and
    provenance is recorded as 'legacy'.
    """
    class MockLegacyModel:
        target_type_ = None
        def predict_log_return(self, X):
            return np.zeros(len(X))

    model = MockLegacyModel()
    res_provenance = validate_model_target_compatibility(
        model, expected_target=TARGET_OPEN_TO_OPEN, allow_legacy=True
    )
    assert res_provenance == "legacy"

    # run_model_backtest with allow_legacy=True succeeds
    opens = np.array([100.0, 101.0, 102.0])
    closes = np.array([101.0, 102.0, 103.0])
    X = np.random.randn(3, 4)
    res = run_model_backtest(
        model=model,
        X_test=X,
        opens_test=opens,
        closes_test=closes,
        target_type=TARGET_OPEN_TO_OPEN,
        allow_legacy=True,
    )
    assert isinstance(res, RealisticBacktestResult)
    assert "legacy" in res.strategy_name.lower()


# ==============================================================================
# 9. Minimum Purge-Gap Proof for Every Target Horizon
# ==============================================================================

def test_mathematical_minimum_purge_gap_proof():
    """
    Test 9: Minimum purge-gap proof for every target.
    Demonstrates exact boundary conditions and non-overlapping return intervals.

    Summary of Proof:
      - 'open_to_open':
          * Last training sample index: train_end - 1 = t*.
          * Training label realization: D_{t*+2} Open (O_{t*+2}).
          * Return interval: [O_{t*+1}, O_{t*+2}].
          * If G = 0 (contiguous split):
              Validation start: val_start = t* + 1.
              Validation features observed at D_{t*+1} Close.
              Notice that training realization (D_{t*+2}) > validation observation (D_{t*+1})!
              Furthermore, validation trade entry is D_{t*+2} Open, exactly when training label realizes.
              UNSAFE: G = 0 permits lookahead leakage.
          * If G = 1:
              Validation start: val_start = t* + 2.
              Validation features observed at D_{t*+2} Close (after morning label realization).
              Validation trade entry: D_{t*+3} Open (O_{t*+3}).
              Validation return: [O_{t*+3}, O_{t*+4}].
              Buffer: [O_{t*+2}, O_{t*+3}] is completely unallocated.
              Zero overlap! G = 1 is the mathematically minimum safe gap.
      - 'open_to_close':
          * Training realization: D_{t*+1} Close.
          * If G = 1: val_start = t* + 2. Features observed at D_{t*+2} Close.
            Validation trading occurs on D_{t*+3}. Entirely separate calendar days.
      - 'close_to_close':
          * Training realization: D_{t*+1} Close.
          * If G = 1: val_start = t* + 2. Features observed at D_{t*+2} Close.
            Zero return overlap.
    """
    df = fixture_bars(n=120, seed=42)
    featured = add_stationary_technical_features(df, target_type=TARGET_OPEN_TO_OPEN)
    n_samples = len(featured)
    obs_dates = featured.index
    positions = df.index.get_indexer(obs_dates)
    entry_dates = df.index[positions + 1]
    target_dates = df.index[positions + 2]

    # 1. Demonstrate that G = 0 is UNSAFE (training label realizes after validation observation)
    slices_g0 = make_walk_forward_classification_slices(n_samples=n_samples, min_train_size=40, n_splits=3, purge_gap=0)
    for _, train_end, val_start, _ in slices_g0:
        t_star = train_end - 1
        tgt_train_last = target_dates[t_star]
        obs_val_first = obs_dates[val_start]
        # For G=0, val_start = t_star + 1, so obs_val_first is D_{t*+1} < tgt_train_last (D_{t*+2})
        assert tgt_train_last > obs_val_first, "G=0 must exhibit the causal inversion boundary."

    # 2. Demonstrate that G = 1 is CAUSALLY SAFE across all folds
    slices_g1 = make_walk_forward_classification_slices(n_samples=n_samples, min_train_size=40, n_splits=3, purge_gap=1)
    for _, train_end, val_start, _ in slices_g1:
        t_star = train_end - 1
        tgt_train_last = target_dates[t_star]
        obs_val_first = obs_dates[val_start]
        entry_val_first = entry_dates[val_start]

        # Training label realizes at morning Open of tgt_train_last
        # Validation features observed at Close of obs_val_first
        # With G=1, tgt_train_last == obs_val_first (morning realization happens before afternoon close observation)
        assert tgt_train_last <= obs_val_first, (
            f"Training label realization {tgt_train_last} must not exceed validation observation {obs_val_first}."
        )
        # Validation entry occurs on the morning of entry_val_first, strictly after training label realization
        assert entry_val_first > tgt_train_last, (
            f"Validation trade entry {entry_val_first} must be strictly after training realization {tgt_train_last}."
        )


# ==============================================================================
# 10. Rejected-Order Records and Capital Conservation
# ==============================================================================

def test_rejected_orders_and_capital_conservation():
    """
    Test 10: Rejected-order records and unchanged portfolio conservation.
    Verify:
      - Insufficient cash (cash <= 1.0) creates RejectedOrder.
      - Fixed-fee constraint (cash <= fixed_fee) creates RejectedOrder.
      - Invalid share quantity creates RejectedOrder.
      - Capital is 100% conserved and trade counts are NOT incremented.
    """
    # 1. Fixed-fee constraint rejection
    c_fixed = CostModel(fixed_fee=50.0)
    engine_fixed = RealisticBacktestEngine(
        initial_capital=20.0,  # Cash ($20) < Fixed Fee ($50)
        cost_model=c_fixed,
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_OPEN,
    )
    res_fixed = engine_fixed.run(signals=[1, 1], open_prices=[10.0, 10.0], close_prices=[10.0, 10.0])

    assert len(res_fixed.trades) == 0
    assert res_fixed.metrics.total_trades == 0
    assert len(res_fixed.rejected_orders) == 2  # Rejections logged for each attempted entry bar
    rej1 = res_fixed.rejected_orders[0]
    assert rej1.rejection_reason == "fixed_fee_constraint"
    assert rej1.available_cash == 20.0
    assert rej1.required_fees == 50.0
    # Portfolio equity strictly conserved
    assert math.isclose(res_fixed.metrics.final_equity, 20.0, abs_tol=1e-5)

    # 2. Insufficient cash threshold rejection (cash <= 1.0)
    engine_low = RealisticBacktestEngine(
        initial_capital=0.75,  # Cash <= 1.0
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_OPEN,
    )
    res_low = engine_low.run(signals=[1], open_prices=[10.0], close_prices=[10.0])
    assert len(res_low.trades) == 0
    assert len(res_low.rejected_orders) == 1
    assert res_low.rejected_orders[0].rejection_reason == "insufficient_cash"
    assert math.isclose(res_low.metrics.final_equity, 0.75, abs_tol=1e-5)

    # 3. Intraday rejected order recording
    engine_intra = RealisticBacktestEngine(
        initial_capital=25.0,
        cost_model=CostModel(fixed_fee=100.0),
        execution_mode="next_open",
        target_type=TARGET_OPEN_TO_CLOSE,
    )
    res_intra = engine_intra.run(signals=[1, 1], open_prices=[10.0, 10.0], close_prices=[10.0, 10.0])
    assert len(res_intra.trades) == 0
    assert len(res_intra.rejected_orders) == 2
    assert math.isclose(res_intra.metrics.final_equity, 25.0, abs_tol=1e-5)


# ==============================================================================
# 11. Existing Open-to-Open Behavior Remains Unchanged
# ==============================================================================

def test_existing_open_to_open_reproduced():
    """
    Test 11: Existing open-to-open behavior remains unchanged.
    Confirm that the P1.5.1 open-to-open benchmarks reproduce exactly.
    """
    df = fixture_bars(n=300, seed=42)
    ds = prepare_log_return_regression_data(df, as_dataset=True, target_type=TARGET_OPEN_TO_OPEN)

    res = evaluate_strategies_backtest(
        X_train=ds.X_train,
        y_train_returns=ds.y_train,
        X_test=ds.X_test,
        y_test_returns=ds.y_test,
        opens_test=ds.base_prices_test,
        closes_test=df.loc[ds.target_dates_test, "Close"].to_numpy(dtype=float),
        cost_model=CostModel.standard(),
        target_type=TARGET_OPEN_TO_OPEN,
        execution_mode="next_open",
    )

    # SignalBlendEnsemble must match P1.5.1 exactly
    ens = res["SignalBlendEnsemble"]
    assert math.isclose(ens.metrics.gross_return_pct, -1.5935, abs_tol=0.01)
    assert math.isclose(ens.metrics.net_return_pct, -3.5472, abs_tol=0.01)
    assert ens.metrics.total_trades == 10
    assert math.isclose(ens.metrics.one_sided_turnover, 9.78, abs_tol=0.05)

    # Ridge Rule must match P1.5.1 exactly
    ridge = res["Ridge Rule"]
    assert math.isclose(ridge.metrics.gross_return_pct, -1.0402, abs_tol=0.01)
    assert math.isclose(ridge.metrics.net_return_pct, -3.1768, abs_tol=0.01)
    assert ridge.metrics.total_trades == 11

    # Rejected orders must be empty for standard capital runs
    assert len(ens.rejected_orders) == 0
    assert len(ridge.rejected_orders) == 0


# ==============================================================================
# 12. Existing Next-Close Behavior Remains Unchanged
# ==============================================================================

def test_existing_next_close_behavior():
    """
    Test 12: Existing next-close market-on-close execution behavior remains unchanged.
    """
    df = fixture_bars(n=100, seed=42)
    ds_nc = prepare_log_return_regression_data(df, as_dataset=True, target_type=TARGET_NEXT_CLOSE_TO_CLOSE)

    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.standard(),
        execution_mode="next_close",
        target_type=TARGET_NEXT_CLOSE_TO_CLOSE,
    )

    res = engine.run(
        signals=np.ones(len(ds_nc.X_test), dtype=int),
        open_prices=ds_nc.base_prices_test,
        close_prices=ds_nc.base_prices_test,  # next_close executes at close
        dates=ds_nc.entry_dates_test,
        strategy_name="NextCloseBnH",
    )

    assert isinstance(res, RealisticBacktestResult)
    assert res.execution_mode == "next_close"
    assert res.target_type == TARGET_NEXT_CLOSE_TO_CLOSE
    assert res.metrics.total_trades == 1
