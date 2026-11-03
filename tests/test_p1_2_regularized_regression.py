"""
tests/test_p1_2_regularized_regression.py
-----------------------------------------
Dedicated unit test suite for Phase P1.2:
  - Zero-Return baseline
  - Historical Mean-Return baseline
  - Naive Persistence baseline
  - RidgeCV with chronological TimeSeriesSplit
  - ElasticNetCV with chronological TimeSeriesSplit
  - Training-only scaling and leak-free hyperparameter selection
  - Base price alignment and price reconstruction
  - Negative out-of-sample R^2 preservation
  - Constant feature handling
  - Missing and invalid data rejection
  - Multi-model fair comparison engine
"""

import math
import numpy as np
import pandas as pd
import pytest

import data_loader
from data_loader import (
    reconstruct_price_from_log_return,
    prepare_log_return_regression_data,
    STATIONARY_LR_FEATURE_COLUMNS,
)
from models.regularized_regression import (
    BaseLogReturnEstimator,
    ZeroReturnBaseline,
    HistoricalMeanReturnBaseline,
    NaivePersistenceBaseline,
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    compare_log_return_models,
)
from models.linear_regression_model import get_regression_predictor, LinearRegressionPredictor
from tests.v17_helpers import fixture_bars


# ==============================================================================
# 1. Baseline Forecasters
# ==============================================================================

def test_zero_return_baseline_predictions():
    """ZeroReturnBaseline must predict exactly 0.0 return and preserve base price."""
    baseline = ZeroReturnBaseline()
    X_train = np.ones((20, 5))
    y_train = np.array([0.01, -0.01] * 10)
    baseline.fit(X_train, y_train)

    X_test = np.ones((5, 5))
    base_prices = np.array([100.0, 105.0, 102.0, 110.0, 108.0])

    preds_ret = baseline.predict_log_return(X_test)
    assert np.array_equal(preds_ret, np.zeros(5))

    preds_price = baseline.predict_price(X_test, base_prices)
    assert np.array_equal(preds_price, base_prices)

    pred_ret_next, pred_px_next = baseline.predict_next(np.ones(5), 150.0)
    assert pred_ret_next == 0.0
    assert pred_px_next == 150.0


def test_historical_mean_baseline_predictions():
    """HistoricalMeanReturnBaseline must predict the mean of y_train exclusively."""
    baseline = HistoricalMeanReturnBaseline()
    X_train = np.ones((5, 2))
    y_train = np.array([0.01, 0.02, 0.03, 0.01, 0.03])
    expected_mean = float(np.mean(y_train))  # 0.02

    baseline.fit(X_train, y_train)
    assert pytest.approx(expected_mean, abs=1e-12) == baseline.mean_return_

    X_test = np.ones((3, 2))
    preds_ret = baseline.predict_log_return(X_test)
    expected_preds = np.full(3, expected_mean)
    assert np.allclose(preds_ret, expected_preds)

    base_prices = np.array([100.0, 200.0, 50.0])
    preds_price = baseline.predict_price(X_test, base_prices)
    expected_prices = base_prices * np.exp(expected_mean)
    assert np.allclose(preds_price, expected_prices)

    # predict_next
    ret_next, px_next = baseline.predict_next(np.ones(2), 100.0)
    assert pytest.approx(expected_mean, abs=1e-12) == ret_next
    assert pytest.approx(100.0 * math.exp(expected_mean), abs=1e-12) == px_next


def test_naive_persistence_baseline():
    """NaivePersistenceBaseline must match ZeroReturnBaseline behavior."""
    pers = NaivePersistenceBaseline()
    pers.fit(np.ones((10, 2)), np.zeros(10))
    assert pers.is_fitted
    assert pers.model_type == "naive_persistence"
    assert np.array_equal(pers.predict(np.ones((3, 2))), np.zeros(3))


# ==============================================================================
# 2. Regularized Estimators (RidgeCV & ElasticNetCV)
# ==============================================================================

