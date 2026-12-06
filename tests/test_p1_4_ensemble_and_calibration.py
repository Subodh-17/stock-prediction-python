"""
tests/test_p1_4_ensemble_and_calibration.py
--------------------------------------------
Dedicated unit test suite for Phase P1.4:
  - CalibratedDirectionalClassifier (chronological split, Platt sigmoid, Isotonic, fallbacks)
  - Regression Shrinkage Diagnostics (variance ratio, neutral band fraction, conditional accuracy)
  - Dynamic Volatility-Scaled Thresholds (tau_t = k * sigma_train vs fixed thresholds)
  - SignalBlendEnsemble (weight normalization, probability simplex, return blending, price reconstruction)
  - GatedConvictionEnsemble (conviction gating, pass rate, gated accuracy)
  - Walk-Forward Ensemble Evaluation (expanding window, causal purge gap, leakage isolation)
  - Backward compatibility with P1.1, P1.2, and P1.3 suites
"""

import math
import numpy as np
import pandas as pd
import pytest
import scipy.stats as stats
from sklearn.linear_model import LogisticRegression

import data_loader
from data_loader import (
    compute_directional_targets,
    prepare_log_return_regression_data,
    prepare_directional_classification_data,
    reconstruct_price_from_log_return,
    STATIONARY_LR_FEATURE_COLUMNS,
)
from models.regularized_regression import (
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    ZeroReturnBaseline,
    HistoricalMeanReturnBaseline,
)
from models.directional_classification import (
    BaseDirectionalClassifier,
    MajorityClassBaseline,
    LogisticRegressionDirectionalPredictor,
    RegressionDirectionalWrapper,
    align_probabilities,
    multi_class_brier_score,
)
from models.ensemble_and_calibration import (
    CalibratedDirectionalClassifier,
    RegressionShrinkageDiagnostics,
    compute_regression_shrinkage_diagnostics,
    DynamicThresholdResult,
    evaluate_dynamic_thresholds,
    SignalBlendEnsemble,
    GatedConvictionEnsemble,
    EnsembleFoldResult,
    WalkForwardEnsembleResult,
    walk_forward_ensemble_evaluation,
)
from tests.v17_helpers import fixture_bars


# ==============================================================================
# 1. Calibrated Directional Classifier Tests
# ==============================================================================

def test_calibrated_classifier_chronological_partition_and_purge_gap():
    """Verify that fit segment strictly precedes calibration segment with causal purge gap."""
    bars = fixture_bars(n=200, seed=42)
    ds = prepare_directional_classification_data(bars, threshold=0.001, as_dataset=True)

    calib_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="sigmoid",
        calib_ratio=0.25,
        calib_purge_gap=2,
    )
    calib_clf.fit(ds.X_train, ds.y_train)

    assert calib_clf.is_fitted
    assert calib_clf.calibration_applied_
    # Verify sample counts
    n_total = len(ds.X_train)
    t_fit_expected = int(n_total * 0.75)
    t_calib_expected = n_total - (t_fit_expected + 2)
    assert calib_clf.fit_sample_count_ == t_fit_expected
    assert calib_clf.calib_sample_count_ == t_calib_expected


def test_calibrated_classifier_platt_sigmoid_simplex_properties():
    """Platt Sigmoid calibration must produce probabilities in [0, 1] summing to 1.0."""
    bars = fixture_bars(n=250, seed=42)
    ds = prepare_directional_classification_data(bars, threshold=0.001, as_dataset=True)

    calib_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="sigmoid",
        calib_ratio=0.25,
        calib_purge_gap=1,
    )
    calib_clf.fit(ds.X_train, ds.y_train)

    probs = calib_clf.predict_proba(ds.X_test)
    assert probs.shape == (len(ds.X_test), 3)
    assert np.all(probs >= 0.0)
    assert np.all(probs <= 1.0)
    row_sums = np.sum(probs, axis=1)
    np.testing.assert_allclose(row_sums, 1.0, atol=1e-6)

    preds = calib_clf.predict(ds.X_test)
    assert set(preds).issubset({-1, 0, 1})
    expected_preds = calib_clf.classes_[np.argmax(probs, axis=1)]
    assert np.array_equal(preds, expected_preds)


