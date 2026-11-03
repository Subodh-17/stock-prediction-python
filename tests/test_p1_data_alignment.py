"""
tests/test_p1_data_alignment.py
--------------------------------
Dedicated verification suite for Phase P1.1:
  - Stationary log-return target calculation and mathematical properties.
  - Precise observation-date vs target-realization-date alignment.
  - Price reconstruction utility and numerical boundary handling.
  - Purged temporal split integration with metadata preservation.

All numerical tests use hand-calculated expected values.
"""

import math
import numpy as np
import pandas as pd
import pytest

import data_loader
from data_loader import (
    compute_log_returns,
    reconstruct_price_from_log_return,
    compute_log_return_targets,
    add_stationary_technical_features,
    prepare_log_return_regression_data,
    prepare_log_return_dataset,
    LogReturnDataset,
    build_latest_stationary_feature_row,
    purged_train_val_split_with_metadata,
    STATIONARY_LR_FEATURE_COLUMNS,
    InsufficientDataError,
)
from tests.v17_helpers import fixture_bars


# ==============================================================================
# 1. Log-Return Calculations (Section 2)
# ==============================================================================

def test_log_returns_positive_price_movement_hand_calculated():
    """
    P_0 = 100.0, P_1 = 105.0 (+5.0% price increase)
    r = ln(105.0 / 100.0) = ln(1.05) = 0.04879016416943205...
    """
    prices = np.array([100.0, 105.0], dtype=float)
    returns = compute_log_returns(prices)
    expected = math.log(1.05)
    assert len(returns) == 1
    assert pytest.approx(expected, abs=1e-12) == returns[0]
    assert returns[0] > 0.0


def test_log_returns_negative_price_movement_hand_calculated():
    """
    P_0 = 100.0, P_1 = 95.0 (-5.0% price decrease)
    r = ln(95.0 / 100.0) = ln(0.95) = -0.05129329438755058...
    """
    prices = np.array([100.0, 95.0], dtype=float)
    returns = compute_log_returns(prices)
    expected = math.log(0.95)
    assert len(returns) == 1
    assert pytest.approx(expected, abs=1e-12) == returns[0]
    assert returns[0] < 0.0


def test_log_returns_zero_return():
    """
    P_0 = 100.0, P_1 = 100.0 (unchanged)
    r = ln(1.0) = 0.0
    """
    prices = np.array([100.0, 100.0], dtype=float)
    returns = compute_log_returns(prices)
    assert len(returns) == 1
    assert returns[0] == 0.0


def test_log_returns_multi_period_sequence_additivity():
    """
    Log returns are time-additive:
    r_{0->2} = ln(P_2 / P_0) == ln(P_1 / P_0) + ln(P_2 / P_1)
    """
    prices = np.array([100.0, 110.0, 121.0, 115.0], dtype=float)
    returns = compute_log_returns(prices)
    assert len(returns) == 3

    cumulative_log_ret = np.sum(returns)
    direct_total_log_ret = math.log(115.0 / 100.0)
    assert pytest.approx(direct_total_log_ret, abs=1e-12) == cumulative_log_ret


def test_log_returns_rejects_zero_or_negative_prices():
    """Zero and negative prices violate logarithmic domain (must raise ValueError)."""
    with pytest.raises(ValueError, match="zero or negative"):
        compute_log_returns(np.array([100.0, 0.0, 105.0]))

    with pytest.raises(ValueError, match="zero or negative"):
        compute_log_returns(np.array([100.0, -10.0, 105.0]))

    with pytest.raises(ValueError, match="zero or negative"):
        compute_log_returns(np.array([0.0, 100.0]))


def test_log_returns_rejects_non_finite_values():
    """NaN and Inf must be rejected without silent interpolation."""
    with pytest.raises(ValueError, match="non-finite"):
        compute_log_returns(np.array([100.0, np.nan, 105.0]))

    with pytest.raises(ValueError, match="non-finite"):
        compute_log_returns(np.array([100.0, np.inf, 105.0]))

    with pytest.raises(ValueError, match="non-finite"):
        compute_log_returns(np.array([100.0, -np.inf, 105.0]))


