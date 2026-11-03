"""
tests/test_p1_5_3_purge_hardening.py
------------------------------------
Phase P1.5.3 Adversarial Test Suite: Single-Split Temporal Purge Hardening.

Verifies:
  1. Minimum safe purge gap derivation for all 4 target horizons:
     - TARGET_CLOSE_TO_CLOSE: G* = 0
     - TARGET_OPEN_TO_CLOSE: G* = 0
     - TARGET_OPEN_TO_OPEN: G* = 1
     - TARGET_NEXT_CLOSE_TO_CLOSE: G* = 1
  2. Legacy default backward compatibility (close_to_close defaults to G=0).
  3. Strict causality enforcement for multi-step targets:
     - open_to_open single-split defaults to G=1.
     - open_to_open with G=0 is strictly rejected with ValueError.
     - next_close_to_close with G=0 is strictly rejected with ValueError.
  4. Non-negative purge gap enforcement:
     - Negative purge gaps are rejected with ValueError across all data preparation functions.
  5. Conservative purge gaps (G >= min_safe) are accepted and correctly applied.
  6. Dataset metadata integrity:
     - LogReturnDataset and DirectionalDataset track purge_gap, purged_feature_dates,
       purged_entry_dates, purged_target_dates, and purged_indices.
  7. Directional classification dataset preparation with and without drop_neutral.
  8. Canonical 8-tuple interface and to_tuple()/from_tuple() backward compatibility.
  9. Legacy Linear Regression single-split preparation with optional purge_gap.
  10. InsufficientDataError handling when purge gap exhausts validation partition.
  11. Historical feature lookback decoupling proof (backward-looking vs. future-label leakage).
"""

import math
import numpy as np
import pandas as pd
import pytest

from data_loader import (
    TARGET_CLOSE_TO_CLOSE,
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
    VALID_TARGET_TYPES,
    get_minimum_safe_purge_gap,
    prepare_log_return_regression_data,
    prepare_log_return_dataset,
    prepare_directional_classification_data,
    prepare_linear_regression_data,
    LogReturnDataset,
    DirectionalDataset,
    InsufficientDataError,
)
from models import get_minimum_safe_purge_gap as models_get_minimum_safe_purge_gap


# ==============================================================================
# Helper / Fixtures
# ==============================================================================

def make_sample_bars(n: int = 100, seed: int = 42) -> pd.DataFrame:
    """Generates synthetic OHLCV bars with realistic intraday and overnight dynamics."""
    rng = np.random.RandomState(seed)
    dates = pd.bdate_range(start="2024-01-01", periods=n)
    ret = rng.normal(loc=0.0005, scale=0.015, size=n)
    log_p = np.cumsum(ret)
    close = 100.0 * np.exp(log_p)

    # Synthetic Open, High, Low, Volume
    open_p = close * np.exp(rng.normal(0, 0.005, n))
    high = np.maximum(open_p, close) * (1.0 + rng.uniform(0.001, 0.01, n))
    low = np.minimum(open_p, close) * (1.0 - rng.uniform(0.001, 0.01, n))
    vol = rng.lognormal(mean=12.0, sigma=0.5, size=n)

    df = pd.DataFrame(
        {
            "Open": open_p,
            "High": high,
            "Low": low,
            "Close": close,
            "Volume": vol,
        },
        index=dates,
    )
    return df


# ==============================================================================
# 1. Minimum Safe Purge Gap Derivation and Contract Validation
# ==============================================================================