def test_calibrated_classifier_isotonic_scaling():
    """Isotonic calibration must produce valid probabilities summing to 1.0."""
    bars = fixture_bars(n=300, seed=42)
    ds = prepare_directional_classification_data(bars, threshold=0.001, as_dataset=True)

    calib_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="isotonic",
        calib_ratio=0.30,
        calib_purge_gap=1,
    )
    calib_clf.fit(ds.X_train, ds.y_train)

    assert calib_clf.is_fitted
    probs = calib_clf.predict_proba(ds.X_test)
    assert probs.shape == (len(ds.X_test), 3)
    assert np.all(probs >= 0.0)
    assert np.all(probs <= 1.0)
    row_sums = np.sum(probs, axis=1)
    np.testing.assert_allclose(row_sums, 1.0, atol=1e-6)


def test_calibrated_classifier_isotonic_small_sample_fallback():
    """When calibration sample is small, isotonic must fall back to Platt sigmoid."""
    # Create small dataset where N_calib < 30
    np.random.seed(42)
    X = np.random.randn(50, 4)
    y = np.array([-1, 0, 1, -1, 1] * 10)

    calib_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="isotonic",
        calib_ratio=0.25,  # 50 * 0.25 = 12 samples (< 30)
        calib_purge_gap=1,
        min_samples_calib=10,
    )
    calib_clf.fit(X, y)

    assert calib_clf.is_fitted
    assert calib_clf.calibration_applied_
    assert calib_clf.fallback_reason_ is not None
    assert "Platt Sigmoid" in calib_clf.fallback_reason_
    # Calibrators should be sigmoid, not isotonic
    for c in calib_clf.classes_:
        cal_type, _ = calib_clf.calibrators_[c]
        assert cal_type in ("sigmoid", "constant")


def test_calibrated_classifier_sample_insufficiency_fallback():
    """When training fold is too small for calibration (< min_samples_calib), fallback uncalibrated."""
    np.random.seed(42)
    X = np.random.randn(20, 4)
    y = np.array([-1, 1] * 10)

    calib_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="sigmoid",
        calib_ratio=0.25,  # 20 * 0.25 = 5 samples (< min_samples_calib=15)
        min_samples_calib=15,
    )
    calib_clf.fit(X, y)

    assert calib_clf.is_fitted
    assert not calib_clf.calibration_applied_
    assert calib_clf.fallback_reason_ is not None
    assert "Insufficient samples" in calib_clf.fallback_reason_
    # Predictions must still work uncalibrated
    probs = calib_clf.predict_proba(X[:5])
    assert probs.shape[0] == 5


def test_calibrated_classifier_passthrough_mode():
    """method='none' or 'passthrough' preserves base estimator raw probabilities."""
    bars = fixture_bars(n=150, seed=42)
    ds = prepare_directional_classification_data(bars, threshold=0.001, as_dataset=True)

    base_lr = LogisticRegressionDirectionalPredictor(random_state=42)
    base_lr.fit(ds.X_train, ds.y_train)
    raw_probs = base_lr.predict_proba(ds.X_test)

    passthrough_clf = CalibratedDirectionalClassifier(
        base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
        method="none",
    )
    passthrough_clf.fit(ds.X_train, ds.y_train)

    pt_probs = passthrough_clf.predict_proba(ds.X_test)
    np.testing.assert_allclose(raw_probs, pt_probs, atol=1e-7)


def test_calibrated_classifier_invalid_inputs_and_unfitted_errors():
    """Unfitted model and non-finite features must raise explicit exceptions."""
    calib_clf = CalibratedDirectionalClassifier()
    with pytest.raises(RuntimeError, match="must be trained before predicting"):
        calib_clf.predict(np.zeros((5, 4)))

    with pytest.raises(RuntimeError, match="must be trained before predicting"):
        calib_clf.predict_proba(np.zeros((5, 4)))

    with pytest.raises(ValueError, match="calib_ratio must be in"):
        CalibratedDirectionalClassifier(calib_ratio=0.01)

    with pytest.raises(ValueError, match="calib_purge_gap must be non-negative"):
        CalibratedDirectionalClassifier(calib_purge_gap=-1)

    X_train = np.array([[1.0, 2.0], [np.nan, 3.0], [4.0, 5.0]])
    y_train = np.array([1, -1, 0])
    with pytest.raises(ValueError, match="non-finite values"):
        calib_clf.fit(X_train, y_train)