def test_log_returns_rejects_insufficient_length():
    """At least 2 price observations are required."""
    with pytest.raises(ValueError, match="at least 2 observations"):
        compute_log_returns(np.array([100.0]))

    with pytest.raises(ValueError, match="at least 2 observations"):
        compute_log_returns(np.array([]))


def test_log_returns_numerical_precision_roundtrip():
    """Precision test: exp(compute_log_returns(P)) * P[:-1] == P[1:]."""
    rng = np.random.default_rng(42)
    prices = 100.0 + np.cumsum(rng.normal(0, 1, 1000).clip(-2.0, 2.0))
    prices = np.maximum(prices, 10.0)  # ensure strictly positive
    returns = compute_log_returns(prices)
    reconstructed = prices[:-1] * np.exp(returns)
    np.testing.assert_allclose(reconstructed, prices[1:], rtol=1e-14, atol=1e-14)


# ==============================================================================
# 2. Price Reconstruction Utility (Section 4)
# ==============================================================================

def test_price_reconstruction_positive_return_hand_calculated():
    base_price = 100.0
    pred_return = math.log(1.05)  # 0.048790164...
    reconstructed = reconstruct_price_from_log_return(base_price, pred_return)
    assert pytest.approx(105.0, abs=1e-12) == reconstructed


def test_price_reconstruction_negative_return_hand_calculated():
    base_price = 100.0
    pred_return = math.log(0.95)  # -0.05129329...
    reconstructed = reconstruct_price_from_log_return(base_price, pred_return)
    assert pytest.approx(95.0, abs=1e-12) == reconstructed


def test_price_reconstruction_zero_return():
    base_price = 150.25
    reconstructed = reconstruct_price_from_log_return(base_price, 0.0)
    assert pytest.approx(150.25, abs=1e-12) == reconstructed


def test_price_reconstruction_vectorized_support():
    base_prices = np.array([100.0, 200.0, 50.0])
    pred_returns = np.array([math.log(1.10), math.log(0.90), 0.0])
    reconstructed = reconstruct_price_from_log_return(base_prices, pred_returns)
    expected = np.array([110.0, 180.0, 50.0])
    np.testing.assert_allclose(reconstructed, expected, rtol=1e-12)


def test_price_reconstruction_rejects_invalid_base_prices():
    with pytest.raises(ValueError, match="strictly positive"):
        reconstruct_price_from_log_return(0.0, 0.05)

    with pytest.raises(ValueError, match="strictly positive"):
        reconstruct_price_from_log_return(-100.0, 0.05)

    with pytest.raises(ValueError, match="finite"):
        reconstruct_price_from_log_return(np.nan, 0.05)

    with pytest.raises(ValueError, match="finite"):
        reconstruct_price_from_log_return(np.inf, 0.05)


def test_price_reconstruction_rejects_non_finite_returns():
    with pytest.raises(ValueError, match="finite"):
        reconstruct_price_from_log_return(100.0, np.nan)

    with pytest.raises(ValueError, match="finite"):
        reconstruct_price_from_log_return(100.0, np.inf)


def test_price_reconstruction_overflow_handling():
    """Extremely large predicted return (> 700) must raise OverflowError rather than inf."""
    with pytest.raises(OverflowError, match="numerical overflow"):
        reconstruct_price_from_log_return(100.0, 750.0)


def test_price_reconstruction_extreme_underflow_handling():
    """Extremely negative return (< -700) should safely underflow to 0.0."""
    result = reconstruct_price_from_log_return(100.0, -750.0)
    assert result == 0.0


# ==============================================================================
# 3. Target and Feature Alignment (Section 3)
# ==============================================================================

