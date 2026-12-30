"""
models/directional_classification.py
------------------------------------
Phase P1.3: Directional Classification & Walk-Forward Optimization.

Implements:
  - compute_directional_targets: Directional target generator (+1, -1, 0)
  - BaseDirectionalClassifier: Abstract base class for directional classifiers
  - MajorityClassBaseline: In-sample majority mode class and empirical prior baseline
  - LogisticRegressionDirectionalPredictor: L2 regularized logistic regression with fold-local scaling
  - RandomForestDirectionalPredictor: Shallow regularized random forest ensemble
  - RegressionDirectionalWrapper: Converts continuous log-return regression models into directional classifiers
  - evaluate_directional_predictions: Comprehensive evaluation metrics suite
  - ClassificationFoldResult: Dataclass recording single walk-forward fold results
  - WalkForwardClassificationResult: Dataclass recording aggregated walk-forward results
  - WalkForwardClassificationEvaluator / walk_forward_classification: Expanding-window walk-forward evaluator with causal purge gap
  - compare_directional_models: Standardized multi-model baseline benchmark engine
  - align_probabilities: Utility to align predicted probability columns to canonical classes
  - compute_calibration_summary: Reliability diagram / probability calibration diagnostic helper

Design Rules:
  - Strict causal alignment: X[t] observed at time t predicts direction realized at t+1.
  - No data leakage: StandardScaler is fit exclusively inside fold training pipelines.
  - Causal purge gap: For 1-day forward targets, purge_gap >= 1 ensures zero boundary overlap.
  - Probabilistic integrity: Predicts valid probabilities; handles missing classes and undefined metrics explicitly.
"""

from abc import ABC, abstractmethod
import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
import warnings

import numpy as np
import scipy.stats as stats
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    log_loss,
    precision_recall_fscore_support,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

import data_loader
import logging_utils
from models.regularized_regression import (
    BaseLogReturnEstimator,
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
)

_log = logging_utils.get_logger("directional_classification")


# ==============================================================================
# 1. Base Directional Classifier
# ==============================================================================