def test_ridge_cv_training_and_alpha_selection():
    """RidgeLogReturnPredictor must train via TimeSeriesSplit and select an alpha."""
    rng = np.random.default_rng(42)
    N, D = 80, 5
    X = rng.normal(0, 1, (N, D))
    true_beta = np.array([0.05, -0.03, 0.0, 0.01, 0.0])
    y = X @ true_beta + rng.normal(0, 0.01, N)

    ridge = RidgeLogReturnPredictor(alphas=np.logspace(-3, 3, 20), cv_splits=3, purge_gap=1)
    ridge.fit(X, y, feature_names=[f"feat_{i}" for i in range(D)])

    assert ridge.is_fitted
    assert ridge.selected_alpha_ is not None
    assert ridge.selected_alpha_ in ridge.alphas
    assert ridge.coef_ is not None
    assert len(ridge.coef_) == D
    assert len(ridge.coefficients()) == D

    preds = ridge.predict_log_return(X[:5])
    assert len(preds) == 5
    assert np.all(np.isfinite(preds))


def test_elastic_net_cv_training_and_hyperparameters():
    """ElasticNetLogReturnPredictor must select alpha and l1_ratio deterministically."""
    rng = np.random.default_rng(123)
    N, D = 80, 6
    X = rng.normal(0, 1, (N, D))
    true_beta = np.array([0.08, 0.0, 0.0, -0.05, 0.0, 0.0])
    y = X @ true_beta + rng.normal(0, 0.01, N)

    enet = ElasticNetLogReturnPredictor(
        l1_ratio=[0.1, 0.5, 0.9],
        alphas=20,
        cv_splits=3,
        purge_gap=1,
        random_state=42,
    )
    enet.fit(X, y, feature_names=[f"f_{i}" for i in range(D)])

    assert enet.is_fitted
    assert enet.selected_alpha_ is not None
    assert enet.selected_l1_ratio_ is not None
    assert enet.selected_l1_ratio_ in [0.1, 0.5, 0.9]
    assert len(enet.coef_) == D
    assert isinstance(enet.convergence_warning, bool)


# ==============================================================================
# 3. Leakage Prevention and Training-Only Scaling
# ==============================================================================

def test_training_only_scaling_isolation():
    """Modifying or corrupting X_test must NOT change the fitted scaler parameters."""
    rng = np.random.default_rng(999)
    X_train = rng.normal(10.0, 2.0, (50, 4))
    y_train = rng.normal(0.001, 0.02, 50)

    model = RidgeLogReturnPredictor()
    model.fit(X_train, y_train)

    train_scaler_mean = model.scaler.mean_.copy()
    train_scaler_var = model.scaler.var_.copy()

    # Create extreme corrupted test observations
    X_test_clean = rng.normal(10.0, 2.0, (20, 4))
    X_test_corrupted = X_test_clean * 1000.0  # massive shock

    # Predicting on either test set MUST NOT alter model scaler
    _ = model.predict(X_test_clean)
    assert np.array_equal(model.scaler.mean_, train_scaler_mean)
    assert np.array_equal(model.scaler.var_, train_scaler_var)

    _ = model.predict(X_test_corrupted)
    assert np.array_equal(model.scaler.mean_, train_scaler_mean)
    assert np.array_equal(model.scaler.var_, train_scaler_var)


def test_hyperparameter_selection_without_test_leakage():
    """Modifying future test outcomes must NOT affect alpha selection or coefficients."""
    rng = np.random.default_rng(777)
    X_train = rng.normal(0, 1, (60, 4))
    y_train = rng.normal(0, 0.02, 60)

    model_1 = RidgeLogReturnPredictor(alphas=np.logspace(-2, 2, 10))
    model_1.fit(X_train, y_train)

    alpha_1 = model_1.selected_alpha_
    coef_1 = model_1.coef_.copy()

    # Now evaluate on test data 1 vs test data 2
    X_test_1 = rng.normal(0, 1, (15, 4))
    y_test_1 = rng.normal(0, 0.02, 15)
    base_px_1 = np.full(15, 100.0)

    eval_1 = model_1.evaluate(X_test_1, y_test_1, base_px_1, y_train=y_train)

    # Completely different test labels (extreme drift)
    y_test_2 = y_test_1 + 50.0  # huge shock
    eval_2 = model_1.evaluate(X_test_1, y_test_2, base_px_1, y_train=y_train)

    # Model parameters MUST remain bit-for-bit identical
    assert model_1.selected_alpha_ == alpha_1
    assert np.array_equal(model_1.coef_, coef_1)
    # But evaluation metrics correctly reflect the shock
    assert eval_2["return_rmse"] > eval_1["return_rmse"]