def test_compute_log_return_targets_strict_alignment():
    """
    At observation index t:
      - base_prices[t] == df['Close'].iloc[t]
      - observation date == df.index[t]
      - target_dates[t] == df.index[t+1]
      - targets[t] == ln(Close[t+1] / Close[t])
    """
    dates = pd.bdate_range("2026-01-01", periods=5)
    df = pd.DataFrame(
        {"Close": [100.0, 102.0, 101.0, 105.0, 104.0]},
        index=dates,
    )
    targets, target_dates, base_prices = compute_log_return_targets(df)

    assert len(targets) == len(df) - 1 == 4
    assert len(target_dates) == 4
    assert len(base_prices) == 4

    # Observation 0: date 2026-01-01, Close 100.0 -> realized at 2026-01-02, Close 102.0
    assert targets.index[0] == dates[0]
    assert target_dates[0] == dates[1]
    assert base_prices.iloc[0] == 100.0
    assert pytest.approx(math.log(102.0 / 100.0), abs=1e-12) == targets.iloc[0]

    # Observation 3: date 2026-01-06, Close 105.0 -> realized at 2026-01-07, Close 104.0
    assert targets.index[3] == dates[3]
    assert target_dates[3] == dates[4]
    assert base_prices.iloc[3] == 105.0
    assert pytest.approx(math.log(104.0 / 105.0), abs=1e-12) == targets.iloc[3]


def test_compute_log_return_targets_validation_checks():
    # 1. Unsorted index
    df_unsorted = pd.DataFrame(
        {"Close": [100.0, 102.0]},
        index=pd.to_datetime(["2026-01-05", "2026-01-01"]),
    )
    with pytest.raises(ValueError, match="monotonic increasing"):
        compute_log_return_targets(df_unsorted)

    # 2. Duplicate timestamps
    df_dupes = pd.DataFrame(
        {"Close": [100.0, 102.0]},
        index=pd.to_datetime(["2026-01-01", "2026-01-01"]),
    )
    with pytest.raises(ValueError, match="duplicate"):
        compute_log_return_targets(df_dupes)

    # 3. Non-positive prices
    df_neg = pd.DataFrame(
        {"Close": [100.0, -10.0]},
        index=pd.bdate_range("2026-01-01", periods=2),
    )
    with pytest.raises(ValueError, match="non-positive"):
        compute_log_return_targets(df_neg)


def test_stationary_features_contain_no_look_ahead_leakage():
    """
    Features at observation date t must be invariant to shocks occurring strictly at t+1 or later.
    """
    df = fixture_bars(n=100, seed=42)
    feat_orig = add_stationary_technical_features(df)

    # Corrupt future prices starting at row 50
    t_shock = df.index[50]
    df_shocked = df.copy()
    df_shocked.loc[df_shocked.index >= t_shock, "Close"] *= 5.0
    df_shocked.loc[df_shocked.index >= t_shock, "High"] *= 5.0
    df_shocked.loc[df_shocked.index >= t_shock, "Low"] *= 5.0
    feat_shocked = add_stationary_technical_features(df_shocked)

    # Before t_shock, all feature values MUST be identical bit-for-bit
    pre_shock_dates = [d for d in feat_orig.index if d < t_shock]
    for col in STATIONARY_LR_FEATURE_COLUMNS:
        np.testing.assert_allclose(
            feat_orig.loc[pre_shock_dates, col].to_numpy(),
            feat_shocked.loc[pre_shock_dates, col].to_numpy(),
            err_msg=f"Feature {col} leaked future price information before {t_shock}!",
        )


def test_prepare_log_return_regression_data_alignment_invariants():
    """Verify all dimensions, target dates, and sample lengths match exactly."""
    df = fixture_bars(n=200, seed=123)
    (
        X_train,
        X_test,
        y_train,
        y_test,
        feature_cols,
        feature_dates_test,
        target_dates_test,
        base_prices_test,
    ) = prepare_log_return_regression_data(df, split_ratio=0.8)

    assert feature_cols == STATIONARY_LR_FEATURE_COLUMNS
    assert len(X_train) == len(y_train)
    assert len(X_test) == len(y_test) == len(feature_dates_test) == len(target_dates_test) == len(base_prices_test)
    assert len(X_test) > 10

    # Target realization dates must be strictly after feature observation dates
    assert np.all(target_dates_test > feature_dates_test)

    # Base price must match raw Close of the observation date
    for i in range(len(feature_dates_test)):
        obs_d = feature_dates_test[i]
        expected_base = float(df.loc[obs_d, "Close"])
        assert pytest.approx(expected_base, abs=1e-6) == base_prices_test[i]

    # Reconstructed price must match raw Close of the target realization date
    reconstructed_test = base_prices_test * np.exp(y_test)
    for i in range(len(target_dates_test)):
        tgt_d = target_dates_test[i]
        expected_actual = float(df.loc[tgt_d, "Close"])
        assert pytest.approx(expected_actual, abs=1e-6) == reconstructed_test[i]