# ==============================================================================
# 2. Regression Shrinkage Diagnostics Tests
# ==============================================================================

def test_regression_shrinkage_diagnostics_hand_calculated():
    """Verify exact hand-calculated shrinkage, variance ratio, neutral fraction, and conditional accuracy."""
    # True returns: 4 observations
    y_true = np.array([0.02, -0.01, 0.005, -0.02])
    # Predicted returns (shrunken):
    y_pred = np.array([0.002, -0.0005, 0.0008, -0.0015])
    # Threshold: 0.0010 (10 bps)
    # y_pred[0] = 0.002 > 0.001 -> active (+1). True=0.02 (+1) -> MATCH
    # y_pred[1] = -0.0005 in [-0.001, 0.001] -> NEUTRAL
    # y_pred[2] = 0.0008 in [-0.001, 0.001] -> NEUTRAL
    # y_pred[3] = -0.0015 < -0.001 -> active (-1). True=-0.02 (-1) -> MATCH

    diag = compute_regression_shrinkage_diagnostics(y_true, y_pred, threshold=0.0010)

    assert diag.total_count == 4
    assert diag.active_count == 2
    assert diag.fraction_in_neutral == 0.50
    assert diag.active_coverage == 0.50
    assert diag.conditional_directional_accuracy == 1.0  # 2 active, both match sign

    # Unconditional directional accuracy:
    # signs: pred=[+1, -1, +1, -1], true=[+1, -1, +1, -1] -> 4/4 = 1.0
    assert diag.unconditional_directional_accuracy == 1.0

    # Verify standard deviations and ratios
    std_t = np.std(y_true, ddof=1)
    std_p = np.std(y_pred, ddof=1)
    np.testing.assert_allclose(diag.realized_std, std_t)
    np.testing.assert_allclose(diag.pred_std, std_p)
    np.testing.assert_allclose(diag.shrinkage_ratio, std_p / std_t)
    np.testing.assert_allclose(diag.variance_ratio, (std_p ** 2) / (std_t ** 2))


def test_regression_shrinkage_zero_active_predictions():
    """When all predictions fall within neutral band, conditional accuracy is NaN without crashing."""
    y_true = np.array([0.01, -0.01, 0.02])
    y_pred = np.array([0.0001, -0.0002, 0.0000])  # all <= 0.001

    diag = compute_regression_shrinkage_diagnostics(y_true, y_pred, threshold=0.001)

    assert diag.active_count == 0
    assert diag.active_coverage == 0.0
    assert diag.fraction_in_neutral == 1.0
    assert math.isnan(diag.conditional_directional_accuracy)
    assert not math.isnan(diag.unconditional_directional_accuracy)


def test_regression_shrinkage_negative_r2_preservation():
    """Negative out-of-sample R^2 must be preserved faithfully without clamping."""
    y_true = np.array([0.01, -0.01, 0.02, -0.02])
    y_pred = np.array([-0.05, 0.05, -0.05, 0.05])  # completely inverse large predictions

    diag = compute_regression_shrinkage_diagnostics(y_true, y_pred, threshold=0.001)
    assert diag.out_of_sample_r2 < -1.0


def test_regression_shrinkage_invalid_inputs():
    """Mismatched lengths or non-finite inputs must raise ValueError."""
    with pytest.raises(ValueError, match="Inputs are empty"):
        compute_regression_shrinkage_diagnostics([], [])

    with pytest.raises(ValueError, match="Length mismatch"):
        compute_regression_shrinkage_diagnostics([0.01, 0.02], [0.01])

    with pytest.raises(ValueError, match="non-finite values"):
        compute_regression_shrinkage_diagnostics([0.01, np.nan], [0.01, 0.02])


# ==============================================================================
# 3. Dynamic Volatility-Scaled Thresholds Tests
# ==============================================================================