# ==============================================================================
# 4. Out-of-Sample Metrics, Directional Accuracy & Reconstruction
# ==============================================================================

def test_negative_out_of_sample_r2_preservation():
    """A poor model must produce and preserve a negative OOS R^2 without truncation."""
    X_train = np.ones((30, 2))
    y_train = np.full(30, 0.01)

    model = HistoricalMeanReturnBaseline()
    model.fit(X_train, y_train)  # mean is +0.01

    # In test set, actual returns are heavily negative (-0.05)
    # But suppose an adversarial model predicts +0.10 (opposite direction)
    class AdversarialModel(BaseLogReturnEstimator):
        def __init__(self):
            super().__init__()
            self.is_fitted = True
        def fit(self, X, y, feature_names=None): pass
        def predict_log_return(self, X): return np.full(len(X), 0.10)

    adv_model = AdversarialModel()
    y_test = np.full(10, -0.05)
    base_prices = np.full(10, 100.0)

    eval_res = adv_model.evaluate(np.ones((10, 2)), y_test, base_prices, y_train=y_train)

    # Benchmark MSE (relative to train mean +0.01): (-0.05 - 0.01)^2 = (-0.06)^2 = 0.0036
    # Model MSE: (-0.05 - 0.10)^2 = (-0.15)^2 = 0.0225
    # R^2_OOS = 1 - (0.0225 / 0.0036) = 1 - 6.25 = -5.25
    assert eval_res["oos_r2"] is not None
    assert pytest.approx(-5.25, abs=1e-6) == eval_res["oos_r2"]
    assert eval_res["oos_r2"] < 0.0


def test_base_price_alignment_and_price_reconstruction():
    """Verify price reconstruction from return predictions on actual data loader output."""
    df = fixture_bars(n=120, seed=55)
    (
        X_train,
        X_test,
        y_train,
        y_test,
        feat_cols,
        dates_test,
        tgt_dates_test,
        base_prices_test,
    ) = prepare_log_return_regression_data(df, split_ratio=0.8)

    ridge = RidgeLogReturnPredictor(cv_splits=3)
    ridge.fit(X_train, y_train, feature_names=feat_cols)

    eval_dict = ridge.evaluate(X_test, y_test, base_prices_test, y_train=y_train)

    # Reconstructed prices must equal base_prices * exp(predictions_return)
    expected_pred_px = base_prices_test * np.exp(eval_dict["predictions_return"])
    np.testing.assert_allclose(eval_dict["predictions_price"], expected_pred_px, rtol=1e-12)

    # Actual prices must equal base_prices * exp(y_test)
    expected_actual_px = base_prices_test * np.exp(y_test)
    np.testing.assert_allclose(eval_dict["actual_prices"], expected_actual_px, rtol=1e-12)

    # Next-day prediction
    latest_feats, latest_close, latest_dt = data_loader.build_latest_stationary_feature_row(df)
    ret_next, px_next = ridge.predict_next(latest_feats, latest_close)
    assert np.isfinite(ret_next)
    assert np.isfinite(px_next)
    assert pytest.approx(latest_close * math.exp(ret_next), abs=1e-10) == px_next


# ==============================================================================
# 5. Robustness: Constant Features & Invalid Data Handling
# ==============================================================================

def test_constant_features_handled_safely():
    """Constant features (std == 0) must not cause division by zero or NaN."""
    N = 40
    X_train = np.ones((N, 3))  # all constant features
    X_train[:, 1] = np.arange(N)  # feature 1 has variance
    y_train = np.random.normal(0, 0.01, N)

    ridge = RidgeLogReturnPredictor(cv_splits=2)
    ridge.fit(X_train, y_train)
    preds = ridge.predict(X_train[:5])
    assert np.all(np.isfinite(preds))

    enet = ElasticNetLogReturnPredictor(cv_splits=2, random_state=42)
    enet.fit(X_train, y_train)
    preds_enet = enet.predict(X_train[:5])
    assert np.all(np.isfinite(preds_enet))