def test_build_latest_stationary_feature_row_consistency():
    """Verify that latest feature row corresponds to the last bar and enables tomorrow prediction."""
    df = fixture_bars(n=100, seed=777)
    features_1d, latest_close, latest_date = build_latest_stationary_feature_row(df)

    assert len(features_1d) == len(STATIONARY_LR_FEATURE_COLUMNS)
    assert np.all(np.isfinite(features_1d))
    assert latest_date == df.index[-1]
    assert pytest.approx(float(df["Close"].iloc[-1]), abs=1e-6) == latest_close

    # Shocking yesterday's close MUST affect today's feature row
    # Testing that the latest day is properly dynamic
    df_shock = df.copy()
    df_shock.loc[df_shock.index[-1], "Close"] *= 1.10
    features_shock, close_shock, date_shock = build_latest_stationary_feature_row(df_shock)
    assert close_shock == pytest.approx(latest_close * 1.10)
    assert not np.array_equal(features_1d, features_shock)


# ==============================================================================
# 4. Purged Temporal Split Integration (Section 6)
# ==============================================================================

def test_purged_split_with_metadata_boundary_guarantee():
    """
    Verify that purged_train_val_split_with_metadata slices metadata correctly
    and preserves the purged lookback gap:
      max(train_target_time_index) < min(val_feature_start_time_index)
    """
    n_samples = 100
    lookback = 10
    X = np.arange(n_samples * lookback).reshape(n_samples, lookback, 1)
    y = np.arange(n_samples, dtype=float)

    dates = pd.bdate_range("2026-01-01", periods=n_samples)
    metadata = {
        "feature_dates": dates,
        "sample_ids": np.arange(n_samples),
    }

    (
        X_tr,
        y_tr,
        X_val,
        y_val,
        n_purged,
        meta_tr,
        meta_val,
    ) = purged_train_val_split_with_metadata(
        X, y, lookback=lookback, val_ratio=0.2, min_train_samples=10, metadata=metadata
    )

    # 20% of 100 = 20 val samples. Purge gap = 10. Train = 100 - 20 - 10 = 70.
    assert len(X_val) == 20
    assert len(X_tr) == 70
    assert n_purged == 10

    # Check metadata lengths match
    assert len(meta_tr["feature_dates"]) == 70
    assert len(meta_val["feature_dates"]) == 20
    assert len(meta_tr["sample_ids"]) == 70
    assert len(meta_val["sample_ids"]) == 20

    # Check temporal separation: gap between train_end and val_start
    train_max_id = meta_tr["sample_ids"][-1]
    val_min_id = meta_val["sample_ids"][0]
    assert train_max_id == 69
    assert val_min_id == 80
    assert val_min_id - train_max_id == 11  # exactly 10 purged items (indices 70..79)

    # Ensure train dates are strictly before val dates
    assert meta_tr["feature_dates"][-1] < meta_val["feature_dates"][0]


def test_purged_split_with_metadata_length_mismatch_raises():
    """Metadata with mismatched length must be rejected."""
    X = np.ones((50, 5, 1))
    y = np.ones(50)
    meta_bad = {"dates": np.ones(49)}  # 49 != 50
    with pytest.raises(ValueError, match="Metadata 'dates' has length 49, expected 50"):
        purged_train_val_split_with_metadata(X, y, lookback=5, metadata=meta_bad)


# ==============================================================================
# 5. Remediation Suite (Phase P1.1.1): OHLC Integrity, Feature Formulas & Dataclass
# ==============================================================================