def test_dynamic_thresholds_causality_and_scaling():
    """Dynamic thresholds tau_t = k * sigma_train scale strictly with training volatility."""
    sigma_train = 0.010  # 100 bps
    y_true = np.array([0.015, -0.012, 0.002, -0.004, 0.008])
    y_pred = np.array([0.0018, -0.0012, 0.0004, -0.0007, 0.0015])

    k_values = (0.05, 0.10, 0.20)
    results = evaluate_dynamic_thresholds(
        y_true_returns=y_true,
        y_pred_returns=y_pred,
        sigma_train=sigma_train,
        k_values=k_values,
        fixed_thresholds=(0.001,),
    )

    # 3 dynamic + 1 fixed = 4 results
    assert len(results) == 4

    dynamic_res = [r for r in results if r.threshold_type == "dynamic"]
    assert len(dynamic_res) == 3
    for r, k in zip(dynamic_res, k_values):
        assert r.k == k
        np.testing.assert_allclose(r.threshold, k * sigma_train)

    # Monotonicity: higher k produces larger threshold and higher neutral fraction
    thresholds = [r.threshold for r in dynamic_res]
    neutral_fractions = [r.neutral_fraction for r in dynamic_res]
    active_coverages = [r.active_coverage for r in dynamic_res]

    assert thresholds[0] < thresholds[1] < thresholds[2]
    assert neutral_fractions[0] <= neutral_fractions[1] <= neutral_fractions[2]
    assert active_coverages[0] >= active_coverages[1] >= active_coverages[2]


def test_dynamic_thresholds_invalid_sigma_train():
    """Negative or zero sigma_train raises ValueError."""
    with pytest.raises(ValueError, match="sigma_train must be positive"):
        evaluate_dynamic_thresholds([0.01], [0.01], sigma_train=0.0)

    with pytest.raises(ValueError, match="sigma_train must be positive"):
        evaluate_dynamic_thresholds([0.01], [0.01], sigma_train=-0.01)


# ==============================================================================
# 4. SignalBlendEnsemble Tests
# ==============================================================================

def test_signal_blend_ensemble_weight_normalization():
    """Ensemble automatically normalizes raw weights to sum to 1.0."""
    bars = fixture_bars(n=150, seed=42)
    ds = prepare_log_return_regression_data(bars, as_dataset=True)

    ensemble = SignalBlendEnsemble(
        regressor=RidgeLogReturnPredictor(purge_gap=1),
        classifier=LogisticRegressionDirectionalPredictor(random_state=42),
        baseline=MajorityClassBaseline(strategy="empirical_prior"),
        w_clf=2.0,
        w_reg=2.0,
        w_base=1.0,
    )
    ensemble.fit(ds.X_train, ds.y_train)

    assert ensemble.is_fitted
    np.testing.assert_allclose(ensemble.w_clf_, 0.40)
    np.testing.assert_allclose(ensemble.w_reg_, 0.40)
    np.testing.assert_allclose(ensemble.w_base_, 0.20)
    assert ensemble.weight_provenance_["w_clf"] == 0.40


def test_signal_blend_ensemble_component_fallback():
    """When a component is None, ensemble reallocates weight to remaining models."""
    bars = fixture_bars(n=150, seed=42)
    ds = prepare_log_return_regression_data(bars, as_dataset=True)

    # Regressor is None -> all weight to classifier
    ensemble_no_reg = SignalBlendEnsemble(
        regressor=None,
        classifier=LogisticRegressionDirectionalPredictor(random_state=42),
        w_clf=0.5,
        w_reg=0.5,
    )
    ensemble_no_reg.fit(ds.X_train, ds.y_train)
    assert ensemble_no_reg.w_clf_ == 1.0
    assert ensemble_no_reg.w_reg_ == 0.0

    # Classifier is None -> all weight to regressor
    ensemble_no_clf = SignalBlendEnsemble(
        regressor=RidgeLogReturnPredictor(purge_gap=1),
        classifier=None,
        w_clf=0.5,
        w_reg=0.5,
    )
    ensemble_no_clf.fit(ds.X_train, ds.y_train)
    assert ensemble_no_clf.w_clf_ == 0.0
    assert ensemble_no_clf.w_reg_ == 1.0


