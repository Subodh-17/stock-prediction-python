"""
tests/test_p1_3_directional_classification.py
---------------------------------------------
Dedicated unit test suite for Phase P1.3:
  - Directional target generator and boundary thresholds
  - Neutral class handling and drop_neutral filtering
  - Feature contract and causal target alignment
  - MajorityClassBaseline (mode prediction and empirical prior)
  - LogisticRegressionDirectionalPredictor (fold-local scaling and determinism)
  - RandomForestDirectionalPredictor (shallow regularization and determinism)
  - RegressionDirectionalWrapper (rule-based directional forecasting)
  - Probability alignment and multi-class Brier score
  - Probability calibration diagnostics
  - Evaluation metrics without silent zero substitution for undefined metrics
  - Walk-forward expanding-window validation with causal purge gaps
  - Absence of data leakage and fold-local preprocessing
  - Standardized multi-model baseline comparison engine
  - Backward compatibility with Phase P1.2 regression pipeline
"""

import math
import numpy as np
import pandas as pd
import pytest

import data_loader
from data_loader import (
    compute_directional_targets,
    prepare_directional_classification_data,
    DirectionalDataset,
    prepare_log_return_regression_data,
    STATIONARY_LR_FEATURE_COLUMNS,
)
from models.directional_classification import (
    BaseDirectionalClassifier,
    MajorityClassBaseline,
    LogisticRegressionDirectionalPredictor,
    RandomForestDirectionalPredictor,
    RegressionDirectionalWrapper,
    evaluate_directional_predictions,
    align_probabilities,
    multi_class_brier_score,
    compute_calibration_summary,
    make_walk_forward_classification_slices,
    walk_forward_classification,
    compare_directional_models,
)
from models.regularized_regression import (
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    ZeroReturnBaseline,
    compare_log_return_models,
)
from tests.v17_helpers import fixture_bars


# ==============================================================================
# 1. Target Generation and Alignment Tests
# ==============================================================================

def test_directional_target_threshold_boundaries():
    """Verifies that returns are correctly mapped into Up (+1), Down (-1), and Neutral (0)."""
    # 1. Zero threshold (strictly positive/negative)
    returns_zero_thresh = np.array([0.05, -0.05, 0.0, 0.0001, -0.0001])
    targets_zero = compute_directional_targets(returns_zero_thresh, threshold=0.0)
    assert np.array_equal(targets_zero, [1, -1, 0, 1, -1])

    # 2. Positive threshold (10 bps = 0.001)
    returns_bps = np.array([0.002, -0.002, 0.0005, -0.0005, 0.001, -0.001, 0.0])
    targets_bps = compute_directional_targets(returns_bps, threshold=0.001)
    assert np.array_equal(targets_bps, [1, -1, 0, 0, 0, 0, 0])


def test_directional_target_invalid_inputs():
    """Non-finite inputs and negative thresholds must be rejected."""
    with pytest.raises(ValueError, match="non-negative"):
        compute_directional_targets([0.01, -0.01], threshold=-0.001)

    with pytest.raises(ValueError, match="non-finite"):
        compute_directional_targets([0.01, np.nan, -0.01], threshold=0.0)

    with pytest.raises(ValueError, match="non-finite"):
        compute_directional_targets([0.01, np.inf], threshold=0.0)

    # Empty array returns empty
    empty_res = compute_directional_targets([], threshold=0.0)
    assert len(empty_res) == 0


def test_prepare_directional_classification_data_alignment():
    """Verifies strict causal alignment X[t] -> y[t+1] and dataset container."""
    df = fixture_bars(n=120, seed=42)
    ds = prepare_directional_classification_data(df, threshold=0.001, as_dataset=True)

    assert isinstance(ds, DirectionalDataset)
    assert ds.X_train.shape[1] == len(STATIONARY_LR_FEATURE_COLUMNS)
    assert len(ds.X_train) == len(ds.y_train)
    assert len(ds.X_test) == len(ds.y_test)
    assert len(ds.base_prices_test) == len(ds.y_test)

    # Causal date verification: target realized strictly after observation
    assert np.all(ds.target_dates_test > ds.feature_dates_test)
    assert np.all(ds.target_dates_train > ds.feature_dates_train)

    # Canonical 8-tuple conversion
    tup = ds.to_tuple()
    assert len(tup) == 8
    assert tup[0] is ds.X_train
    assert tup[1] is ds.X_test