def test_missing_and_invalid_data_rejection():
    """NaN, Inf, or empty arrays must be rejected explicitly."""
    ridge = RidgeLogReturnPredictor()

    # 1. Non-finite in X_train
    with pytest.raises(ValueError, match="non-finite"):
        ridge.fit(np.array([[1.0, np.nan], [2.0, 3.0]] * 10), np.zeros(20))

    # 2. Non-finite in y_train
    with pytest.raises(ValueError, match="non-finite"):
        ridge.fit(np.ones((20, 2)), np.array([0.0] * 19 + [np.inf]))

    # 3. Predict before fit
    fresh_ridge = RidgeLogReturnPredictor()
    with pytest.raises(RuntimeError, match="must be trained"):
        fresh_ridge.predict(np.ones((5, 2)))

    # 4. Length mismatch
    with pytest.raises(ValueError, match="must match"):
        ridge.fit(np.ones((25, 2)), np.zeros(20))


# ==============================================================================
# 6. Fair Multi-Model Comparison Engine
# ==============================================================================

def test_compare_log_return_models_comprehensive():
    """compare_log_return_models evaluates all models on identical data."""
    df = fixture_bars(n=100, seed=1234)
    (
        X_train,
        X_test,
        y_train,
        y_test,
        feat_cols,
        _,
        _,
        base_prices_test,
    ) = prepare_log_return_regression_data(df, split_ratio=0.8)

    comparison = compare_log_return_models(
        X_train=X_train,
        y_train=y_train,
        X_test=X_test,
        y_test=y_test,
        base_prices_test=base_prices_test,
        feature_names=feat_cols,
    )

    required_models = ["zero_return", "historical_mean", "ridge_cv", "elastic_net_cv"]
    for m in required_models:
        assert m in comparison
        res = comparison[m]
        assert "return_mae" in res
        assert "return_rmse" in res
        assert "return_directional_accuracy" in res
        assert "price_mae" in res
        assert "price_rmse" in res
        assert "oos_r2" in res
        assert "improvement_vs_zero_pct" in res
        assert "improvement_vs_mean_pct" in res
        assert len(res["predictions_return"]) == len(y_test)
        assert len(res["predictions_price"]) == len(y_test)

    # Mathematical Invariants:
    # ZeroReturnBaseline must have 0% improvement over zero return
    assert pytest.approx(0.0, abs=1e-10) == comparison["zero_return"]["improvement_vs_zero_pct"]
    assert pytest.approx(0.0, abs=1e-10) == comparison["zero_return"]["oos_r2_zero"]

    # HistoricalMeanReturnBaseline must have 0% improvement over historical mean
    assert pytest.approx(0.0, abs=1e-10) == comparison["historical_mean"]["improvement_vs_mean_pct"]
    assert pytest.approx(0.0, abs=1e-10) == comparison["historical_mean"]["oos_r2"]


def test_factory_function_get_regression_predictor():
    """get_regression_predictor must correctly dispatch to modern or legacy classes."""
    # Modern log-return models
    r_model = get_regression_predictor(target_mode="log_return", model_type="ridge")
    assert isinstance(r_model, RidgeLogReturnPredictor)

    e_model = get_regression_predictor(target_mode="log_return", model_type="elastic_net")
    assert isinstance(e_model, ElasticNetLogReturnPredictor)

    z_model = get_regression_predictor(target_mode="log_return", model_type="zero_return")
    assert isinstance(z_model, ZeroReturnBaseline)

    m_model = get_regression_predictor(target_mode="log_return", model_type="historical_mean")
    assert isinstance(m_model, HistoricalMeanReturnBaseline)

    # Legacy price model
    legacy_model = get_regression_predictor(target_mode="price")
    assert isinstance(legacy_model, LinearRegressionPredictor)

    # Error handling
    with pytest.raises(ValueError, match="Unknown target mode"):
        get_regression_predictor(target_mode="invalid")

    with pytest.raises(ValueError, match="Unknown regularized regression model type"):
        get_regression_predictor(target_mode="log_return", model_type="unknown")


# ==============================================================================
# 7. Remediation Suite (Phase P1.2.1): Purge Semantics, Directional Accuracy,
#    Benchmark Reproducibility, Factory Polymorphism & Baseline Equivalence
# ==============================================================================