def test_signal_blend_ensemble_probability_simplex():
    """Ensemble predicted probabilities must be non-negative and sum to 1.0."""
    bars = fixture_bars(n=200, seed=42)
    ds = prepare_log_return_regression_data(bars, as_dataset=True)

    ensemble = SignalBlendEnsemble(
        regressor=RidgeLogReturnPredictor(purge_gap=1),
        classifier=CalibratedDirectionalClassifier(
            base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
            method="sigmoid",
            calib_ratio=0.25,
            calib_purge_gap=1,
        ),
        baseline=MajorityClassBaseline(),
        w_clf=0.4,
        w_reg=0.4,
        w_base=0.2,
    )
    ensemble.fit(ds.X_train, ds.y_train)

    probs = ensemble.predict_proba(ds.X_test)
    assert probs.shape == (len(ds.X_test), 3)
    assert np.all(probs >= 0.0)
    assert np.all(probs <= 1.0)
    np.testing.assert_allclose(np.sum(probs, axis=1), 1.0, atol=1e-6)

    preds = ensemble.predict(ds.X_test)
    assert set(preds).issubset({-1, 0, 1})


def test_signal_blend_ensemble_continuous_returns_and_price_reconstruction():
    """Continuous return forecast blends regression with train mean, and reconstructs prices."""
    bars = fixture_bars(n=150, seed=42)
    ds = prepare_log_return_regression_data(bars, as_dataset=True)

    ensemble = SignalBlendEnsemble(
        regressor=RidgeLogReturnPredictor(purge_gap=1),
        classifier=LogisticRegressionDirectionalPredictor(random_state=42),
        w_clf=0.2,
        w_reg=0.8,
        w_base=0.0,
    )
    ensemble.fit(ds.X_train, ds.y_train)

    pred_rets = ensemble.predict_return(ds.X_test)
    pred_reg = ensemble.regressor.predict_log_return(ds.X_test)
    expected_rets = (0.8 * pred_reg) + (0.2 * np.mean(ds.y_train))
    np.testing.assert_allclose(pred_rets, expected_rets)

    # Price reconstruction
    base_prices = ds.base_prices_test
    pred_prices = ensemble.predict_price(ds.X_test, base_prices)
    expected_prices = reconstruct_price_from_log_return(base_prices, pred_rets)
    np.testing.assert_allclose(pred_prices, expected_prices)


def test_signal_blend_ensemble_evaluate_joint_metrics():
    """evaluate() must report both classification and continuous return/price metrics."""
    bars = fixture_bars(n=200, seed=42)
    ds = prepare_log_return_regression_data(bars, as_dataset=True)

    ensemble = SignalBlendEnsemble(
        regressor=RidgeLogReturnPredictor(purge_gap=1),
        classifier=LogisticRegressionDirectionalPredictor(random_state=42),
        w_clf=0.5,
        w_reg=0.5,
    )
    ensemble.fit(ds.X_train, ds.y_train)

    res = ensemble.evaluate(
        ds.X_test,
        ds.y_test,
        base_prices=ds.base_prices_test,
        threshold=0.001,
    )

    required_keys = [
        "accuracy", "balanced_accuracy", "macro_f1", "log_loss", "brier_score",
        "return_mae", "return_rmse", "return_oos_r2", "price_mae", "price_rmse",
        "weight_provenance",
    ]
    for k in required_keys:
        assert k in res
        if k != "weight_provenance":
            assert np.isfinite(res[k]) or math.isnan(res[k])


# ==============================================================================
# 5. GatedConvictionEnsemble Tests
# ==============================================================================

def test_gated_conviction_ensemble_filtering():
    """Predictions below conviction threshold are converted to neutral class (0)."""
    bars = fixture_bars(n=200, seed=42)
    ds = prepare_directional_classification_data(bars, threshold=0.001, as_dataset=True)

    base_clf = LogisticRegressionDirectionalPredictor(random_state=42)
    base_clf.fit(ds.X_train, ds.y_train)
    raw_probs = base_clf.predict_proba(ds.X_test)
    max_p = np.max(raw_probs, axis=1)

    gated = GatedConvictionEnsemble(base_predictor=base_clf, conviction_threshold=0.50, neutral_class=0)
    gated.fit(ds.X_train, ds.y_train)

    gated_preds = gated.predict(ds.X_test)
    raw_preds = base_clf.predict(ds.X_test)

    # Where max_p < 0.50, gated_preds must be 0
    below_thresh = max_p < 0.50
    assert np.all(gated_preds[below_thresh] == 0)

    # Where max_p >= 0.50, gated_preds must match raw_preds
    above_thresh = max_p >= 0.50
    assert np.array_equal(gated_preds[above_thresh], raw_preds[above_thresh])

    # Check evaluate_gating statistics
    stats_dict = gated.evaluate_gating(ds.X_test, ds.y_test)
    assert stats_dict["pass_count"] == int(np.sum(above_thresh))
    assert stats_dict["total_count"] == len(ds.X_test)
    np.testing.assert_allclose(stats_dict["pass_rate"], np.mean(above_thresh))