def test_prepare_directional_classification_data_drop_neutral():
    """Verifies that drop_neutral=True removes all 0 labels for binary classification."""
    df = fixture_bars(n=120, seed=42)
    ds = prepare_directional_classification_data(
        df,
        threshold=0.001,
        as_dataset=True,
        drop_neutral=True,
    )
    assert 0 not in ds.y_train
    assert 0 not in ds.y_test
    assert set(np.unique(ds.y_train)).issubset({-1, 1})
    assert set(np.unique(ds.y_test)).issubset({-1, 1})


# ==============================================================================
# 2. Model Behavior & Determinism Tests
# ==============================================================================

def test_majority_class_baseline_prior_and_most_frequent():
    """MajorityClassBaseline predicts the training mode and outputs calibrated empirical priors."""
    # Training set with 70 Up (+1) and 30 Down (-1)
    y_train = np.array([1] * 70 + [-1] * 30)
    X_train = np.ones((100, 4))
    X_test = np.ones((10, 4))

    # 1. Strategy = prior
    baseline_prior = MajorityClassBaseline(strategy="prior")
    baseline_prior.fit(X_train, y_train)
    preds = baseline_prior.predict(X_test)
    assert np.all(preds == 1)

    probs = baseline_prior.predict_proba(X_test)
    assert probs.shape == (10, 2)
    # Class order is sorted [-1, 1]
    assert np.allclose(probs[:, 0], 0.30)
    assert np.allclose(probs[:, 1], 0.70)

    # 2. Strategy = most_frequent
    baseline_mode = MajorityClassBaseline(strategy="most_frequent")
    baseline_mode.fit(X_train, y_train)
    probs_mode = baseline_mode.predict_proba(X_test)
    assert np.allclose(probs_mode[:, 0], 0.0)
    assert np.allclose(probs_mode[:, 1], 1.0)


def test_logistic_regression_deterministic_and_fold_local_scaling():
    """LogisticRegressionDirectionalPredictor fits StandardScaler fold-locally and produces deterministic predictions."""
    X_train = np.array([
        [10.0, 100.0],
        [20.0, 200.0],
        [30.0, 300.0],
        [40.0, 400.0],
        [50.0, 500.0],
        [60.0, 600.0],
    ])
    y_train = np.array([1, 1, 1, -1, -1, -1])
    X_test = np.array([[25.0, 250.0], [45.0, 450.0]])

    clf1 = LogisticRegressionDirectionalPredictor(random_state=42)
    clf1.fit(X_train, y_train)
    preds1 = clf1.predict(X_test)
    probs1 = clf1.predict_proba(X_test)

    clf2 = LogisticRegressionDirectionalPredictor(random_state=42)
    clf2.fit(X_train, y_train)
    preds2 = clf2.predict(X_test)
    probs2 = clf2.predict_proba(X_test)

    # Determinism
    assert np.array_equal(preds1, preds2)
    assert np.allclose(probs1, probs2)

    # Fold-local scaling check
    scaler = clf1.pipeline.named_steps["scaler"]
    expected_means = np.mean(X_train, axis=0)
    assert np.allclose(scaler.mean_, expected_means)

    # Probabilities sum to 1.0
    assert np.allclose(np.sum(probs1, axis=1), np.ones(len(X_test)))