class BaseDirectionalClassifier(ABC):
    """Abstract base class for directional classification models and baselines."""

    def __init__(self, target_type: Optional[str] = None):
        self.is_fitted: bool = False
        self.feature_names: Optional[List[str]] = None
        self.model_type: str = "base"
        self.classes_: np.ndarray = np.array([-1, 0, 1], dtype=int)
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
        """Fits the classifier exclusively using training fold observations."""
        pass

    def train(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        """Polymorphic compatibility alias for fit()."""
        return self.fit(X_train, y_train, feature_names=feature_names, target_type=target_type)

    @abstractmethod
    def predict(self, X: np.ndarray) -> np.ndarray:
        """Predicts directional class labels in {-1, 0, 1}."""
        pass

    @abstractmethod
    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Predicts class probabilities shape (n_samples, n_classes) corresponding to self.classes_."""
        pass

    def evaluate(
        self,
        X_test: np.ndarray,
        y_test: np.ndarray,
        classes: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        """
        Evaluates out-of-sample directional classification performance.
        """
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before evaluation.")

        X_t = np.asarray(X_test, dtype=float)
        y_t = np.asarray(y_test, dtype=int).ravel()

        if len(X_t) != len(y_t):
            raise ValueError(f"Length mismatch: len(X_test)={len(X_t)}, len(y_test)={len(y_t)}")
        if len(y_t) < 1:
            raise ValueError("Evaluation test set is empty.")

        y_pred = self.predict(X_t)

        try:
            raw_prob = self.predict_proba(X_t)
            eval_classes = classes if classes is not None else tuple(self.classes_)
            y_prob = align_probabilities(raw_prob, self.classes_, eval_classes)
        except (NotImplementedError, AttributeError):
            y_prob = None
            eval_classes = classes if classes is not None else (-1, 0, 1)

        eval_dict = evaluate_directional_predictions(
            y_true=y_t,
            y_pred=y_pred,
            y_prob=y_prob,
            classes=eval_classes,
        )
        eval_dict["model_type"] = self.model_type
        return eval_dict


# ==============================================================================
# 2. Probability Alignment and Calibration Utilities
# ==============================================================================

def align_probabilities(
    y_prob: np.ndarray,
    model_classes: Sequence[int],
    target_classes: Sequence[int],
) -> np.ndarray:
    """
    Aligns predicted probability columns to target canonical class order.

    If model_classes contains a subset of target_classes (e.g. only [-1, 1] during
    binary training without 0), missing class columns are populated with 0.0.
    """
    m_cls = list(model_classes)
    t_cls = list(target_classes)
    n_samples = len(y_prob)

    aligned = np.zeros((n_samples, len(t_cls)), dtype=float)
    for model_idx, cls in enumerate(m_cls):
        if cls in t_cls:
            target_idx = t_cls.index(cls)
            aligned[:, target_idx] = y_prob[:, model_idx]

    # Normalize row sums if positive to avoid floating point drift
    row_sums = np.sum(aligned, axis=1, keepdims=True)
    mask = (row_sums > 0).ravel()
    aligned[mask] = aligned[mask] / row_sums[mask]
    return aligned


def multi_class_brier_score(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    classes: Sequence[int],
) -> float:
    """
    Computes standard multi-class quadratic Brier score:
        BS = (1 / N) * sum_{i=1}^N sum_{c in classes} (p_{ic} - 1{y_i == c})^2
    """
    classes_list = list(classes)
    y_t = np.asarray(y_true, dtype=int).ravel()
    y_p = np.asarray(y_prob, dtype=float)
    n_samples = len(y_t)

    if n_samples == 0:
        return float("nan")

    y_one_hot = np.zeros((n_samples, len(classes_list)), dtype=float)
    for idx, c in enumerate(classes_list):
        y_one_hot[y_t == c, idx] = 1.0

    brier = np.mean(np.sum((y_p - y_one_hot) ** 2, axis=1))
    return float(brier)


def compute_calibration_summary(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    classes: Sequence[int] = (-1, 0, 1),
    n_bins: int = 5,
) -> Dict[int, Dict[str, List[float]]]:
    """
    Computes empirical probability calibration diagnostics per class.
    For each class c, bins predicted probabilities into n_bins and reports
    mean predicted probability vs observed empirical positive frequency.
    """
    classes_list = list(classes)
    y_t = np.asarray(y_true, dtype=int).ravel()
    y_p = np.asarray(y_prob, dtype=float)

    summary: Dict[int, Dict[str, List[float]]] = {}
    bin_edges = np.linspace(0.0, 1.0, n_bins + 1)

    for idx, c in enumerate(classes_list):
        p_c = y_p[:, idx]
        bin_preds: List[float] = []
        bin_trues: List[float] = []
        bin_counts: List[int] = []

        for b in range(n_bins):
            lower = bin_edges[b]
            upper = bin_edges[b + 1]
            if b == n_bins - 1:
                in_bin = (p_c >= lower) & (p_c <= upper)
            else:
                in_bin = (p_c >= lower) & (p_c < upper)

            count = int(np.sum(in_bin))
            bin_counts.append(count)
            if count > 0:
                bin_preds.append(float(np.mean(p_c[in_bin])))
                bin_trues.append(float(np.mean(y_t[in_bin] == c)))
            else:
                bin_preds.append(float(0.5 * (lower + upper)))
                bin_trues.append(float("nan"))

        summary[c] = {
            "mean_pred_prob": bin_preds,
            "empirical_freq": bin_trues,
            "bin_counts": bin_counts,
        }

    return summary


# ==============================================================================
# 3. Comprehensive Evaluation Metrics
# ==============================================================================

def evaluate_directional_predictions(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    y_prob: Optional[np.ndarray] = None,
    classes: Sequence[int] = (-1, 0, 1),
) -> Dict[str, Any]:
    """
    Computes rigorous evaluation metrics for directional predictions:
      - Accuracy
      - Balanced Accuracy
      - Macro Precision, Recall, F1 (defined without silent zero substitution)
      - Per-class Precision, Recall, F1
      - Confusion Matrix
      - Class Distributions (actual and predicted)
      - Prediction Coverage (active prediction percentage)
      - Probability Log Loss (where valid)
      - Brier Score (multi-class quadratic score)
    """
    y_t = np.asarray(y_true, dtype=int).ravel()
    y_p = np.asarray(y_pred, dtype=int).ravel()
    classes_list = list(classes)

    if len(y_t) != len(y_p):
        raise ValueError(f"Length mismatch: len(y_true)={len(y_t)}, len(y_pred)={len(y_p)}")
    if len(y_t) == 0:
        raise ValueError("Cannot evaluate empty predictions array.")

    # 1. Accuracy and Balanced Accuracy
    acc = float(accuracy_score(y_t, y_p))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*y_pred contains classes not in y_true.*")
        warnings.filterwarnings("ignore", message=".*A single label was found in 'y_true' and 'y_pred'.*")
        bal_acc = float(balanced_accuracy_score(y_t, y_p))

    # 2. Precision, Recall, F1 with explicit NaN for undefined zero divisions
    prec_arr, rec_arr, f1_arr, support_arr = precision_recall_fscore_support(
        y_t,
        y_p,
        labels=classes_list,
        zero_division=np.nan,
    )

    per_class_prec: Dict[int, float] = {}
    per_class_rec: Dict[int, float] = {}
    per_class_f1: Dict[int, float] = {}
    per_class_support: Dict[int, int] = {}

    for c, p, r, f, s in zip(classes_list, prec_arr, rec_arr, f1_arr, support_arr):
        per_class_prec[c] = float(p) if np.isfinite(p) else float("nan")
        per_class_rec[c] = float(r) if np.isfinite(r) else float("nan")
        per_class_f1[c] = float(f) if np.isfinite(f) else float("nan")
        per_class_support[c] = int(s)

    # Macro metrics: mean over present / defined classes; explicit NaN if none
    valid_prec = [p for p in prec_arr if np.isfinite(p)]
    valid_rec = [r for r in rec_arr if np.isfinite(r)]
    valid_f1 = [f for f in f1_arr if np.isfinite(f)]

    macro_prec = float(np.mean(valid_prec)) if valid_prec else float("nan")
    macro_rec = float(np.mean(valid_rec)) if valid_rec else float("nan")
    macro_f1 = float(np.mean(valid_f1)) if valid_f1 else float("nan")

    # 3. Confusion Matrix
    cm = confusion_matrix(y_t, y_p, labels=classes_list).tolist()

    # 4. Class Distributions
    actual_counts = {c: int(np.sum(y_t == c)) for c in classes_list}
    actual_pcts = {c: float(np.mean(y_t == c) * 100.0) for c in classes_list}
    pred_counts = {c: int(np.sum(y_p == c)) for c in classes_list}
    pred_pcts = {c: float(np.mean(y_p == c) * 100.0) for c in classes_list}

    # 5. Prediction Coverage
    # Active coverage: percentage of non-neutral (+1 or -1) forecasts
    active_coverage_pct = float(np.mean(y_p != 0) * 100.0)
    valid_coverage_pct = 100.0

    # 6. Probability Metrics
    log_loss_val: Optional[float] = None
    brier_val: Optional[float] = None

    if y_prob is not None:
        y_prob_arr = np.asarray(y_prob, dtype=float)
        if y_prob_arr.shape == (len(y_t), len(classes_list)):
            # Check whether y_t has labels outside classes_list
            unseen = set(np.unique(y_t)) - set(classes_list)
            if not unseen and np.all(np.isfinite(y_prob_arr)):
                try:
                    log_loss_val = float(log_loss(y_t, y_prob_arr, labels=classes_list))
                except Exception:
                    log_loss_val = float("nan")

                brier_val = multi_class_brier_score(y_t, y_prob_arr, classes=classes_list)

    return {
        "n_samples": len(y_t),
        "accuracy": acc,
        "balanced_accuracy": bal_acc,
        "macro_precision": macro_prec,
        "macro_recall": macro_rec,
        "macro_f1": macro_f1,
        "per_class_precision": per_class_prec,
        "per_class_recall": per_class_rec,
        "per_class_f1": per_class_f1,
        "per_class_support": per_class_support,
        "confusion_matrix": cm,
        "classes": classes_list,
        "class_distribution_actual": actual_counts,
        "class_distribution_actual_pct": actual_pcts,
        "class_distribution_predicted": pred_counts,
        "class_distribution_predicted_pct": pred_pcts,
        "active_coverage_pct": active_coverage_pct,
        "valid_coverage_pct": valid_coverage_pct,
        "log_loss": log_loss_val,
        "brier_score": brier_val,
    }


# ==============================================================================
# 4. Model Implementations
# ==============================================================================

class MajorityClassBaseline(BaseDirectionalClassifier):
    """
    Naive baseline predicting the majority directional class observed in the training fold.
    Probability forecasts match empirical training class distribution.
    """

    def __init__(self, strategy: str = "prior", target_type: Optional[str] = None):
        super().__init__(target_type=target_type)
        self.model_type = "majority_class"
        self.strategy = strategy
        self.majority_class_: int = 0
        self.class_priors_: Dict[int, float] = {}

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        X_arr = np.asarray(X_train, dtype=float)
        y_arr = np.asarray(y_train, dtype=int).ravel()

        if len(y_arr) == 0:
            raise ValueError("Training set is empty.")
        if len(X_arr) != len(y_arr):
            raise ValueError(f"Length mismatch: len(X)={len(X_arr)}, len(y)={len(y_arr)}")

        unique_classes, counts = np.unique(y_arr, return_counts=True)
        self.majority_class_ = int(unique_classes[np.argmax(counts)])
        self.classes_ = unique_classes
        self.class_priors_ = dict(zip(unique_classes.tolist(), (counts / len(y_arr)).tolist()))
        self.feature_names = feature_names
        self.target_type_ = target_type or self.target_type
        self.is_fitted = True
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        return np.full(len(X_arr), self.majority_class_, dtype=int)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        n_samples = len(X_arr)

        if self.strategy == "most_frequent":
            probs = np.zeros((n_samples, len(self.classes_)), dtype=float)
            maj_idx = list(self.classes_).index(self.majority_class_)
            probs[:, maj_idx] = 1.0
            return probs

        # Empirical training priors
        prior_row = np.array([self.class_priors_[c] for c in self.classes_], dtype=float)
        return np.tile(prior_row, (n_samples, 1))


class LogisticRegressionDirectionalPredictor(BaseDirectionalClassifier):
    """
    L2 Regularized Logistic Regression with fold-local StandardScaler.
    Prevents feature leakage by embedding scaling inside a scikit-learn Pipeline.
    """

    def __init__(
        self,
        C: float = 1.0,
        penalty: str = "l2",
        class_weight: Optional[Union[str, dict]] = "balanced",
        solver: str = "lbfgs",
        max_iter: int = 1000,
        random_state: int = 42,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = "logistic_regression"
        self.C = C
        self.penalty = penalty
        self.class_weight = class_weight
        self.solver = solver
        self.max_iter = max_iter
        self.random_state = random_state
        self.pipeline: Optional[Pipeline] = None
        self.coef_: Optional[np.ndarray] = None
        self.intercept_: Optional[np.ndarray] = None

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        X_arr = np.asarray(X_train, dtype=float)
        y_arr = np.asarray(y_train, dtype=int).ravel()

        if len(y_arr) == 0:
            raise ValueError("Training set is empty.")
        if len(X_arr) != len(y_arr):
            raise ValueError(f"Length mismatch: len(X)={len(X_arr)}, len(y)={len(y_arr)}")
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Feature matrix contains non-finite values (NaN or Inf).")

        unique_classes = np.unique(y_arr)
        if len(unique_classes) < 2:
            raise ValueError(
                f"LogisticRegression requires at least 2 distinct classes in training fold, got {unique_classes}."
            )

        clf_kwargs = {
            "C": self.C,
            "class_weight": self.class_weight,
            "solver": self.solver,
            "max_iter": self.max_iter,
            "random_state": self.random_state,
        }
        if self.penalty is not None and self.penalty != "l2":
            clf_kwargs["penalty"] = self.penalty

        clf = LogisticRegression(**clf_kwargs)

        self.pipeline = Pipeline([
            ("scaler", StandardScaler()),
            ("classifier", clf),
        ])

        self.pipeline.fit(X_arr, y_arr)
        fitted_clf = self.pipeline.named_steps["classifier"]
        self.classes_ = fitted_clf.classes_
        self.coef_ = fitted_clf.coef_
        self.intercept_ = fitted_clf.intercept_
        self.feature_names = feature_names
        self.target_type_ = target_type or self.target_type
        self.is_fitted = True
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted or self.pipeline is None:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")
        return self.pipeline.predict(X_arr).astype(int)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted or self.pipeline is None:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")
        return self.pipeline.predict_proba(X_arr)


class RandomForestDirectionalPredictor(BaseDirectionalClassifier):
    """
    Deterministic shallow Random Forest ensemble for non-linear directional classification.
    Constrained depth and leaf size to prevent overfitting financial noise.
    """

    def __init__(
        self,
        n_estimators: int = 50,
        max_depth: Optional[int] = 3,
        min_samples_leaf: int = 5,
        class_weight: Optional[Union[str, dict]] = "balanced",
        random_state: int = 42,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = "random_forest"
        self.n_estimators = n_estimators
        self.max_depth = max_depth
        self.min_samples_leaf = min_samples_leaf
        self.class_weight = class_weight
        self.random_state = random_state
        self.classifier: Optional[RandomForestClassifier] = None
        self.feature_importances_: Optional[np.ndarray] = None

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        X_arr = np.asarray(X_train, dtype=float)
        y_arr = np.asarray(y_train, dtype=int).ravel()

        if len(y_arr) == 0:
            raise ValueError("Training set is empty.")
        if len(X_arr) != len(y_arr):
            raise ValueError(f"Length mismatch: len(X)={len(X_arr)}, len(y)={len(y_arr)}")
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Feature matrix contains non-finite values (NaN or Inf).")

        unique_classes = np.unique(y_arr)
        if len(unique_classes) < 2:
            raise ValueError(
                f"RandomForest requires at least 2 distinct classes in training fold, got {unique_classes}."
            )

        self.classifier = RandomForestClassifier(
            n_estimators=self.n_estimators,
            max_depth=self.max_depth,
            min_samples_leaf=self.min_samples_leaf,
            class_weight=self.class_weight,
            random_state=self.random_state,
        )

        self.classifier.fit(X_arr, y_arr)
        self.classes_ = self.classifier.classes_
        self.feature_importances_ = self.classifier.feature_importances_
        self.feature_names = feature_names
        self.target_type_ = target_type or self.target_type
        self.is_fitted = True
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted or self.classifier is None:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")
        return self.classifier.predict(X_arr).astype(int)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted or self.classifier is None:
            raise RuntimeError("Model must be trained before predicting.")
        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")
        return self.classifier.predict_proba(X_arr)


class RegressionDirectionalWrapper(BaseDirectionalClassifier):
    """
    Wraps any continuous BaseLogReturnEstimator (e.g. RidgeCV, ElasticNetCV)
    and maps continuous return forecasts into discrete directional classes via
    a documented, pre-specified rule:
        +1 (Up):      r_hat > threshold
        -1 (Down):    r_hat < -threshold
         0 (Neutral): -threshold <= r_hat <= threshold

    Probability forecasts are computed via the Gaussian predictive distribution:
        P(r > threshold) = 1 - Phi((threshold - r_hat) / sigma)
    where sigma is estimated from training residual standard error.
    """

    def __init__(
        self,
        regressor: BaseLogReturnEstimator,
        threshold: float = 0.0,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = f"rule_{getattr(regressor, 'model_type', 'regression')}"
        self.regressor = regressor
        self.threshold = threshold
        self.residual_std_: float = 0.01

    def fit(
        self,
        X_train: np.ndarray,
        y_train_returns: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        X_arr = np.asarray(X_train, dtype=float)
        y_arr = np.asarray(y_train_returns, dtype=float).ravel()

        if len(y_arr) == 0:
            raise ValueError("Training set is empty.")
        if len(X_arr) != len(y_arr):
            raise ValueError(f"Length mismatch: len(X)={len(X_arr)}, len(y)={len(y_arr)}")

        resolved_target = target_type or self.target_type or getattr(self.regressor, "target_type_", None)
        self.regressor.fit(X_arr, y_arr, feature_names=feature_names, target_type=resolved_target)
        self.feature_names = feature_names
        self.target_type_ = resolved_target

        # Estimate in-sample residual standard deviation
        pred_train = self.regressor.predict_log_return(X_arr)
        resids = y_arr - pred_train
        std_val = float(np.std(resids, ddof=1)) if len(resids) > 1 else 0.01
        self.residual_std_ = max(std_val, 1e-6)

        if self.threshold > 0.0:
            self.classes_ = np.array([-1, 0, 1], dtype=int)
        else:
            self.classes_ = np.array([-1, 1], dtype=int)

        self.is_fitted = True
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        pred_returns = self.regressor.predict_log_return(X)
        preds = np.zeros(len(pred_returns), dtype=int)
        preds[pred_returns > self.threshold] = 1
        preds[pred_returns < -self.threshold] = -1
        return preds

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")
        pred_returns = self.regressor.predict_log_return(X)
        sigma = self.residual_std_

        if self.threshold == 0.0:
            p_up = 1.0 - stats.norm.cdf(0.0, loc=pred_returns, scale=sigma)
            p_down = 1.0 - p_up
            return np.column_stack([p_down, p_up])
        else:
            p_up = 1.0 - stats.norm.cdf(self.threshold, loc=pred_returns, scale=sigma)
            p_down = stats.norm.cdf(-self.threshold, loc=pred_returns, scale=sigma)
            p_neutral = np.clip(1.0 - p_up - p_down, 0.0, 1.0)
            total = p_up + p_down + p_neutral
            return np.column_stack([p_down / total, p_neutral / total, p_up / total])


# ==============================================================================
# 5. Walk-Forward Validation Engine
# ==============================================================================

@dataclass
class ClassificationFoldResult:
    fold: int
    train_size: int
    val_size: int
    train_start_idx: int
    train_end_idx: int
    val_start_idx: int
    val_end_idx: int
    train_start_date: Optional[str]
    train_end_date: Optional[str]
    train_target_realization_date: Optional[str]
    val_start_date: Optional[str]
    val_end_date: Optional[str]
    val_target_realization_date: Optional[str]
    accuracy: float
    balanced_accuracy: float
    macro_precision: float
    macro_recall: float
    macro_f1: float
    class_distribution_actual: Dict[int, int]
    class_distribution_predicted: Dict[int, int]
    confusion_matrix: List[List[int]]
    log_loss: Optional[float] = None
    brier_score: Optional[float] = None
    per_class_precision: Optional[Dict[int, float]] = None
    per_class_recall: Optional[Dict[int, float]] = None
    per_class_f1: Optional[Dict[int, float]] = None


@dataclass
class WalkForwardClassificationResult:
    model_name: str
    n_folds_requested: int
    folds: List[ClassificationFoldResult] = field(default_factory=list)
    mean_accuracy: float = float("nan")
    std_accuracy: float = float("nan")
    mean_balanced_accuracy: float = float("nan")
    std_balanced_accuracy: float = float("nan")
    mean_macro_f1: float = float("nan")
    std_macro_f1: float = float("nan")
    mean_log_loss: Optional[float] = None
    mean_brier_score: Optional[float] = None

    @property
    def n_folds(self) -> int:
        return len(self.folds)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_name": self.model_name,
            "n_folds_requested": self.n_folds_requested,
            "n_folds": self.n_folds,
            "mean_accuracy": self.mean_accuracy,
            "std_accuracy": self.std_accuracy,
            "mean_balanced_accuracy": self.mean_balanced_accuracy,
            "std_balanced_accuracy": self.std_balanced_accuracy,
            "mean_macro_f1": self.mean_macro_f1,
            "std_macro_f1": self.std_macro_f1,
            "mean_log_loss": self.mean_log_loss,
            "mean_brier_score": self.mean_brier_score,
            "folds": [vars(f) for f in self.folds],
        }


def make_walk_forward_classification_slices(
    n_samples: int,
    min_train_size: int,
    n_splits: int,
    purge_gap: int = 1,
) -> List[Tuple[int, int, int, int]]:
    """
    Generates expanding-window walk-forward index slices with causal purge gaps:
        (train_start, train_end, val_start, val_end)
    where val_start = train_end + purge_gap.
    """
    if min_train_size < 10:
        raise ValueError(f"min_train_size must be at least 10, got {min_train_size}")
    if n_splits < 1:
        raise ValueError(f"n_splits must be at least 1, got {n_splits}")
    if purge_gap < 0:
        raise ValueError(f"purge_gap must be non-negative, got {purge_gap}")

    available_val = n_samples - min_train_size - (n_splits * purge_gap)
    if available_val < n_splits * 2:
        raise data_loader.InsufficientDataError(
            f"Not enough samples ({n_samples}) to build {n_splits} walk-forward folds "
            f"with min_train_size={min_train_size} and purge_gap={purge_gap}."
        )

    val_size = available_val // n_splits
    slices: List[Tuple[int, int, int, int]] = []
    train_end = min_train_size

    for k in range(n_splits):
        val_start = train_end + purge_gap
        val_end = val_start + val_size if k < n_splits - 1 else n_samples
        slices.append((0, train_end, val_start, val_end))
        train_end = val_end

    return slices


def walk_forward_classification(
    X: np.ndarray,
    y: np.ndarray,
    model_factory: Union[Callable[[], BaseDirectionalClassifier], BaseDirectionalClassifier],
    dates: Optional[Sequence[Any]] = None,
    target_dates: Optional[Sequence[Any]] = None,
    n_splits: int = 5,
    min_train_size: Optional[int] = None,
    purge_gap: int = 1,
    classes: Sequence[int] = (-1, 0, 1),
    feature_names: Optional[List[str]] = None,
) -> WalkForwardClassificationResult:
    """
    Executes leakage-safe expanding-window walk-forward validation for directional classification.

    Causal Integrity Guarantees:
      - Chronological ordering: Observation sequence is strictly preserved.
      - Temporal Purge Gap: A gap of at least purge_gap bars (default 1) separates
        training window [0 : train_end] and validation window [train_end + purge_gap : val_end].
      - No Look-Ahead: Preprocessing (StandardScaler) and model parameters are fit exclusively
        on training slice observations.
    """
    X_arr = np.asarray(X, dtype=float)
    y_arr = np.asarray(y, dtype=int).ravel()
    n_samples = len(X_arr)

    if n_samples != len(y_arr):
        raise ValueError(f"Length mismatch: len(X)={n_samples}, len(y)={len(y_arr)}")

    min_train = min_train_size or max(50, int(0.4 * n_samples))
    slices = make_walk_forward_classification_slices(
        n_samples=n_samples,
        min_train_size=min_train,
        n_splits=n_splits,
        purge_gap=purge_gap,
    )

    # Determine model name
    if callable(model_factory) and not isinstance(model_factory, BaseDirectionalClassifier):
        sample_model = model_factory()
        model_name = getattr(sample_model, "model_type", "classifier")
    else:
        model_name = getattr(model_factory, "model_type", "classifier")

    result = WalkForwardClassificationResult(
        model_name=model_name,
        n_folds_requested=len(slices),
    )

    for k, (tr_start, tr_end, val_start, val_end) in enumerate(slices, start=1):
        X_tr, y_tr = X_arr[tr_start:tr_end], y_arr[tr_start:tr_end]
        X_val, y_val = X_arr[val_start:val_end], y_arr[val_start:val_end]

        if len(y_val) < 2:
            continue

        # Instantiate fresh model per fold to guarantee complete isolation
        if callable(model_factory) and not isinstance(model_factory, BaseDirectionalClassifier):
            fold_model = model_factory()
        else:
            fold_model = copy.deepcopy(model_factory)

        try:
            fold_model.fit(X_tr, y_tr, feature_names=feature_names)
        except Exception as exc:  # the result reports n_folds beside n_folds_requested
            _log.warning("walk-forward fold %d of %d left out, %s could not be trained: %s", k, len(slices), model_name, exc)
            continue

        eval_res = fold_model.evaluate(X_val, y_val, classes=classes)

        # Date metadata extraction
        tr_start_dt = str(dates[tr_start]) if dates is not None else None
        tr_end_dt = str(dates[tr_end - 1]) if dates is not None else None
        tr_tgt_dt = str(target_dates[tr_end - 1]) if target_dates is not None else None

        val_start_dt = str(dates[val_start]) if dates is not None else None
        val_end_dt = str(dates[val_end - 1]) if dates is not None else None
        val_tgt_dt = str(target_dates[val_end - 1]) if target_dates is not None else None

        fold_res = ClassificationFoldResult(
            fold=k,
            train_size=len(y_tr),
            val_size=len(y_val),
            train_start_idx=tr_start,
            train_end_idx=tr_end,
            val_start_idx=val_start,
            val_end_idx=val_end,
            train_start_date=tr_start_dt,
            train_end_date=tr_end_dt,
            train_target_realization_date=tr_tgt_dt,
            val_start_date=val_start_dt,
            val_end_date=val_end_dt,
            val_target_realization_date=val_tgt_dt,
            accuracy=eval_res["accuracy"],
            balanced_accuracy=eval_res["balanced_accuracy"],
            macro_precision=eval_res["macro_precision"],
            macro_recall=eval_res["macro_recall"],
            macro_f1=eval_res["macro_f1"],
            class_distribution_actual=eval_res["class_distribution_actual"],
            class_distribution_predicted=eval_res["class_distribution_predicted"],
            confusion_matrix=eval_res["confusion_matrix"],
            log_loss=eval_res["log_loss"],
            brier_score=eval_res["brier_score"],
            per_class_precision=eval_res["per_class_precision"],
            per_class_recall=eval_res["per_class_recall"],
            per_class_f1=eval_res["per_class_f1"],
        )
        result.folds.append(fold_res)

    _aggregate_walk_forward_classification(result)
    return result


def _aggregate_walk_forward_classification(result: WalkForwardClassificationResult) -> None:
    """Computes mean and sample standard deviation across successful walk-forward folds."""
    if not result.folds:
        return

    accs = [f.accuracy for f in result.folds if np.isfinite(f.accuracy)]
    bal_accs = [f.balanced_accuracy for f in result.folds if np.isfinite(f.balanced_accuracy)]
    f1s = [f.macro_f1 for f in result.folds if np.isfinite(f.macro_f1)]
    losses = [f.log_loss for f in result.folds if f.log_loss is not None and np.isfinite(f.log_loss)]
    briers = [f.brier_score for f in result.folds if f.brier_score is not None and np.isfinite(f.brier_score)]

    result.mean_accuracy = float(np.mean(accs)) if accs else float("nan")
    result.std_accuracy = float(np.std(accs, ddof=1)) if len(accs) > 1 else 0.0

    result.mean_balanced_accuracy = float(np.mean(bal_accs)) if bal_accs else float("nan")
    result.std_balanced_accuracy = float(np.std(bal_accs, ddof=1)) if len(bal_accs) > 1 else 0.0

    result.mean_macro_f1 = float(np.mean(f1s)) if f1s else float("nan")
    result.std_macro_f1 = float(np.std(f1s, ddof=1)) if len(f1s) > 1 else 0.0

    result.mean_log_loss = float(np.mean(losses)) if losses else None
    result.mean_brier_score = float(np.mean(briers)) if briers else None


# ==============================================================================
# 6. Model Comparison Engine
# ==============================================================================

def compare_directional_models(
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_test: np.ndarray,
    y_test: np.ndarray,
    raw_returns_train: Optional[np.ndarray] = None,
    raw_returns_test: Optional[np.ndarray] = None,
    threshold: float = 0.0,
    feature_names: Optional[List[str]] = None,
    models: Optional[Dict[str, Any]] = None,
    classes: Sequence[int] = (-1, 0, 1),
) -> Dict[str, Any]:
    """
    Executes a fair, standardized out-of-sample comparison across directional
    classifiers, baselines, and regularized regression direction rules.

    Evaluates models on identical out-of-sample test observations and compares
    performance against MajorityClassBaseline.
    """
    if models is None:
        models = {
            "majority_class": MajorityClassBaseline(),
            "logistic_regression": LogisticRegressionDirectionalPredictor(random_state=42),
            "random_forest": RandomForestDirectionalPredictor(random_state=42),
        }
        if raw_returns_train is not None and raw_returns_test is not None:
            models["ridge_rule"] = RegressionDirectionalWrapper(
                RidgeLogReturnPredictor(purge_gap=1),
                threshold=threshold,
            )
            models["elastic_net_rule"] = RegressionDirectionalWrapper(
                ElasticNetLogReturnPredictor(purge_gap=1),
                threshold=threshold,
            )

    results: Dict[str, Any] = {}

    for name, model in models.items():
        if isinstance(model, RegressionDirectionalWrapper) and raw_returns_train is not None:
            model.fit(X_train, raw_returns_train, feature_names=feature_names)
        else:
            model.fit(X_train, y_train, feature_names=feature_names)

        eval_res = model.evaluate(X_test, y_test, classes=classes)
        results[name] = eval_res

    # Benchmark relative comparison vs majority baseline
    maj_bal_acc = results["majority_class"]["balanced_accuracy"] if "majority_class" in results else None
    maj_acc = results["majority_class"]["accuracy"] if "majority_class" in results else None

    for name, eval_res in results.items():
        if maj_bal_acc is not None and maj_bal_acc > 0:
            eval_res["diff_balanced_accuracy_pct"] = (eval_res["balanced_accuracy"] - maj_bal_acc) * 100.0
        else:
            eval_res["diff_balanced_accuracy_pct"] = None

        if maj_acc is not None and maj_acc > 0:
            eval_res["diff_accuracy_pct"] = (eval_res["accuracy"] - maj_acc) * 100.0
        else:
            eval_res["diff_accuracy_pct"] = None

    return results