def test_cv_purge_semantics_and_target_boundary_isolation():
    """Verify that TimeSeriesSplit purge gap isolates training target realization from validation features."""
    from sklearn.model_selection import TimeSeriesSplit

    N = 100
    purge_gap = 1
    n_splits = 4
    cv = TimeSeriesSplit(n_splits=n_splits, gap=purge_gap)

    # In our alignment: row i has features observed at date t_i, and target realized at t_{i+1}
    for fold, (train_idx, val_idx) in enumerate(cv.split(np.zeros((N, 2)))):
        max_train_idx = train_idx[-1]
        min_val_idx = val_idx[0]
        # With purge_gap = 1: min_val_idx must be at least max_train_idx + 2
        # Training target for max_train_idx is realized at time index max_train_idx + 1
        # First validation row min_val_idx has features observed at min_val_idx >= max_train_idx + 2
        assert min_val_idx >= max_train_idx + 1 + purge_gap
        # Guarantee: training target realization index < validation feature observation index
        train_target_realization_idx = max_train_idx + 1
        val_feature_observation_idx = min_val_idx
        assert train_target_realization_idx < val_feature_observation_idx


def test_legitimate_historical_feature_overlap_is_preserved():
    """Technical features looking backwards into known history at prediction time do not fail or leak."""
    df = fixture_bars(n=60, seed=123)
    (
        X_train,
        X_test,
        y_train,
        y_test,
        feat_cols,
        _,
        _,
        base_prices_test,
    ) = prepare_log_return_regression_data(df, split_ratio=0.8)

    # 10-day rolling indicators in X_test use historical prices from the end of the train set.
    # Model should fit and predict cleanly with finite outputs.
    ridge = RidgeLogReturnPredictor(purge_gap=1)
    ridge.fit(X_train, y_train, feature_names=feat_cols)
    preds = ridge.predict_log_return(X_test)
    assert np.all(np.isfinite(preds))
    assert len(preds) == len(y_test)


def test_zero_return_neutral_directional_accuracy_is_nan():
    """ZeroReturnBaseline produces neutral forecasts and must report directional accuracy as NaN."""
    zero = ZeroReturnBaseline()
    zero.fit(np.ones((20, 3)), np.zeros(20))

    X_test = np.ones((10, 3))
    # Realized returns have active positive and negative moves
    y_test = np.array([0.01, -0.02, 0.015, -0.005, 0.02, -0.01, 0.03, -0.02, 0.01, -0.01])
    base_prices = np.full(10, 100.0)

    eval_dict = zero.evaluate(X_test, y_test, base_prices)
    # Neutral forecast must not be penalized with 0.00% directional accuracy
    assert math.isnan(eval_dict["return_directional_accuracy"])
    assert math.isnan(eval_dict["price_directional_accuracy"])


def test_mixed_neutral_and_active_directional_accuracy():
    """Directional accuracy on mixed forecasts evaluates strictly across active predictions."""
    class MixedModel(BaseLogReturnEstimator):
        def __init__(self):
            super().__init__()
            self.is_fitted = True
        def fit(self, X, y, feature_names=None): pass
        def predict_log_return(self, X):
            # 2 positive (+0.02), 2 negative (-0.02), 2 neutral (0.0)
            return np.array([0.02, 0.02, -0.02, -0.02, 0.0, 0.0])

    model = MixedModel()
    # Realized returns:
    # 0: +0.01 (match positive)
    # 1: -0.01 (mismatch positive)
    # 2: -0.01 (match negative)
    # 3: +0.01 (mismatch negative)
    # 4: +0.01 (neutral forecast)
    # 5: -0.01 (neutral forecast)
    y_test = np.array([0.01, -0.01, -0.01, 0.01, 0.01, -0.01])
    base_prices = np.full(6, 100.0)

    eval_dict = model.evaluate(np.ones((6, 2)), y_test, base_prices)
    # 4 active predictions: 2 correct, 2 incorrect -> 2 / 4 = 50.0%
    assert eval_dict["return_directional_accuracy"] == pytest.approx(50.0, abs=1e-6)