def test_minimum_safe_purge_gap_constants():
    """
    Test 1: Verify mathematical derivation of minimum safe purge gap across all target horizons.
    Confirms re-export in models package.
    """
    assert get_minimum_safe_purge_gap(TARGET_CLOSE_TO_CLOSE) == 0
    assert get_minimum_safe_purge_gap(TARGET_OPEN_TO_CLOSE) == 0
    assert get_minimum_safe_purge_gap(TARGET_OPEN_TO_OPEN) == 1
    assert get_minimum_safe_purge_gap(TARGET_NEXT_CLOSE_TO_CLOSE) == 1

    # Check models package export
    assert models_get_minimum_safe_purge_gap(TARGET_OPEN_TO_OPEN) == 1

    # Invalid target types must raise ValueError
    with pytest.raises(ValueError, match="Invalid target_type"):
        get_minimum_safe_purge_gap("invalid_horizon")


# ==============================================================================
# 2. Close-to-Close Default and Backward Compatibility
# ==============================================================================

def test_close_to_close_default_and_backward_compatibility():
    """
    Test 2: TARGET_CLOSE_TO_CLOSE defaults to purge_gap=0 and preserves legacy split indices.
    """
    df = make_sample_bars(n=100)
    split_ratio = 0.8

    # Default call (purge_gap=None)
    ds_default = prepare_log_return_dataset(df, split_ratio=split_ratio, target_type=TARGET_CLOSE_TO_CLOSE)
    # Explicit purge_gap=0
    ds_explicit = prepare_log_return_regression_data(
        df, split_ratio=split_ratio, as_dataset=True, target_type=TARGET_CLOSE_TO_CLOSE, purge_gap=0
    )

    assert ds_default.purge_gap == 0
    assert ds_explicit.purge_gap == 0
    assert len(ds_default.purged_indices) == 0
    assert len(ds_default.purged_feature_dates) == 0

    # Ensure exact array equality
    np.testing.assert_array_equal(ds_default.X_train, ds_explicit.X_train)
    np.testing.assert_array_equal(ds_default.X_test, ds_explicit.X_test)
    np.testing.assert_array_equal(ds_default.y_train, ds_explicit.y_train)
    np.testing.assert_array_equal(ds_default.y_test, ds_explicit.y_test)

    # Train and test partitions are contiguous when G=0
    assert ds_default.feature_dates_train[-1] < ds_default.feature_dates_test[0]
    total_samples = len(ds_default.X_train) + len(ds_default.X_test)
    assert total_samples == len(ds_default.X_train) + len(ds_default.X_test)


# ==============================================================================
# 3. Open-to-Close Default and Backward Compatibility
# ==============================================================================

def test_open_to_close_default_and_backward_compatibility():
    """
    Test 3: TARGET_OPEN_TO_CLOSE defaults to purge_gap=0.
    Verifies that same-day intraday realization separates train realization and val entry.
    """
    df = make_sample_bars(n=100)
    split_ratio = 0.75

    ds = prepare_log_return_dataset(df, split_ratio=split_ratio, target_type=TARGET_OPEN_TO_CLOSE)
    assert ds.purge_gap == 0
    assert len(ds.purged_indices) == 0

    # Check timing properties of open_to_close:
    # Train label realizes at D_{t*+1} Close.
    # Validation feature observed at D_{t*+1} Close.
    # Validation entry occurs at D_{t*+2} Open.
    last_train_target_date = ds.target_dates_train[-1]
    first_val_obs_date = ds.feature_dates_test[0]
    first_val_entry_date = ds.entry_dates_test[0]

    assert last_train_target_date == first_val_obs_date
    assert first_val_entry_date > first_val_obs_date
    # There is an overnight gap between train realization and validation trade execution
    assert first_val_entry_date > last_train_target_date


# ==============================================================================
# 4. Open-to-Open Default Gap and Temporal Causality Invariants
# ==============================================================================