def test_random_forest_deterministic_and_regularized():
    """RandomForestDirectionalPredictor is deterministic and respects tree depth constraints."""
    rng = np.random.default_rng(42)
    X_train = rng.normal(size=(100, 5))
    y_train = rng.choice([-1, 0, 1], size=100)
    X_test = rng.normal(size=(20, 5))

    rf1 = RandomForestDirectionalPredictor(n_estimators=30, max_depth=3, random_state=42)
    rf1.fit(X_train, y_train)
    preds1 = rf1.predict(X_test)
    probs1 = rf1.predict_proba(X_test)

    rf2 = RandomForestDirectionalPredictor(n_estimators=30, max_depth=3, random_state=42)
    rf2.fit(X_train, y_train)
    preds2 = rf2.predict(X_test)
    probs2 = rf2.predict_proba(X_test)

    assert np.array_equal(preds1, preds2)
    assert np.allclose(probs1, probs2)
    assert probs1.shape == (20, 3)
    assert np.allclose(np.sum(probs1, axis=1), np.ones(20))


def test_regression_directional_wrapper():
    """RegressionDirectionalWrapper correctly converts continuous forecasts into directional classes."""
    reg = RidgeLogReturnPredictor(purge_gap=1)
    wrapper = RegressionDirectionalWrapper(reg, threshold=0.001)

    X_train = np.array([
        [1.0, 2.0],
        [2.0, 3.0],
        [3.0, 4.0],
        [4.0, 5.0],
        [5.0, 6.0],
        [6.0, 7.0],
        [7.0, 8.0],
        [8.0, 9.0],
        [9.0, 10.0],
        [10.0, 11.0],
        [11.0, 12.0],
        [12.0, 13.0],
    ])
    # Returns with upward trend
    y_returns = np.array([0.005, 0.008, 0.003, -0.004, -0.006, 0.007, -0.002, 0.004, 0.006, -0.001, 0.005, -0.003])

    wrapper.fit(X_train, y_returns)
    preds = wrapper.predict(X_train)
    assert set(np.unique(preds)).issubset({-1, 0, 1})

    probs = wrapper.predict_proba(X_train)
    assert probs.shape == (len(X_train), 3)
    assert np.allclose(np.sum(probs, axis=1), np.ones(len(X_train)))


# ==============================================================================
# 3. Probability Alignment and Calibration Tests
# ==============================================================================

def test_align_probabilities_subset_and_full():
    """Verifies that 2-class probability matrices map into 3 canonical classes with zeros for missing class."""
    probs_2cls = np.array([
        [0.8, 0.2],
        [0.3, 0.7],
    ])
    model_classes = [-1, 1]
    target_classes = [-1, 0, 1]

    aligned = align_probabilities(probs_2cls, model_classes, target_classes)
    assert aligned.shape == (2, 3)
    assert np.allclose(aligned[:, 0], [0.8, 0.3])
    assert np.allclose(aligned[:, 1], [0.0, 0.0])  # Missing neutral class is 0.0
    assert np.allclose(aligned[:, 2], [0.2, 0.7])


def test_multi_class_brier_score():
    """Verifies quadratic multi-class Brier score calculation."""
    y_true = np.array([-1, 1, 0])
    # Perfect probability matrix
    perfect_probs = np.array([
        [1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0],
        [0.0, 1.0, 0.0],
    ])
    score_perfect = multi_class_brier_score(y_true, perfect_probs, classes=[-1, 0, 1])
    assert math.isclose(score_perfect, 0.0, abs_tol=1e-12)

    # Known non-zero loss
    probs = np.array([
        [0.8, 0.1, 0.1],
        [0.1, 0.1, 0.8],
        [0.1, 0.8, 0.1],
    ])
    score = multi_class_brier_score(y_true, probs, classes=[-1, 0, 1])
    assert score > 0.0
    assert math.isclose(score, 0.06, abs_tol=1e-4)