def test_benchmark_reproducible_price_metrics():
    """Verify that empirical benchmark produces exact verified price error metrics."""
    df = fixture_bars(n=300, seed=42)
    (
        X_train,
        X_test,
        y_train,
        y_test,
        feat_cols,
        _,
        _,
        base_prices_test,
    ) = prepare_log_return_regression_data(df, split_ratio=0.8)

    results = compare_log_return_models(
        X_train=X_train,
        y_train=y_train,
        X_test=X_test,
        y_test=y_test,
        base_prices_test=base_prices_test,
        feature_names=feat_cols,
    )

    # Exact reproduced price metrics from independent audit:
    assert pytest.approx(0.8982, abs=1e-3) == results["zero_return"]["price_mae"]
    assert pytest.approx(1.1918, abs=1e-3) == results["zero_return"]["price_rmse"]

    assert pytest.approx(0.8988, abs=1e-3) == results["historical_mean"]["price_mae"]
    assert pytest.approx(1.1923, abs=1e-3) == results["historical_mean"]["price_rmse"]

    assert pytest.approx(0.8979, abs=1e-3) == results["elastic_net_cv"]["price_mae"]
    assert pytest.approx(1.1938, abs=1e-3) == results["elastic_net_cv"]["price_rmse"]

    assert pytest.approx(0.9079, abs=1e-3) == results["ridge_cv"]["price_mae"]
    assert pytest.approx(1.2187, abs=1e-3) == results["ridge_cv"]["price_rmse"]

    # Directional accuracy for zero_return must be NaN
    assert math.isnan(results["zero_return"]["return_directional_accuracy"])


def test_factory_interface_polymorphism_and_adapters():
    """Verify that both legacy and modern predictors support train() and fit() aliases."""
    # 1. Legacy LinearRegressionPredictor supports both train() and fit()
    lr = get_regression_predictor(target_mode="price")
    X = np.ones((20, 3))
    y = np.linspace(100.0, 110.0, 20)

    lr.fit(X, y)
    assert lr.is_fitted
    p1 = lr.predict(X[:5])
    assert len(p1) == 5

    lr2 = get_regression_predictor(target_mode="price")
    lr2.train(X, y)
    assert lr2.is_fitted
    p2 = lr2.predict(X[:5])
    assert np.array_equal(p1, p2)

    # 2. Modern RidgeLogReturnPredictor supports both fit() and train()
    ridge = get_regression_predictor(target_mode="log_return", model_type="ridge")
    y_ret = np.random.normal(0, 0.01, 20)
    ridge.train(X, y_ret)
    assert ridge.is_fitted
    r_preds = ridge.predict(X[:5])
    assert len(r_preds) == 5

    # 3. Predict_next signatures
    next_px_legacy = lr.predict_next(np.ones(3))
    assert isinstance(next_px_legacy, float)

    next_ret, next_px_modern = ridge.predict_next(np.ones(3), 150.0)
    assert isinstance(next_ret, float)
    assert isinstance(next_px_modern, float)


def test_naive_persistence_baseline_equivalence():
    """NaivePersistenceBaseline must be mathematically equivalent to ZeroReturnBaseline."""
    zero = ZeroReturnBaseline()
    pers = NaivePersistenceBaseline()

    assert issubclass(NaivePersistenceBaseline, ZeroReturnBaseline)

    X_train = np.ones((15, 3))
    y_train = np.random.normal(0, 0.01, 15)
    zero.fit(X_train, y_train)
    pers.fit(X_train, y_train)

    X_test = np.ones((5, 3))
    base_prices = np.array([100.0, 105.0, 110.0, 95.0, 102.0])
    y_test = np.random.normal(0, 0.01, 5)

    # Predictions in return space are identical zeros
    np.testing.assert_array_equal(zero.predict_log_return(X_test), pers.predict_log_return(X_test))
    np.testing.assert_array_equal(zero.predict(X_test), np.zeros(5))
    np.testing.assert_array_equal(pers.predict(X_test), np.zeros(5))

    # Reconstructed prices are identical to base prices P_hat(t+1) = P(t)
    np.testing.assert_array_equal(zero.predict_price(X_test, base_prices), base_prices)
    np.testing.assert_array_equal(pers.predict_price(X_test, base_prices), base_prices)

    # Evaluation results match exactly
    ev_zero = zero.evaluate(X_test, y_test, base_prices)
    ev_pers = pers.evaluate(X_test, y_test, base_prices)

    assert ev_zero["return_mae"] == ev_pers["return_mae"]
    assert ev_zero["return_rmse"] == ev_pers["return_rmse"]
    assert ev_zero["price_mae"] == ev_pers["price_mae"]
    assert ev_zero["price_rmse"] == ev_pers["price_rmse"]
    assert math.isnan(ev_zero["return_directional_accuracy"])
    assert math.isnan(ev_pers["return_directional_accuracy"])

