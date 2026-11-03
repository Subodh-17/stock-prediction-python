"""
models/regularized_regression.py
---------------------------------
Phase P1.2: Statistically defensible log-return regression pipeline and naive baselines.

Implements:
  - RidgeLogReturnPredictor (RidgeCV with chronological time-series cross-validation)
  - ElasticNetLogReturnPredictor (ElasticNetCV with chronological time-series cross-validation)
  - ZeroReturnBaseline (naive persistence benchmark: r_hat = 0, P_hat = P_t)
  - HistoricalMeanReturnBaseline (in-sample training mean benchmark: r_hat = mean(y_train))
  - NaivePersistenceBaseline (counterpart alias to ZeroReturnBaseline)
  - compare_log_return_models (fair multi-model evaluation engine with out-of-sample R^2)

Key Design Rules:
  - Models strictly predict stationary log returns: r(t+1) = ln(P(t+1) / P(t)).
  - All preprocessing (StandardScaler) is fit EXCLUSIVELY on training data.
  - Hyperparameter selection uses chronological TimeSeriesSplit with temporal purge gaps.
  - Evaluates models on identical out-of-sample test dates and base prices.
  - Converts return predictions back to nominal price using reconstruct_price_from_log_return().
  - Preserves negative out-of-sample R^2 without truncation.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional, Tuple, Union
import warnings

import numpy as np
import pandas as pd
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import ElasticNetCV, RidgeCV
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

import data_loader
from data_loader import (
    reconstruct_price_from_log_return,
    STATIONARY_LR_FEATURE_COLUMNS,
    VALID_TARGET_TYPES,
)
import metrics_utils


# ==============================================================================
# Base Estimator Class
# ==============================================================================

class BaseLogReturnEstimator(ABC):
    """Abstract base class for all log-return predictors and baselines."""

    def __init__(self, target_type: Optional[str] = None):
        self.is_fitted: bool = False
        self.feature_names: Optional[List[str]] = None
        self.model_type: str = "base"
        self.target_type: Optional[str] = target_type
        self.target_type_: Optional[str] = target_type

    @abstractmethod
    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        """Fits the model exclusively using training data."""
        pass

    def train(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        """Compatibility alias for fit(), enabling polymorphic interface with LinearRegressionPredictor."""
        return self.fit(X_train, y_train, feature_names=feature_names, target_type=target_type)

    @abstractmethod
    def predict_log_return(self, X: np.ndarray) -> np.ndarray:
        """Predicts 1-step forward log returns r_hat_{t+1}."""
        pass

    def predict(self, X: np.ndarray) -> np.ndarray:
        """Alias for predict_log_return to satisfy standard scikit-learn interface."""
        return self.predict_log_return(X)

    def predict_price(
        self,
        X: np.ndarray,
        base_prices: Union[float, np.ndarray, pd.Series, list],
    ) -> Union[float, np.ndarray]:
        """
        Reconstructs nominal price predictions P_hat_{t+1} = P_t * exp(r_hat_{t+1})
        using the known base price P_t observed at time t.
        """
        pred_returns = self.predict_log_return(X)
        return reconstruct_price_from_log_return(base_prices, pred_returns)

    def predict_next(
        self,
        latest_features: np.ndarray,
        latest_base_price: float,
    ) -> Tuple[float, float]:
        """
        Predicts tomorrow's log return and price from today's finalized feature row.
        Returns: (predicted_log_return, predicted_price)
        """
        feats_2d = np.asarray(latest_features, dtype=float).reshape(1, -1)
        pred_ret = float(self.predict_log_return(feats_2d)[0])
        pred_px = float(reconstruct_price_from_log_return(latest_base_price, pred_ret))
        return pred_ret, pred_px

    def evaluate(
        self,
        X_test: np.ndarray,
        y_test: np.ndarray,
        base_prices_test: np.ndarray,
        y_train: Optional[np.ndarray] = None,
    ) -> Dict[str, Any]:
        """
        Evaluates out-of-sample forecasting performance against actual test observations.
        """
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before evaluation.")

        X_t = np.asarray(X_test, dtype=float)
        y_t = np.asarray(y_test, dtype=float).ravel()
        bp_t = np.asarray(base_prices_test, dtype=float).ravel()

        if len(X_t) != len(y_t) or len(y_t) != len(bp_t):
            raise ValueError(
                f"Length mismatch: len(X_test)={len(X_t)}, len(y_test)={len(y_t)}, len(base_prices)={len(bp_t)}"
            )
        if len(y_t) < 1:
            raise ValueError("Evaluation test set is empty.")

        # 1. Return predictions
        pred_returns = self.predict_log_return(X_t)
        return_err = y_t - pred_returns
        return_mae = float(np.mean(np.abs(return_err)))
        return_rmse = float(np.sqrt(np.mean(return_err ** 2)))

        # Return directional accuracy: percentage of test days where predicted return sign matches realized return sign
        actual_sign = np.sign(y_t)
        pred_sign = np.sign(pred_returns)

        # Identification of active vs neutral forecasts:
        # A forecast of exactly 0.0 (or zero return) represents a market-neutral / uncommitted stance,
        # not an active directional call (up or down). When a model produces exclusively neutral
        # predictions (e.g. ZeroReturnBaseline), directional accuracy is reported as NaN rather
        # than falsely penalizing lack of conviction as 0.00% correct. When predictions are mixed,
        # directional accuracy is evaluated strictly across active (non-zero) predictions.
        active_mask = (pred_sign != 0)
        n_active = int(np.sum(active_mask))
        if n_active == 0:
            return_directional_accuracy = float("nan")
        else:
            active_matches = np.sum((actual_sign == pred_sign) & active_mask)
            return_directional_accuracy = float(active_matches) / n_active * 100.0

        # 2. Price reconstruction and price metrics
        actual_prices = bp_t * np.exp(y_t)
        pred_prices = reconstruct_price_from_log_return(bp_t, pred_returns)
        price_err = actual_prices - pred_prices
        price_mae = float(np.mean(np.abs(price_err)))
        price_rmse = float(np.sqrt(np.mean(price_err ** 2)))
        price_mape = float(metrics_utils.safe_mape(actual_prices, pred_prices))
        if n_active == 0:
            price_directional_accuracy = float("nan")
        else:
            price_directional_accuracy = float(metrics_utils.directional_accuracy(actual_prices, pred_prices))

        # 3. Out-of-sample R^2 relative to training mean benchmark (Campbell & Thompson 2008)
        # R^2_OOS = 1 - sum((y_test - y_pred)^2) / sum((y_test - mean(y_train))^2)
        oos_r2: Optional[float] = None
        if y_train is not None and len(y_train) > 0:
            train_mean = float(np.mean(y_train))
            denom = float(np.sum((y_t - train_mean) ** 2))
            if denom > 1e-15:
                num = float(np.sum(return_err ** 2))
                oos_r2 = 1.0 - (num / denom)

        # 4. Out-of-sample R^2 relative to Zero-Return benchmark
        # R^2_zero = 1 - sum((y_test - y_pred)^2) / sum(y_test^2)
        denom_zero = float(np.sum(y_t ** 2))
        oos_r2_zero = (1.0 - float(np.sum(return_err ** 2)) / denom_zero) if denom_zero > 1e-15 else None

        return {
            "model_type": self.model_type,
            "target_type": self.target_type_ or self.target_type or "log_return",
            "n_test_samples": len(y_t),
            "return_mae": return_mae,
            "return_rmse": return_rmse,
            "return_directional_accuracy": return_directional_accuracy,
            "price_mae": price_mae,
            "price_rmse": price_rmse,
            "price_mape": price_mape,
            "price_directional_accuracy": price_directional_accuracy,
            "oos_r2": oos_r2,
            "oos_r2_zero": oos_r2_zero,
            "predictions_return": pred_returns,
            "predictions_price": pred_prices,
            "actual_prices": actual_prices,
        }


# ==============================================================================
# Baseline Forecasters
# ==============================================================================

class ZeroReturnBaseline(BaseLogReturnEstimator):
    """
    Zero-Return Baseline Forecaster:
        r_hat(t+1) = 0.0
        P_hat(t+1) = P(t) * exp(0.0) = P(t)

    Mathematical Equivalence to Price Persistence:
      In stationary log-return space, assuming zero expected change (r_hat(t+1) = 0.0)
      maps through exact price reconstruction to predicting today's closing price
      persists into tomorrow (P_hat(t+1) = P(t)).
      This embodies the classical Martingale difference hypothesis / Random Walk
      without drift for efficient asset prices.
      It serves as the fundamental no-alpha benchmark for all return models.
    """

    def __init__(self, target_type: Optional[str] = None):
        super().__init__(target_type=target_type)
        self.model_type = "zero_return"

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        self.feature_names = feature_names
        self.target_type_ = target_type or self.target_type
        self.is_fitted = True
        return self

    def predict_log_return(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        n_samples = len(X)
        return np.zeros(n_samples, dtype=float)


class NaivePersistenceBaseline(ZeroReturnBaseline):
    """
    Explicit alias / counterpart to ZeroReturnBaseline.
        r_hat(t+1) = 0.0
        P_hat(t+1) = P(t)

    Mathematical Equivalence:
      In log-return forecasting, "Naive Persistence" refers to price-level persistence
      (P_hat(t+1) = P(t)), which is mathematically identical to ZeroReturnBaseline
      (r_hat(t+1) = ln(P_hat(t+1) / P(t)) = ln(1.0) = 0.0).
      It does NOT mean return momentum or autoregressive return persistence (r_hat(t+1) = r(t)).
      Preserved as a subclass of ZeroReturnBaseline for backward compatibility with existing
      callers and public model registries.
    """

    def __init__(self, target_type: Optional[str] = None):
        super().__init__(target_type=target_type)
        self.model_type = "naive_persistence"


class HistoricalMeanReturnBaseline(BaseLogReturnEstimator):
    """
    Historical Mean-Return Baseline Forecaster:
        r_hat(t+1) = mean(y_train)
        P_hat(t+1) = P(t) * exp(mean(y_train))

    Estimates the constant unconditional historical drift exclusively from
    training data. Never looks at validation or test targets.
    """

    def __init__(self, target_type: Optional[str] = None):
        super().__init__(target_type=target_type)
        self.model_type = "historical_mean"
        self.mean_return_: float = 0.0

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        y_arr = np.asarray(y_train, dtype=float)
        if len(y_arr) < 1:
            raise ValueError("Training target array cannot be empty.")
        if not np.all(np.isfinite(y_arr)):
            raise ValueError("Training targets contain non-finite values (NaN or Inf).")

        self.mean_return_ = float(np.mean(y_arr))
        self.feature_names = feature_names
        self.target_type_ = target_type or self.target_type
        self.is_fitted = True
        return self

    def predict_log_return(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        n_samples = len(X)
        return np.full(n_samples, self.mean_return_, dtype=float)


# ==============================================================================
# Regularized Regression Models (RidgeCV & ElasticNetCV)
# ==============================================================================

class RidgeLogReturnPredictor(BaseLogReturnEstimator):
    """
    Ridge Regression with Chronological Time-Series Cross-Validation (RidgeCV).

    Predicts next-step log return r(t+1) using L2 regularized regression:
        min ||y - Xw||^2_2 + alpha * ||w||^2_2

    Guarantees:
      - Feature scaling (StandardScaler) is fit EXCLUSIVELY on training features.
      - Hyperparameter alpha is selected via TimeSeriesSplit with a temporal purge gap.
      - Never uses future or test observations for scaling or alpha selection.
      - Handles constant features gracefully without division by zero.
    """

    def __init__(
        self,
        alphas: Optional[Union[np.ndarray, List[float]]] = None,
        cv_splits: int = 5,
        purge_gap: int = 1,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = "ridge_cv"
        # Documented alpha grid: 50 log-spaced candidates spanning 1e-4 to 1e5
        self.alphas: np.ndarray = (
            np.asarray(alphas, dtype=float)
            if alphas is not None
            else np.logspace(-4, 5, 50)
        )
        self.cv_splits = cv_splits
        self.purge_gap = purge_gap
        self.scaler = StandardScaler()
        self.selected_alpha_: Optional[float] = None
        self.coef_: Optional[np.ndarray] = None
        self.intercept_: Optional[float] = None
        self.pipeline: Optional[Pipeline] = None

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        X = np.asarray(X_train, dtype=float)
        y = np.asarray(y_train, dtype=float).ravel()

        if len(X) != len(y):
            raise ValueError(f"X_train length ({len(X)}) must match y_train length ({len(y)}).")
        if len(X) < 10:
            raise ValueError(f"Insufficient training samples ({len(X)}); at least 10 required.")
        if not np.all(np.isfinite(X)):
            raise ValueError("X_train contains non-finite values (NaN or Inf).")
        if not np.all(np.isfinite(y)):
            raise ValueError("y_train contains non-finite values (NaN or Inf).")

        self.feature_names = feature_names or [f"feature_{i}" for i in range(X.shape[1])]
        self.target_type_ = target_type or self.target_type

        # Construct chronological TimeSeriesSplit with purge gap
        n_splits = min(self.cv_splits, max(2, len(X) // 8))
        gap = min(self.purge_gap, max(0, len(X) // (n_splits + 1) - 2))
        cv = TimeSeriesSplit(n_splits=n_splits, gap=gap)

        # Build RidgeCV with chronological split
        ridge_model = RidgeCV(
            alphas=self.alphas,
            cv=cv,
            scoring="neg_mean_squared_error",
        )

        # Scikit-learn Pipeline fits scaler strictly on training set
        self.pipeline = Pipeline([
            ("scaler", self.scaler),
            ("regressor", ridge_model),
        ])

        self.pipeline.fit(X, y)

        fitted_reg = self.pipeline.named_steps["regressor"]
        self.selected_alpha_ = float(fitted_reg.alpha_)
        self.coef_ = fitted_reg.coef_
        self.intercept_ = float(fitted_reg.intercept_)
        self.is_fitted = True
        return self

    def predict_log_return(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted or self.pipeline is None:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")
        return self.pipeline.predict(X_arr)

    def coefficients(self) -> Dict[str, float]:
        """Returns feature name to coefficient mapping."""
        if not self.is_fitted or self.coef_ is None:
            raise RuntimeError("Model must be trained first.")
        names = self.feature_names or [f"feature_{i}" for i in range(len(self.coef_))]
        return dict(zip(names, self.coef_.tolist()))


class ElasticNetLogReturnPredictor(BaseLogReturnEstimator):
    """
    ElasticNet Regression with Chronological Time-Series Cross-Validation (ElasticNetCV).

    Predicts next-step log return r(t+1) using combined L1 and L2 regularization:
        min (1 / (2 * N)) * ||y - Xw||^2_2 + alpha * l1_ratio * ||w||_1 + 0.5 * alpha * (1 - l1_ratio) * ||w||^2_2

    Guarantees:
      - Feature scaling (StandardScaler) is fit EXCLUSIVELY on training features.
      - Hyperparameters (alpha, l1_ratio) are selected via chronological TimeSeriesSplit with purge gap.
      - Explicitly tracks and documents convergence warnings rather than suppressing them.
      - random_state is fixed for deterministic reproducibility.
    """

    def __init__(
        self,
        l1_ratio: Optional[Union[float, List[float]]] = None,
        alphas: Optional[Union[int, List[float], np.ndarray]] = None,
        cv_splits: int = 5,
        purge_gap: int = 1,
        max_iter: int = 5000,
        tol: float = 1e-4,
        random_state: int = 42,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = "elastic_net_cv"
        # Documented l1_ratio candidates: balances sparse L1 feature selection and L2 shrinkage
        self.l1_ratio = (
            l1_ratio if l1_ratio is not None else [0.1, 0.5, 0.7, 0.9, 0.95, 0.99, 1.0]
        )
        self.alphas = alphas if alphas is not None else 30  # 30 alphas along regularization path
        self.cv_splits = cv_splits
        self.purge_gap = purge_gap
        self.max_iter = max_iter
        self.tol = tol
        self.random_state = random_state

        self.scaler = StandardScaler()
        self.selected_alpha_: Optional[float] = None
        self.selected_l1_ratio_: Optional[float] = None
        self.coef_: Optional[np.ndarray] = None
        self.intercept_: Optional[float] = None
        self.convergence_warning: bool = False
        self.pipeline: Optional[Pipeline] = None

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        X = np.asarray(X_train, dtype=float)
        y = np.asarray(y_train, dtype=float).ravel()

        if len(X) != len(y):
            raise ValueError(f"X_train length ({len(X)}) must match y_train length ({len(y)}).")
        if len(X) < 10:
            raise ValueError(f"Insufficient training samples ({len(X)}); at least 10 required.")
        if not np.all(np.isfinite(X)):
            raise ValueError("X_train contains non-finite values (NaN or Inf).")
        if not np.all(np.isfinite(y)):
            raise ValueError("y_train contains non-finite values (NaN or Inf).")

        self.feature_names = feature_names or [f"feature_{i}" for i in range(X.shape[1])]
        self.target_type_ = target_type or self.target_type

        n_splits = min(self.cv_splits, max(2, len(X) // 8))
        gap = min(self.purge_gap, max(0, len(X) // (n_splits + 1) - 2))
        cv = TimeSeriesSplit(n_splits=n_splits, gap=gap)

        enet_model = ElasticNetCV(
            l1_ratio=self.l1_ratio,
            alphas=self.alphas,
            cv=cv,
            max_iter=self.max_iter,
            tol=self.tol,
            random_state=self.random_state,
        )

        self.pipeline = Pipeline([
            ("scaler", self.scaler),
            ("regressor", enet_model),
        ])

        # Track convergence warnings explicitly without silent suppression
        with warnings.catch_warnings(record=True) as captured_warnings:
            warnings.simplefilter("always", ConvergenceWarning)
            self.pipeline.fit(X, y)
            for w in captured_warnings:
                if issubclass(w.category, ConvergenceWarning):
                    self.convergence_warning = True
                    break

        fitted_reg = self.pipeline.named_steps["regressor"]
        self.selected_alpha_ = float(fitted_reg.alpha_)
        self.selected_l1_ratio_ = float(fitted_reg.l1_ratio_)
        self.coef_ = fitted_reg.coef_
        self.intercept_ = float(fitted_reg.intercept_)
        self.is_fitted = True
        return self

    def predict_log_return(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted or self.pipeline is None:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")
        return self.pipeline.predict(X_arr)

    def coefficients(self) -> Dict[str, float]:
        """Returns feature name to coefficient mapping."""
        if not self.is_fitted or self.coef_ is None:
            raise RuntimeError("Model must be trained first.")
        names = self.feature_names or [f"feature_{i}" for i in range(len(self.coef_))]
        return dict(zip(names, self.coef_.tolist()))


# ==============================================================================
# Model Comparison & Benchmarking Engine
# ==============================================================================

def compare_log_return_models(
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_test: np.ndarray,
    y_test: np.ndarray,
    base_prices_test: np.ndarray,
    feature_names: Optional[List[str]] = None,
    models: Optional[Dict[str, BaseLogReturnEstimator]] = None,
    purge_gap: int = 1,
) -> Dict[str, Any]:
    """
    Executes a fair, standardized out-of-sample comparison across regularized
    models and naive forecasting baselines.

    All models are evaluated on:
      - Identical training observations (X_train, y_train).
      - Identical out-of-sample test dates and base prices (X_test, y_test, base_prices_test).
      - Identical price reconstruction rules: P_hat(t+1) = P(t) * exp(r_hat(t+1)).

    Parameters:
      purge_gap: temporal purge gap passed to default RidgeCV and ElasticNetCV models.
                 Defaults to 1 (the exact minimum purge required to eliminate 1-day target boundary overlap).

    Returns:
      Dictionary mapping model name -> evaluation metrics dictionary, plus comparative
      summary table showing percentage improvement vs Zero-Return and Historical-Mean baselines.
    """
    if models is None:
        models = {
            "zero_return": ZeroReturnBaseline(),
            "historical_mean": HistoricalMeanReturnBaseline(),
            "ridge_cv": RidgeLogReturnPredictor(purge_gap=purge_gap),
            "elastic_net_cv": ElasticNetLogReturnPredictor(purge_gap=purge_gap),
        }

    results: Dict[str, Any] = {}

    # 1. Fit and evaluate every model
    for name, model in models.items():
        model.fit(X_train, y_train, feature_names=feature_names)
        eval_dict = model.evaluate(
            X_test=X_test,
            y_test=y_test,
            base_prices_test=base_prices_test,
            y_train=y_train,
        )
        if hasattr(model, "selected_alpha_") and model.selected_alpha_ is not None:
            eval_dict["selected_alpha"] = model.selected_alpha_
        if hasattr(model, "selected_l1_ratio_") and model.selected_l1_ratio_ is not None:
            eval_dict["selected_l1_ratio"] = model.selected_l1_ratio_
        if hasattr(model, "convergence_warning"):
            eval_dict["convergence_warning"] = model.convergence_warning

        results[name] = eval_dict

    # 2. Extract baseline RMSEs for comparative improvement calculation
    zero_rmse = results["zero_return"]["return_rmse"] if "zero_return" in results else None
    mean_rmse = results["historical_mean"]["return_rmse"] if "historical_mean" in results else None

    # 3. Compute relative percentage improvements
    for name, eval_dict in results.items():
        m_rmse = eval_dict["return_rmse"]

        # Improvement vs Zero-Return: 100 * (1 - RMSE_model / RMSE_zero)
        if zero_rmse is not None and zero_rmse > 1e-15:
            eval_dict["improvement_vs_zero_pct"] = (1.0 - m_rmse / zero_rmse) * 100.0
        else:
            eval_dict["improvement_vs_zero_pct"] = None

        # Improvement vs Historical Mean: 100 * (1 - RMSE_model / RMSE_mean)
        if mean_rmse is not None and mean_rmse > 1e-15:
            eval_dict["improvement_vs_mean_pct"] = (1.0 - m_rmse / mean_rmse) * 100.0
        else:
            eval_dict["improvement_vs_mean_pct"] = None

    return results