def test_compute_calibration_summary():
    """Verifies empirical calibration diagnostic calculation."""
    y_true = np.array([1, 1, -1, -1, 1, -1])
    y_prob = np.array([
        [0.1, 0.9],
        [0.2, 0.8],
        [0.8, 0.2],
        [0.9, 0.1],
        [0.3, 0.7],
        [0.7, 0.3],
    ])
    calib = compute_calibration_summary(y_true, y_prob, classes=[-1, 1], n_bins=2)
    assert -1 in calib
    assert 1 in calib
    assert len(calib[1]["mean_pred_prob"]) == 2
    assert len(calib[1]["empirical_freq"]) == 2


# ==============================================================================
# 4. Evaluation Metrics & Missing Class Tests
# ==============================================================================

def test_evaluate_directional_predictions_complete():
    """Verifies comprehensive evaluation metrics calculation."""
    y_true = np.array([1, 1, -1, -1, 0, 0])
    y_pred = np.array([1, -1, -1, 0, 0, 1])
    y_prob = np.array([
        [0.1, 0.1, 0.8],
        [0.7, 0.2, 0.1],
        [0.8, 0.1, 0.1],
        [0.2, 0.6, 0.2],
        [0.1, 0.8, 0.1],
        [0.1, 0.2, 0.7],
    ])

    ev = evaluate_directional_predictions(y_true, y_pred, y_prob=y_prob, classes=[-1, 0, 1])
    assert ev["n_samples"] == 6
    assert 0.0 <= ev["accuracy"] <= 1.0
    assert 0.0 <= ev["balanced_accuracy"] <= 1.0
    assert ev["log_loss"] is not None and ev["log_loss"] > 0
    assert ev["brier_score"] is not None and ev["brier_score"] > 0
    assert ev["active_coverage_pct"] == (4 / 6) * 100.0


def test_evaluate_directional_missing_classes_no_silent_zero():
    """Undefined precision/recall for unpredicted classes must return NaN, not silent 0.0."""
    y_true = np.array([1, 1, 1, 1])
    y_pred = np.array([1, 1, 1, 1])

    ev = evaluate_directional_predictions(y_true, y_pred, classes=[-1, 0, 1])
    assert ev["accuracy"] == 1.0
    # Class -1 and Class 0 have zero support and zero predictions
    assert math.isnan(ev["per_class_precision"][-1])
    assert math.isnan(ev["per_class_recall"][-1])
    assert math.isnan(ev["per_class_f1"][-1])
    assert math.isnan(ev["per_class_precision"][0])

    # Macro metrics must be computed from valid classes only (not collapsed to 0)
    assert ev["macro_precision"] == 1.0
    assert ev["macro_recall"] == 1.0
    assert ev["macro_f1"] == 1.0


def test_evaluate_directional_invalid_inputs():
    """Mismatched shapes or empty arrays must raise ValueError."""
    with pytest.raises(ValueError, match="Length mismatch"):
        evaluate_directional_predictions([1, -1], [1])

    with pytest.raises(ValueError, match="empty"):
        evaluate_directional_predictions([], [])


# ==============================================================================
# 5. Walk-Forward Chronology & Purge Gap Tests
# ==============================================================================

def test_walk_forward_classification_slices_chronology_and_purge():
    """Walk-forward slices must maintain expanding training and exact purge gaps."""
    n_samples = 300
    min_train = 100
    n_splits = 5
    purge_gap = 2

    slices = make_walk_forward_classification_slices(
        n_samples=n_samples,
        min_train_size=min_train,
        n_splits=n_splits,
        purge_gap=purge_gap,
    )

    assert len(slices) == n_splits

    for i, (tr_s, tr_e, val_s, val_e) in enumerate(slices):
        assert tr_s == 0
        # Purge gap assertion: exactly purge_gap rows between train end and val start
        assert val_s - tr_e == purge_gap
        assert val_e > val_s

        if i > 0:
            # Training window must strictly expand
            prev_tr_e = slices[i - 1][1]
            assert tr_e > prev_tr_e
            # Next train end includes previous validation window
            assert tr_e == slices[i - 1][3]