# ==============================================================================
# 6. Walk-Forward Ensemble Evaluation Tests
# ==============================================================================

def test_walk_forward_ensemble_evaluation_execution_and_causal_purge():
    """Verify expanding walk-forward evaluation across folds with causal purge gaps."""
    bars = fixture_bars(n=250, seed=42)
    ds = prepare_log_return_regression_data(bars, as_dataset=True)

    X_all = np.vstack([ds.X_train, ds.X_test])
    y_all = np.concatenate([ds.y_train, ds.y_test])

    wf_res = walk_forward_ensemble_evaluation(
        X=X_all,
        y_returns=y_all,
        threshold=0.001,
        calib_method="sigmoid",
        calib_ratio=0.25,
        w_clf=0.5,
        w_reg=0.5,
        n_splits=3,
        min_train_size=80,
        purge_gap=1,
    )

    assert isinstance(wf_res, WalkForwardEnsembleResult)
    assert wf_res.n_folds == 3

    # Check temporal boundaries of each fold
    for k, fold in enumerate(wf_res.folds):
        assert fold.train_start_idx == 0
        assert fold.val_start_idx == fold.train_end_idx + 1  # 1 bar purge gap
        assert fold.val_end_idx > fold.val_start_idx
        assert fold.train_size >= 80

        # Verify finite metrics
        assert np.isfinite(fold.ensemble_accuracy)
        assert np.isfinite(fold.ridge_rmse)
        assert np.isfinite(fold.cal_clf_brier)

    # Aggregate metrics
    assert np.isfinite(wf_res.mean_ensemble_accuracy)
    assert np.isfinite(wf_res.mean_ensemble_brier)
    assert np.isfinite(wf_res.mean_cal_clf_accuracy)


# ==============================================================================
# 7. Backward Compatibility Tests
# ==============================================================================

def test_p1_backward_compatibility_regression_and_classification():
    """Verify that P1.1, P1.2, and P1.3 interfaces remain completely intact."""
    bars = fixture_bars(n=150, seed=42)

    # P1.1 data preparation
    ds_reg = prepare_log_return_regression_data(bars, as_dataset=True)
    assert ds_reg.X_train.shape[1] == len(STATIONARY_LR_FEATURE_COLUMNS)

    # P1.2 regularized regression
    ridge = RidgeLogReturnPredictor(purge_gap=1)
    ridge.fit(ds_reg.X_train, ds_reg.y_train)
    ret_preds = ridge.predict_log_return(ds_reg.X_test)
    assert len(ret_preds) == len(ds_reg.y_test)

    # P1.3 directional classification
    ds_clf = prepare_directional_classification_data(bars, threshold=0.001, as_dataset=True)
    lr_clf = LogisticRegressionDirectionalPredictor(random_state=42)
    lr_clf.fit(ds_clf.X_train, ds_clf.y_train)
    clf_preds = lr_clf.predict(ds_clf.X_test)
    assert len(clf_preds) == len(ds_clf.y_test)


class _StubBasePredictor:
    """Minimal fitted directional predictor stub for deterministic gating evaluation tests."""

    def __init__(self, probs: np.ndarray, threshold: float = 0.001):
        self._probs = np.asarray(probs, dtype=float)
        self.threshold = threshold
        self.classes_ = np.array([-1, 0, 1], dtype=int)
        self.target_type_ = "open_to_open"

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return self._probs[: len(X)]