def test_exact_feature_names_and_formulas():
    """Verify that exact feature column names and calculations match specifications."""
    expected_cols = [
        "Log_Return_1d",
        "Lag_Log_Return_1",
        "Lag_Log_Return_2",
        "Lag_Log_Return_3",
        "Rolling_Vol_5",
        "Rolling_Vol_10",
        "MA_Ratio_5",
        "MA_Ratio_10",
        "HL_Range_Ratio",
        "Volume_Log_Ratio",
    ]
    assert STATIONARY_LR_FEATURE_COLUMNS == expected_cols

    # Hand-crafted test DataFrame of 16 bars
    dates = pd.bdate_range("2026-01-01", periods=16)
    close_vals = [100.0 + i * 2.0 for i in range(16)]  # 100, 102, 104, ... 130
    high_vals = [c + 3.0 for c in close_vals]
    low_vals = [c - 2.0 for c in close_vals]
    vol_vals = [1000.0 * (1.0 + (i % 3) * 0.1) for i in range(16)]

    df = pd.DataFrame(
        {"Open": close_vals, "High": high_vals, "Low": low_vals, "Close": close_vals, "Volume": vol_vals},
        index=dates,
    )
    featured = add_stationary_technical_features(df)

    # All columns present
    for col in expected_cols:
        assert col in featured.columns

    # Test row index 12 (bar 12: Close=124.0, Close_prev=122.0)
    row_12 = featured.loc[dates[12]]
    expected_log_ret_1d = math.log(124.0 / 122.0)
    assert pytest.approx(expected_log_ret_1d, abs=1e-12) == row_12["Log_Return_1d"]

    # Lag_Log_Return_1 at bar 12 is Log_Return_1d at bar 11: ln(122/120)
    expected_lag_1 = math.log(122.0 / 120.0)
    assert pytest.approx(expected_lag_1, abs=1e-12) == row_12["Lag_Log_Return_1"]

    # MA_Ratio_5 at bar 12: Close_12 / SMA_5 - 1.0
    sma_5_expected = (116.0 + 118.0 + 120.0 + 122.0 + 124.0) / 5.0
    assert pytest.approx(124.0 / sma_5_expected - 1.0, abs=1e-12) == row_12["MA_Ratio_5"]

    # HL_Range_Ratio at bar 12: (High - Low) / Close = (127 - 122) / 124 = 5.0 / 124.0
    assert pytest.approx(5.0 / 124.0, abs=1e-12) == row_12["HL_Range_Ratio"]

    # Volume_Log_Ratio at bar 12
    v_window = [vol_vals[k] + 1.0 for k in range(3, 13)]
    sma_v_expected = sum(v_window) / 10.0
    expected_vol_ratio = math.log((vol_vals[12] + 1.0) / sma_v_expected)
    assert pytest.approx(expected_vol_ratio, abs=1e-12) == row_12["Volume_Log_Ratio"]


def test_log_return_dataset_dataclass_and_tuple_conversions():
    """Verify both canonical tuple interface and typed LogReturnDataset interface."""
    df = fixture_bars(n=100, seed=42)

    # 1. Default call returns 8-tuple
    tup = prepare_log_return_regression_data(df, split_ratio=0.8)
    assert isinstance(tup, tuple)
    assert len(tup) == 8

    # 2. as_dataset=True returns LogReturnDataset
    ds = prepare_log_return_regression_data(df, split_ratio=0.8, as_dataset=True)
    assert isinstance(ds, LogReturnDataset)
    assert np.array_equal(ds.X_train, tup[0])
    assert np.array_equal(ds.X_test, tup[1])
    assert np.array_equal(ds.y_train, tup[2])
    assert np.array_equal(ds.y_test, tup[3])
    assert ds.feature_names == tup[4]
    assert ds.feature_dates_test.equals(tup[5])
    assert ds.target_dates_test.equals(tup[6])
    assert np.array_equal(ds.base_prices_test, tup[7])

    # 3. Convenience function prepare_log_return_dataset
    ds_convenience = prepare_log_return_dataset(df, split_ratio=0.8)
    assert isinstance(ds_convenience, LogReturnDataset)
    assert np.array_equal(ds_convenience.X_train, ds.X_train)

    # 4. to_tuple conversion
    tup_from_ds = ds.to_tuple()
    assert len(tup_from_ds) == 8
    assert np.array_equal(tup_from_ds[0], tup[0])

    # 5. from_tuple construction
    ds_from_tup = LogReturnDataset.from_tuple(tup)
    assert np.array_equal(ds_from_tup.X_train, ds.X_train)