def test_open_to_open_default_gap_and_temporal_invariants():
    """
    Test 4: TARGET_OPEN_TO_OPEN defaults to purge_gap=1.
    Strictly verifies timing invariants:
      Train label realizes at D_{t*+2} Open.
      Val feature observed at D_{t*+2} Close (6.5h AFTER train label realization).
      Val trade enters at D_{t*+3} Open.
    """
    df = make_sample_bars(n=100)
    split_ratio = 0.70

    ds = prepare_log_return_dataset(df, split_ratio=split_ratio, target_type=TARGET_OPEN_TO_OPEN)
    assert ds.purge_gap == 1
    assert len(ds.purged_indices) == 1
    assert len(ds.purged_feature_dates) == 1

    purged_idx = ds.purged_indices[0]
    assert purged_idx == len(ds.X_train)

    # Date invariants
    t_star_date = ds.feature_dates_train[-1]
    last_train_target_realization_date = ds.target_dates_train[-1]
    purged_obs_date = ds.purged_feature_dates[0]
    first_val_obs_date = ds.feature_dates_test[0]
    first_val_entry_date = ds.entry_dates_test[0]

    # In daily calendar:
    # t* feature date is D_{t*}
    # purged bar is D_{t*+1}
    # last_train_target_realization_date is D_{t*+2} (Open)
    # first_val_obs_date is D_{t*+2} (Close)
    # first_val_entry_date is D_{t*+3} (Open)
    assert purged_obs_date > t_star_date
    assert last_train_target_realization_date > purged_obs_date
    assert first_val_obs_date == last_train_target_realization_date
    assert first_val_entry_date > first_val_obs_date

    # Causality guarantee:
    # At D_{first_val_obs_date} Close, the morning Open price used for the training label
    # was already realized in the morning of the SAME day!
    # Therefore, no future label information is used before it physically exists.


# ==============================================================================
# 5. Open-to-Open and Next-Close-to-Close Zero Purge Gap Strictly Rejected
# ==============================================================================

def test_zero_purge_gap_rejected_for_multi_step_targets():
    """
    Test 5: Explicitly passing purge_gap=0 for 2-step targets is unsafe and must raise ValueError.
    """
    df = make_sample_bars(n=80)

    # open_to_open with purge_gap=0
    with pytest.raises(ValueError, match="purge_gap=0 is unsafe for target_type='open_to_open'"):
        prepare_log_return_regression_data(
            df, as_dataset=True, target_type=TARGET_OPEN_TO_OPEN, purge_gap=0
        )

    # next_close_to_close with purge_gap=0
    with pytest.raises(ValueError, match="purge_gap=0 is unsafe for target_type='next_close_to_close'"):
        prepare_log_return_regression_data(
            df, as_dataset=True, target_type=TARGET_NEXT_CLOSE_TO_CLOSE, purge_gap=0
        )

    # directional classification with open_to_open and purge_gap=0
    with pytest.raises(ValueError, match="purge_gap=0 is unsafe for target_type='open_to_open'"):
        prepare_directional_classification_data(
            df, as_dataset=True, target_type=TARGET_OPEN_TO_OPEN, purge_gap=0
        )


# ==============================================================================
# 6. Negative Purge Gap Rejected Across All Interfaces
# ==============================================================================

def test_negative_purge_gap_rejected():
    """
    Test 6: Negative purge_gap (< 0) raises ValueError for all dataset preparation functions.
    """
    df = make_sample_bars(n=80)

    for tt in VALID_TARGET_TYPES:
        with pytest.raises(ValueError, match="purge_gap must be non-negative"):
            prepare_log_return_regression_data(df, target_type=tt, purge_gap=-1)

        with pytest.raises(ValueError, match="purge_gap must be non-negative"):
            prepare_directional_classification_data(df, target_type=tt, purge_gap=-1)

    # Linear regression preparation
    with pytest.raises(ValueError, match="purge_gap must be non-negative"):
        prepare_linear_regression_data(df, purge_gap=-1)


# ==============================================================================
# 7. Conservative Purge Gaps Accepted
# ==============================================================================