def test_evaluate_gating_continuous_returns_not_truncated_to_zero():
    """F-BE-03: Continuous log returns in (-1, 1) must follow directional target semantics, not dtype=int truncation."""
    probs = np.array([
        [0.05, 0.05, 0.90],   # predicts +1 (conf 0.90)
        [0.85, 0.10, 0.05],   # predicts -1 (conf 0.85)
        [0.10, 0.80, 0.10],   # predicts  0 (conf 0.80)
        [0.10, 0.20, 0.70],   # predicts +1 (conf 0.70)
    ])
    stub = _StubBasePredictor(probs, threshold=0.001)
    gated = GatedConvictionEnsemble(base_predictor=stub, conviction_threshold=0.40)
    gated.is_fitted = True

    X = np.zeros((4, 2))
    # Continuous positive, negative, within-band, and mixed returns all strictly in (-1, 1)
    y_cont = np.array([0.025, -0.018, 0.0004, 0.012], dtype=float)
    y_dir = compute_directional_targets(y_cont, threshold=0.001)  # [1, -1, 0, 1]

    res_cont = gated.evaluate_gating(X, y_cont)
    res_dir = gated.evaluate_gating(X, y_dir)
    assert res_cont["pass_count"] == 4
    assert res_cont["gated_accuracy"] == pytest.approx(1.0)
    assert res_cont["ungated_accuracy"] == pytest.approx(1.0)
    assert res_cont["gated_accuracy"] == pytest.approx(res_dir["gated_accuracy"])

    # Purely negative continuous returns between -1 and 0 (previously truncated all to 0!)
    probs_neg = np.array([[0.90, 0.05, 0.05]] * 3)
    gated_neg = GatedConvictionEnsemble(_StubBasePredictor(probs_neg, threshold=0.001), conviction_threshold=0.40)
    gated_neg.is_fitted = True
    assert gated_neg.evaluate_gating(np.zeros((3, 2)), np.array([-0.01, -0.05, -0.99]))["gated_accuracy"] == pytest.approx(1.0)

    # Purely positive continuous returns between 0 and 1 (previously truncated all to 0!)
    probs_pos = np.array([[0.05, 0.05, 0.90]] * 3)
    gated_pos = GatedConvictionEnsemble(_StubBasePredictor(probs_pos, threshold=0.001), conviction_threshold=0.40)
    gated_pos.is_fitted = True
    assert gated_pos.evaluate_gating(np.zeros((3, 2)), np.array([0.01, 0.05, 0.99]))["gated_accuracy"] == pytest.approx(1.0)


def test_evaluate_gating_threshold_boundaries_zero_pass_and_invalid_inputs():
    """Verify threshold boundaries (+th/-th -> 0), pass_count==0 handling, and invalid/empty input rejection."""
    # All predict 0 except threshold checks:
    probs = np.array([
        [0.05, 0.90, 0.05],   # predicts 0 -> exact +0.001 inside neutral band [-th, th]
        [0.05, 0.90, 0.05],   # predicts 0 -> exact -0.001 inside neutral band [-th, th]
        [0.05, 0.05, 0.90],   # predicts +1 -> 0.0011 > 0.001
        [0.90, 0.05, 0.05],   # predicts -1 -> -0.0011 < -0.001
    ])
    gated = GatedConvictionEnsemble(_StubBasePredictor(probs, threshold=0.001), conviction_threshold=0.40)
    gated.is_fitted = True

    y_boundary = np.array([0.001, -0.001, 0.0011, -0.0011])
    stats = gated.evaluate_gating(np.zeros((4, 2)), y_boundary, threshold=0.001)
    assert stats["gated_accuracy"] == pytest.approx(1.0)

    # Zero pass_count case
    gated_strict = GatedConvictionEnsemble(_StubBasePredictor(probs, threshold=0.001), conviction_threshold=0.95)
    gated_strict.is_fitted = True
    zero_stats = gated_strict.evaluate_gating(np.zeros((4, 2)), y_boundary)
    assert zero_stats["pass_count"] == 0 and zero_stats["pass_rate"] == pytest.approx(0.0)
    assert math.isnan(zero_stats["gated_accuracy"])
    assert math.isfinite(zero_stats["ungated_accuracy"])

    # Empty, length mismatch, boolean, and non-finite inputs raise ValueError
    with pytest.raises(ValueError, match="empty"):
        gated.evaluate_gating(np.empty((0, 2)), np.array([]))
    with pytest.raises(ValueError, match="Length mismatch"):
        gated.evaluate_gating(np.zeros((4, 2)), np.array([0.01, -0.01]))
    with pytest.raises(ValueError, match="non-finite"):
        gated.evaluate_gating(np.zeros((2, 2)), np.array([0.01, np.nan]))
    with pytest.raises(ValueError, match="boolean"):
        gated.evaluate_gating(np.zeros((2, 2)), np.array([True, False]))
