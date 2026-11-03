"""
models/linear_regression_model.py
----------------------------------
A straightforward multivariate Linear Regression baseline for next-day
closing price prediction. Serves as the interpretable, fast-to-train
counterweight to the LSTM in the ensemble.
"""

import numpy as np
from typing import Dict, List, Optional, Union
from sklearn.linear_model import LinearRegression
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score

from metrics_utils import directional_accuracy, safe_mape


class LinearRegressionPredictor:
    def __init__(self):
        self.model = LinearRegression()
        self.scaler = StandardScaler()
        self.feature_names = None
        self.is_fitted = False

    def train(self, X_train: np.ndarray, y_train: np.ndarray, feature_names=None):
        self.feature_names = feature_names
        X_scaled = self.scaler.fit_transform(X_train)
        self.model.fit(X_scaled, y_train)
        self.is_fitted = True
        return self

    def fit(self, X_train: np.ndarray, y_train: np.ndarray, feature_names=None):
        """Compatibility alias for train(), enabling polymorphic interface with BaseLogReturnEstimator."""
        return self.train(X_train, y_train, feature_names=feature_names)

    def predict(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        X_scaled = self.scaler.transform(X)
        return self.model.predict(X_scaled)

    def evaluate(self, X_test: np.ndarray, y_test: np.ndarray) -> dict:
        preds = self.predict(X_test)
        rmse = float(np.sqrt(mean_squared_error(y_test, preds)))
        mae = float(mean_absolute_error(y_test, preds))
        r2 = float(r2_score(y_test, preds))
        mape = safe_mape(y_test, preds)
        accuracy_pct = directional_accuracy(y_test, preds)
        return {"rmse": rmse, "mae": mae, "r2": r2, "mape": mape,
                "accuracy_pct": accuracy_pct, "predictions": preds}

    def coefficients(self) -> dict:
        """Returns feature -> coefficient mapping, useful for interpretability."""
        if not self.is_fitted:
            raise RuntimeError("Model must be trained first.")
        names = self.feature_names or [f"feature_{i}" for i in range(len(self.model.coef_))]
        return dict(zip(names, self.model.coef_.tolist()))

    def predict_next(self, latest_features: np.ndarray) -> float:
        """Predicts the very next closing price from the most recent feature row."""
        return float(self.predict(latest_features.reshape(1, -1))[0])


# ==============================================================================
# Phase P1.2: Regularized Log-Return Regression & Naive Baselines Re-exports
# ==============================================================================

from models.regularized_regression import (
    BaseLogReturnEstimator,
    ZeroReturnBaseline,
    HistoricalMeanReturnBaseline,
    NaivePersistenceBaseline,
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    compare_log_return_models,
)


def get_regression_predictor(
    target_mode: str = "log_return",
    model_type: str = "ridge",
    **kwargs,
) -> Union[LinearRegressionPredictor, BaseLogReturnEstimator]:
    """
    Factory providing access to both modern regularized log-return estimators
    and the legacy raw-price LinearRegressionPredictor.

    Parameters:
      target_mode: 'log_return' (default) or 'price' (legacy).
      model_type: 'ridge', 'elastic_net', 'zero_return', 'historical_mean', 'naive_persistence'.

    Contract & Interface Conventions:
      - Training: All returned models support both `.fit(X, y)` and `.train(X, y)` interchangeably.
      - Batch Prediction: `.predict(X)` returns predictions in the target space:
          * For target_mode='price': nominal closing prices.
          * For target_mode='log_return': 1-step forward log returns.
      - Next-Day Prediction (predict_next):
          * Legacy price model: `predict_next(latest_features)` -> float (nominal price).
          * Modern return model: `predict_next(latest_features, latest_base_price)` -> (float, float)
            returning (predicted_log_return, predicted_price).
      - Out-of-Sample Evaluation (evaluate):
          * Legacy price model: `evaluate(X_test, y_test)` -> dict with keys:
            ['rmse', 'mae', 'r2', 'mape', 'accuracy_pct', 'predictions'].
          * Modern return model: `evaluate(X_test, y_test, base_prices_test, y_train=None)` -> dict with keys:
            ['return_mae', 'return_rmse', 'return_directional_accuracy', 'price_mae', 'price_rmse',
             'price_mape', 'price_directional_accuracy', 'oos_r2', 'oos_r2_zero', ...].
    """
    mode = (target_mode or "log_return").strip().lower()
    mtype = (model_type or "ridge").strip().lower()

    if mode in ("log_return", "return"):
        if mtype in ("ridge", "ridge_cv"):
            return RidgeLogReturnPredictor(**kwargs)
        elif mtype in ("elastic_net", "elastic_net_cv", "enet"):
            return ElasticNetLogReturnPredictor(**kwargs)
        elif mtype in ("zero", "zero_return"):
            return ZeroReturnBaseline()
        elif mtype in ("mean", "historical_mean"):
            return HistoricalMeanReturnBaseline()
        elif mtype in ("persistence", "naive_persistence"):
            return NaivePersistenceBaseline()
        else:
            raise ValueError(f"Unknown regularized regression model type: '{model_type}'")
    elif mode == "price":
        return LinearRegressionPredictor()
    else:
        raise ValueError(f"Unknown target mode: '{target_mode}' (expected 'log_return' or 'price')")