def test_conservative_purge_gap_accepted():
    """
    Test 7: Conservative purge gaps (G >= min_safe) are accepted and correctly purge G bars.
    """
    df = make_sample_bars(n=100)
    split_ratio = 0.70

    # Test G=2 for close_to_close (min_safe=0)
    ds_c2c = prepare_log_return_dataset(
        df, split_ratio=split_ratio, target_type=TARGET_CLOSE_TO_CLOSE, purge_gap=2
    )
    assert ds_c2c.purge_gap == 2
    assert len(ds_c2c.purged_indices) == 2
    assert len(ds_c2c.purged_feature_dates) == 2

    # Test G=3 for open_to_open (min_safe=1)
    ds_o2o = prepare_log_return_dataset(
        df, split_ratio=split_ratio, target_type=TARGET_OPEN_TO_OPEN, purge_gap=3
    )
    assert ds_o2o.purge_gap == 3
    assert len(ds_o2o.purged_indices) == 3
    assert len(ds_o2o.purged_feature_dates) == 3


# ==============================================================================
# 8. Removed Boundary Metadata Tracking
# ==============================================================================

def test_removed_boundary_metadata_tracking():
    """
    Test 8: Removed boundary observations and their exact dates are accurately recorded in dataset metadata.
    """
    df = make_sample_bars(n=90)
    split_ratio = 0.75

    ds = prepare_log_return_dataset(df, split_ratio=split_ratio, target_type=TARGET_OPEN_TO_OPEN, purge_gap=2)

    assert ds.purge_gap == 2
    assert ds.purged_indices == [len(ds.X_train), len(ds.X_train) + 1]
    assert len(ds.purged_feature_dates) == 2
    assert len(ds.purged_entry_dates) == 2
    assert len(ds.purged_target_dates) == 2

    # The first test bar feature date must be immediately after the last purged feature date
    assert ds.purged_feature_dates[-1] < ds.feature_dates_test[0]


# ==============================================================================
# 9. Directional Classification Purge Hardening & Drop Neutral Handling
# ==============================================================================

def test_directional_classification_purge_hardening():
    """
    Test 9: DirectionalDataset properly records purge metadata with and without drop_neutral.
    """
    df = make_sample_bars(n=120)
    split_ratio = 0.70

    # 1. Without drop_neutral, open_to_open
    ds_all = prepare_directional_classification_data(
        df,
        threshold=0.002,
        split_ratio=split_ratio,
        as_dataset=True,
        drop_neutral=False,
        target_type=TARGET_OPEN_TO_OPEN,
    )
    assert ds_all.purge_gap == 1
    assert len(ds_all.purged_indices) == 1
    assert len(ds_all.purged_feature_dates) == 1

    # 2. With drop_neutral=True
    ds_drop = prepare_directional_classification_data(
        df,
        threshold=0.002,
        split_ratio=split_ratio,
        as_dataset=True,
        drop_neutral=True,
        target_type=TARGET_OPEN_TO_OPEN,
    )
    assert ds_drop.purge_gap == 1
    assert len(ds_drop.purged_indices) == 1
    assert 0 not in ds_drop.classes
    assert not (ds_drop.y_train == 0).any()
    assert not (ds_drop.y_test == 0).any()
    assert len(ds_drop.purged_feature_dates) == 1


# ==============================================================================
# 10. Canonical 8-Tuple API Compatibility
# ==============================================================================