def test_add_stationary_technical_features_rejects_high_below_low():
    """Validation must strictly reject High < Low."""
    df = fixture_bars(n=30, seed=10)
    # Corrupt bar at index 15 with High < Low
    df.loc[df.index[15], "High"] = 50.0
    df.loc[df.index[15], "Low"] = 60.0

    with pytest.raises(ValueError, match="High price must be greater than or equal to Low price"):
        add_stationary_technical_features(df)


def test_add_stationary_technical_features_accepts_equal_high_low():
    """Bars with High == Low (e.g. limit-locked or zero-spread bar) must be accepted cleanly."""
    df = fixture_bars(n=30, seed=11)
    # Set bar 15 to flat candle High == Low == Close
    flat_px = float(df.loc[df.index[15], "Close"])
    df.loc[df.index[15], "High"] = flat_px
    df.loc[df.index[15], "Low"] = flat_px

    featured = add_stationary_technical_features(df)
    assert len(featured) > 0
    # On flat bar, HL_Range_Ratio is exactly 0.0
    assert featured.loc[df.index[15], "HL_Range_Ratio"] == 0.0


def test_add_stationary_technical_features_rejects_missing_required_price_columns():
    """Missing High, Low, or Close must raise ValueError."""
    df = fixture_bars(n=30, seed=12)
    df_no_high = df.drop(columns=["High"])
    with pytest.raises(ValueError, match="Missing required price column: 'High'"):
        add_stationary_technical_features(df_no_high)

    df_no_low = df.drop(columns=["Low"])
    with pytest.raises(ValueError, match="Missing required price column: 'Low'"):
        add_stationary_technical_features(df_no_low)

    df_no_close = df.drop(columns=["Close"])
    with pytest.raises(ValueError, match="Missing required price column: 'Close'"):
        add_stationary_technical_features(df_no_close)


def test_add_stationary_technical_features_rejects_non_finite_ohlcv():
    """NaN or Inf in OHLCV must be rejected with ValueError."""
    df = fixture_bars(n=30, seed=13)
    df_nan_high = df.copy()
    df_nan_high.loc[df_nan_high.index[10], "High"] = np.nan
    with pytest.raises(ValueError, match="non-finite values"):
        add_stationary_technical_features(df_nan_high)

    df_inf_low = df.copy()
    df_inf_low.loc[df_inf_low.index[10], "Low"] = np.inf
    with pytest.raises(ValueError, match="non-finite values"):
        add_stationary_technical_features(df_inf_low)


def test_add_stationary_technical_features_rejects_negative_volume():
    """Negative volume must raise ValueError."""
    df = fixture_bars(n=30, seed=14)
    df.loc[df.index[10], "Volume"] = -500.0
    with pytest.raises(ValueError, match="Volume must be non-negative"):
        add_stationary_technical_features(df)


def test_build_latest_stationary_feature_row_validates_ohlc_integrity():
    """build_latest_stationary_feature_row must also enforce OHLC integrity guards."""
    df = fixture_bars(n=30, seed=15)
    # Corrupt latest bar with High < Low
    df.loc[df.index[-1], "High"] = 80.0
    df.loc[df.index[-1], "Low"] = 90.0

    with pytest.raises(ValueError, match="High price must be greater than or equal to Low price"):
        build_latest_stationary_feature_row(df)

    # Valid flat candle High == Low on latest day must succeed
    df_flat = fixture_bars(n=30, seed=16)
    latest_px = float(df_flat["Close"].iloc[-1])
    df_flat.loc[df_flat.index[-1], "High"] = latest_px
    df_flat.loc[df_flat.index[-1], "Low"] = latest_px
    features, close_px, dt = build_latest_stationary_feature_row(df_flat)
    assert close_px == latest_px
    # HL_Range_Ratio is the 9th feature (index 8) in STATIONARY_LR_FEATURE_COLUMNS
    hl_idx = STATIONARY_LR_FEATURE_COLUMNS.index("HL_Range_Ratio")
    assert features[hl_idx] == 0.0