def test_walk_forward_reports_a_fold_that_could_not_be_trained(monkeypatch):
    """A fold whose training fails is left out of the average; that used to leave no trace."""
    from models import directional_classification as dc

    class FailsOnce(LogisticRegressionDirectionalPredictor):
        calls = 0

        def fit(self, *a, **k):
            FailsOnce.calls += 1
            if FailsOnce.calls == 1:
                raise ValueError("one class only")
            return super().fit(*a, **k)

    warnings_seen = []
    monkeypatch.setattr(dc._log, "warning", lambda msg, *args: warnings_seen.append(msg % args))
    rng = np.random.default_rng(1)
    X, y = rng.normal(size=(200, 3)), rng.integers(-1, 2, size=200)
    res = walk_forward_classification(X, y, lambda: FailsOnce(random_state=42), n_splits=3)
    assert (res.n_folds, res.n_folds_requested) == (2, 3)
    assert len(warnings_seen) == 1 and "fold 1 of 3" in warnings_seen[0] and "one class only" in warnings_seen[0]


def test_walk_forward_classification_no_data_leakage():
    """Validates that scalers and model fits do not leak future information across folds."""
    df = fixture_bars(n=200, seed=42)
    ds = prepare_directional_classification_data(df, threshold=0.001, as_dataset=True)

    X_full = np.vstack([ds.X_train, ds.X_test])
    y_full = np.concatenate([ds.y_train, ds.y_test])
    dates_full = ds.feature_dates_train.append(ds.feature_dates_test)
    tgt_dates_full = ds.target_dates_train.append(ds.target_dates_test)

    wf_res = walk_forward_classification(
        X=X_full,
        y=y_full,
        model_factory=lambda: LogisticRegressionDirectionalPredictor(random_state=42),
        dates=dates_full,
        target_dates=tgt_dates_full,
        n_splits=3,
        purge_gap=1,
    )

    assert wf_res.n_folds == 3
    assert not math.isnan(wf_res.mean_accuracy)
    assert not math.isnan(wf_res.mean_balanced_accuracy)

    # Date monotonicity check
    for fold in wf_res.folds:
        assert fold.val_start_date > fold.train_end_date
        assert fold.val_target_realization_date > fold.val_start_date


# ==============================================================================
# 6. Model Comparison & Backward Compatibility Tests
# ==============================================================================

def test_compare_directional_models_engine():
    """Standardized multi-model comparison engine evaluates all candidates on identical test set."""
    df = fixture_bars(n=200, seed=42)
    ds = prepare_directional_classification_data(df, threshold=0.001, as_dataset=True)

    comp = compare_directional_models(
        X_train=ds.X_train,
        y_train=ds.y_train,
        X_test=ds.X_test,
        y_test=ds.y_test,
        raw_returns_train=ds.raw_returns_train,
        raw_returns_test=ds.raw_returns_test,
        threshold=ds.threshold,
        feature_names=ds.feature_names,
    )

    expected_models = {"majority_class", "logistic_regression", "random_forest", "ridge_rule", "elastic_net_rule"}
    assert expected_models.issubset(set(comp.keys()))

    for name, res in comp.items():
        assert "accuracy" in res
        assert "balanced_accuracy" in res
        assert "macro_f1" in res
        assert res["n_samples"] == len(ds.y_test)


def test_p1_2_backward_compatibility():
    """Phase P1.2 regression pipeline remains fully intact and unchanged."""
    df = fixture_bars(n=150, seed=42)
    X_train, X_test, y_train, y_test, feats, dates_test, t_dates_test, bp_test = prepare_log_return_regression_data(df)

    res = compare_log_return_models(
        X_train=X_train,
        y_train=y_train,
        X_test=X_test,
        y_test=y_test,
        base_prices_test=bp_test,
        feature_names=feats,
        purge_gap=1,
    )

    assert "zero_return" in res
    assert "historical_mean" in res
    assert "ridge_cv" in res
    assert "elastic_net_cv" in res
    assert res["zero_return"]["return_rmse"] > 0