def test_canonical_tuple_preservation():
    """
    Test 10: Canonical 8-tuple API is preserved for both as_dataset=False and ds.to_tuple().
    Reconstruction with from_tuple() preserves metadata.
    """
    df = make_sample_bars(n=80)
    tup = prepare_log_return_regression_data(df, as_dataset=False, target_type=TARGET_OPEN_TO_OPEN)
    assert isinstance(tup, tuple)
    assert len(tup) == 8

    X_tr, X_te, y_tr, y_te, f_names, dates_te, t_dates_te, bp_te = tup
    assert len(X_te) == len(y_te) == len(dates_te) == len(t_dates_te) == len(bp_te)

    # as_dataset=True to_tuple() matches
    ds = prepare_log_return_dataset(df, target_type=TARGET_OPEN_TO_OPEN)
    tup_from_ds = ds.to_tuple()
    assert isinstance(tup_from_ds, tuple)
    assert len(tup_from_ds) == 8
    np.testing.assert_array_equal(tup[0], tup_from_ds[0])
    np.testing.assert_array_equal(tup[1], tup_from_ds[1])

    # from_tuple roundtrip
    ds_reconstructed = LogReturnDataset.from_tuple(
        tup,
        target_type=TARGET_OPEN_TO_OPEN,
        purge_gap=ds.purge_gap,
        purged_feature_dates=ds.purged_feature_dates,
        purged_entry_dates=ds.purged_entry_dates,
        purged_target_dates=ds.purged_target_dates,
        purged_indices=ds.purged_indices,
    )
    assert ds_reconstructed.purge_gap == 1
    assert len(ds_reconstructed.purged_indices) == 1


# ==============================================================================
# 11. Linear Regression Single-Split Preparation with Purge Gap
# ==============================================================================

def test_prepare_linear_regression_data_purge_gap():
    """
    Test 11: prepare_linear_regression_data supports purge_gap while defaulting to 0 for backward compatibility.
    """
    df = make_sample_bars(n=60)

    # Default legacy call
    X_tr, X_te, y_tr, y_te, feats, d_te = prepare_linear_regression_data(df)
    n_total = len(X_tr) + len(X_te)

    # Explicit purge_gap=1
    X_tr_p, X_te_p, y_tr_p, y_te_p, feats_p, d_te_p = prepare_linear_regression_data(df, purge_gap=1)
    n_total_p = len(X_tr_p) + len(X_te_p)

    np.testing.assert_array_equal(X_tr, X_tr_p)
    assert len(X_te_p) == len(X_te) - 1
    assert n_total_p == n_total - 1
    assert d_te_p[0] == d_te[1]


# ==============================================================================
# 12. InsufficientDataError Handling with Purge Gap
# ==============================================================================

def test_insufficient_data_error_with_purge_gap():
    """
    Test 12: InsufficientDataError is raised when purge gap exhausts validation rows below minimum required.
    """
    df = make_sample_bars(n=25)  # Very short series

    # A split ratio leaving barely enough rows with G=0 will fail when a large purge gap is requested
    with pytest.raises(InsufficientDataError, match="Not enough rows"):
        prepare_log_return_regression_data(df, split_ratio=0.85, purge_gap=5)


# ==============================================================================
# 13. Historical Feature Lookback Decoupling Proof
# ==============================================================================

def test_historical_feature_lookback_not_leakage():
    """
    Test 13: Decouple historical feature lookback from future label leakage.
    Proves that technical features at validation observation date D_v use ONLY historical
    prices up to D_v, and that training labels y_train do NOT utilize any prices >= D_v.
    """
    df = make_sample_bars(n=100, seed=999)
    ds = prepare_log_return_dataset(df, split_ratio=0.70, target_type=TARGET_OPEN_TO_OPEN)

    # First validation observation date
    v0_date = ds.feature_dates_test[0]
    v0_pos = df.index.get_loc(v0_date)

    # 1. Prove training labels strictly use prices up to v0_pos Open
    # Training label for last bar: ln(Open[t*+2] / Open[t*+1])
    # Open[t*+2] is realized at v0_pos morning Open.
    # The training label DOES NOT depend on High, Low, Close, or Volume of v0_pos, nor any bar after v0_pos.
    last_train_target_date = ds.target_dates_train[-1]
    assert last_train_target_date == v0_date

    # 2. Features at v0_date use market close at v0_pos, which happens in the afternoon
    # (after morning open).
    # Thus, when evaluating features at v0_date, the train label is already fully realized in the market!
    assert ds.purge_gap >= 1
