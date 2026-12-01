"""
models/ensemble_and_calibration.py
-----------------------------------
Phase P1.4: Ensemble Architecture, Probability Calibration & Regression Shrinkage Investigation.

Implements:
  1. CalibratedDirectionalClassifier:
     - Chronologically partitioned, leakage-safe probability calibration wrapper
     - Supports Platt Sigmoid scaling, Isotonic regression, and uncalibrated passthrough
     - Temporal purge gap between model fitting segment and calibration segment
     - Robust small-sample fallback preventing step-function overfitting
     - Guaranteed valid probability simplex output (non-negative, sums to 1.0)

  2. Regression Shrinkage Diagnostics:
     - compute_regression_shrinkage_diagnostics:
       Measures prediction standard deviation vs realized return standard deviation,
       shrinkage ratio, neutral band fraction, active coverage, and conditional directional accuracy.

  3. Dynamic Volatility-Scaled Threshold Investigation:
     - evaluate_dynamic_thresholds:
       Systematic evaluation of tau_t = k * sigma_train (evaluated strictly out-of-sample)
       vs fixed thresholds, establishing why shrunken predictions cause coverage collapse at high k.

  4. Minimal Ensemble Architecture:
     - SignalBlendEnsemble:
       Blends regularized regression Gaussian predictive distribution with calibrated
       directional classifier probabilities and baseline priors with explicit weight provenance.
       Also computes continuous blended return forecasts and nominal price predictions.
     - GatedConvictionEnsemble:
       Conviction-gated decision rule filtering signals where max class probability exceeds
       a conviction threshold, returning neutral cash/flat otherwise.

  5. Expanding-Window Walk-Forward Ensemble Evaluation:
     - walk_forward_ensemble_evaluation:
       Causal expanding-window walk-forward validation with temporal purge gap (>= 1 bar),
       comparing standalone components, calibrated variants, and ensemble blends out-of-sample.

Causal & Integrity Guarantees:
  - Zero data leakage: calibration uses exclusively an out-of-fold slice of training data.
  - Strict temporal ordering: fit segment strictly precedes calibration segment.
  - Preprocessing (StandardScaler) is fit inside component pipelines only on the fitting slice.
  - Test observations are never seen during model training, calibration, or threshold scaling.
"""

from abc import ABC, abstractmethod
import copy
from dataclasses import dataclass, field
import datetime
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
import warnings

import numpy as np
import pandas as pd
import scipy.stats as stats
from sklearn.base import BaseEstimator, ClassifierMixin
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    log_loss,
    precision_recall_fscore_support,
)

import data_loader
from data_loader import (
    compute_directional_targets,
    reconstruct_price_from_log_return,
    STATIONARY_LR_FEATURE_COLUMNS,
)
from models.regularized_regression import (
    BaseLogReturnEstimator,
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
    evaluate_directional_predictions,
    make_walk_forward_classification_slices,
)


# ==============================================================================
# 1. Calibrated Directional Classifier
# ==============================================================================

class CalibratedDirectionalClassifier(BaseDirectionalClassifier):
    """
    Chronologically partitioned probability calibration wrapper for directional classifiers.

    Protocol:
      Given a training set of length N:
      1. Fit Segment: [0 : T_fit] where T_fit = int(N * (1 - calib_ratio))
      2. Purge Gap: calib_purge_gap bars discarded between fit and calibration
      3. Calibration Segment: [T_fit + calib_purge_gap : N]
      4. Base model is trained exclusively on the Fit Segment.
      5. Base model predicts uncalibrated probabilities on the Calibration Segment.
      6. One-vs-Rest calibrators (Platt Sigmoid or Isotonic) are fit on calibration probabilities.
      7. Small-sample guards automatically fall back to Platt sigmoid if N_calib < 30 or any class count < 5.
    """

    def __init__(
        self,
        base_estimator: Optional[BaseDirectionalClassifier] = None,
        method: Optional[str] = "sigmoid",
        calib_ratio: float = 0.25,
        calib_purge_gap: int = 1,
        classes: Sequence[int] = (-1, 0, 1),
        min_samples_calib: int = 15,
        min_class_count: int = 5,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.base_estimator = base_estimator or LogisticRegressionDirectionalPredictor()
        self.method = method.lower() if method else "none"
        self.calib_ratio = float(calib_ratio)
        self.calib_purge_gap = int(calib_purge_gap)
        self.classes_ = np.array(classes, dtype=int)
        self.min_samples_calib = int(min_samples_calib)
        self.min_class_count = int(min_class_count)

        if not (0.05 <= self.calib_ratio <= 0.50):
            raise ValueError(f"calib_ratio must be in [0.05, 0.50], got {calib_ratio}")
        if self.calib_purge_gap < 0:
            raise ValueError(f"calib_purge_gap must be non-negative, got {calib_purge_gap}")

        self.model_type = f"calibrated_{getattr(self.base_estimator, 'model_type', 'base')}_{self.method}"
        self.calibrators_: Dict[int, Any] = {}
        self.calibration_applied_: bool = False
        self.fallback_reason_: Optional[str] = None
        self.fit_sample_count_: int = 0
        self.calib_sample_count_: int = 0

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        """
        Chronologically splits training fold, fits base estimator, and calibrates probabilities.
        """
        X_arr = np.asarray(X_train, dtype=float)
        y_arr = np.asarray(y_train)

        n_samples = len(X_arr)
        if n_samples == 0:
            raise ValueError("Training set is empty.")
        if len(y_arr) != n_samples:
            raise ValueError(f"Length mismatch: len(X)={n_samples}, len(y)={len(y_arr)}")
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Feature matrix contains non-finite values (NaN or Inf).")

        self.feature_names = feature_names

        resolved_target = target_type or self.target_type or getattr(self.base_estimator, "target_type_", None)
        base_target = getattr(self.base_estimator, "target_type_", None)
        if base_target is not None and resolved_target is not None and base_target != resolved_target:
            raise ValueError(
                f"Target mismatch in CalibratedDirectionalClassifier: base_estimator was fitted with target {base_target!r}, "
                f"but fit requested {resolved_target!r}."
            )
        self.target_type_ = resolved_target

        # Passthrough method check
        if self.method in ("none", "passthrough"):
            self.base_estimator.fit(X_arr, y_arr, feature_names=feature_names, target_type=resolved_target)
            self.classes_ = getattr(self.base_estimator, "classes_", self.classes_)
            self.is_fitted = True
            self.calibration_applied_ = False
            self.fit_sample_count_ = n_samples
            self.calib_sample_count_ = 0
            return self

        # Chronological partition
        t_fit = int(n_samples * (1.0 - self.calib_ratio))
        t_calib_start = t_fit + self.calib_purge_gap
        n_calib = n_samples - t_calib_start

        # Check sample sufficiency
        if t_fit < 10 or n_calib < self.min_samples_calib:
            # Fall back to training on full fold uncalibrated
            self.fallback_reason_ = (
                f"Insufficient samples for chronological calibration "
                f"(N={n_samples}, T_fit={t_fit}, N_calib={n_calib}, min={self.min_samples_calib})."
            )
            self.base_estimator.fit(X_arr, y_arr, feature_names=feature_names, target_type=resolved_target)
            self.classes_ = getattr(self.base_estimator, "classes_", self.classes_)
            self.is_fitted = True
            self.calibration_applied_ = False
            self.fit_sample_count_ = n_samples
            self.calib_sample_count_ = 0
            return self

        X_fit = X_arr[:t_fit]
        y_fit = y_arr[:t_fit]
        X_calib = X_arr[t_calib_start:]
        y_calib = y_arr[t_calib_start:]

        self.fit_sample_count_ = len(X_fit)
        self.calib_sample_count_ = len(X_calib)

        # Fit base estimator on Fit Segment
        self.base_estimator.fit(X_fit, y_fit, feature_names=feature_names, target_type=resolved_target)
        base_classes = getattr(self.base_estimator, "classes_", self.classes_)

        # Predict raw probabilities on Calibration Segment
        raw_calib_probs = self.base_estimator.predict_proba(X_calib)
        aligned_calib_probs = align_probabilities(raw_calib_probs, base_classes, self.classes_)

        # Check discrete class labels for calibration
        y_calib_discrete = np.asarray(y_calib, dtype=int).ravel()
        unique_calib_classes = np.unique(y_calib_discrete)

        if len(unique_calib_classes) < 2:
            self.fallback_reason_ = (
                f"Calibration segment has < 2 unique classes ({unique_calib_classes}). "
                "Falling back to uncalibrated predictions."
            )
            self.is_fitted = True
            self.calibration_applied_ = False
            return self

        # Determine effective calibration method (small-sample isotonic fallback)
        effective_method = self.method
        if self.method == "isotonic":
            class_counts = {c: int(np.sum(y_calib_discrete == c)) for c in self.classes_}
            min_count = min(class_counts.values()) if class_counts else 0
            if n_calib < 30 or min_count < self.min_class_count:
                effective_method = "sigmoid"
                self.fallback_reason_ = (
                    f"Isotonic calibration sample too small (N_calib={n_calib}, min_class_count={min_count}). "
                    "Safely fell back to Platt Sigmoid scaling."
                )

        # Fit 1D calibrators per class
        self.calibrators_ = {}
        for idx, c in enumerate(self.classes_):
            y_bin = (y_calib_discrete == c).astype(int)
            p_feat = aligned_calib_probs[:, idx]

            pos_count = int(np.sum(y_bin == 1))
            neg_count = int(np.sum(y_bin == 0))

            if pos_count == 0 or neg_count == 0:
                # Degenerate class in calibration segment: constant empirical prevalence
                prev = float(pos_count / len(y_bin))
                self.calibrators_[c] = ("constant", prev)
            elif effective_method == "isotonic":
                iso = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
                iso.fit(p_feat, y_bin)
                self.calibrators_[c] = ("isotonic", iso)
            else:
                # Platt Sigmoid scaling via scikit-learn LogisticRegression
                lr = LogisticRegression(C=1.0, solver="lbfgs", max_iter=500)
                lr.fit(p_feat.reshape(-1, 1), y_bin)
                self.calibrators_[c] = ("sigmoid", lr)

        self.calibration_applied_ = True
        self.is_fitted = True
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """
        Predicts calibrated probabilities guaranteed to be non-negative and sum to 1.0.
        """
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")

        X_arr = np.asarray(X, dtype=float)
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Input features contain non-finite values (NaN or Inf).")

        base_classes = getattr(self.base_estimator, "classes_", self.classes_)
        raw_probs = self.base_estimator.predict_proba(X_arr)
        aligned_raw = align_probabilities(raw_probs, base_classes, self.classes_)

        if not self.calibration_applied_ or not self.calibrators_:
            return aligned_raw

        n_samples = len(X_arr)
        calibrated_probs = np.zeros((n_samples, len(self.classes_)), dtype=float)

        for idx, c in enumerate(self.classes_):
            p_feat = aligned_raw[:, idx]
            cal_type, cal_model = self.calibrators_[c]

            if cal_type == "constant":
                calibrated_probs[:, idx] = float(cal_model)
            elif cal_type == "isotonic":
                calibrated_probs[:, idx] = cal_model.predict(p_feat)
            elif cal_type == "sigmoid":
                calibrated_probs[:, idx] = cal_model.predict_proba(p_feat.reshape(-1, 1))[:, 1]
            else:
                calibrated_probs[:, idx] = p_feat

        # Enforce non-negativity and simplex summation constraint
        calibrated_probs = np.clip(calibrated_probs, 1e-12, 1.0)
        row_sums = np.sum(calibrated_probs, axis=1, keepdims=True)
        # Avoid division by zero
        row_sums[row_sums == 0] = 1.0
        normalized_probs = calibrated_probs / row_sums

        return normalized_probs

    def predict(self, X: np.ndarray) -> np.ndarray:
        """Predicts directional class labels by argmax of calibrated probabilities."""
        probs = self.predict_proba(X)
        pred_indices = np.argmax(probs, axis=1)
        return self.classes_[pred_indices]


# ==============================================================================
# 2. Regression Shrinkage Diagnostics
# ==============================================================================

@dataclass
class RegressionShrinkageDiagnostics:
    """Dataclass holding quantitative metrics for regression shrinkage investigation."""
    realized_std: float
    pred_std: float
    shrinkage_ratio: float
    variance_ratio: float
    neutral_threshold: float
    fraction_in_neutral: float
    active_coverage: float
    active_count: int
    total_count: int
    conditional_directional_accuracy: float
    unconditional_directional_accuracy: float
    mae: float
    rmse: float
    out_of_sample_r2: float
    correlation: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "realized_std": self.realized_std,
            "pred_std": self.pred_std,
            "shrinkage_ratio": self.shrinkage_ratio,
            "variance_ratio": self.variance_ratio,
            "neutral_threshold": self.neutral_threshold,
            "fraction_in_neutral": self.fraction_in_neutral,
            "active_coverage": self.active_coverage,
            "active_count": self.active_count,
            "total_count": self.total_count,
            "conditional_directional_accuracy": self.conditional_directional_accuracy,
            "unconditional_directional_accuracy": self.unconditional_directional_accuracy,
            "mae": self.mae,
            "rmse": self.rmse,
            "out_of_sample_r2": self.out_of_sample_r2,
            "correlation": self.correlation,
        }


def compute_regression_shrinkage_diagnostics(
    y_true: Union[np.ndarray, Sequence[float]],
    y_pred: Union[np.ndarray, Sequence[float]],
    threshold: float = 0.001,
    y_train: Optional[Union[np.ndarray, Sequence[float]]] = None,
) -> RegressionShrinkageDiagnostics:
    """
    Computes rigorous shrinkage diagnostics comparing predicted vs realized return variance,
    fraction of predictions falling into the neutral band [-threshold, +threshold], and
    conditional directional accuracy on active signals.
    """
    y_t = np.asarray(y_true, dtype=float).ravel()
    y_p = np.asarray(y_pred, dtype=float).ravel()
    n_samples = len(y_t)

    if n_samples == 0:
        raise ValueError("Inputs are empty.")
    if len(y_p) != n_samples:
        raise ValueError(f"Length mismatch: len(y_true)={n_samples}, len(y_pred)={len(y_p)}")
    if not (np.all(np.isfinite(y_t)) and np.all(np.isfinite(y_p))):
        raise ValueError("Inputs contain non-finite values.")

    # Standard deviations
    std_true = float(np.std(y_t, ddof=1)) if n_samples > 1 else float("nan")
    std_pred = float(np.std(y_p, ddof=1)) if n_samples > 1 else float("nan")

    shrinkage_ratio = float(std_pred / std_true) if (std_true > 0 and np.isfinite(std_true)) else float("nan")
    variance_ratio = float((std_pred ** 2) / (std_true ** 2)) if (std_true > 0 and np.isfinite(std_true)) else float("nan")

    # Neutral band & active coverage
    in_neutral = np.abs(y_p) <= threshold
    frac_neutral = float(np.mean(in_neutral))
    active_mask = ~in_neutral
    active_count = int(np.sum(active_mask))
    active_coverage = float(active_count / n_samples)

    # Conditional vs unconditional directional accuracy
    if active_count > 0:
        cond_matches = np.sign(y_p[active_mask]) == np.sign(y_t[active_mask])
        cond_dir_acc = float(np.mean(cond_matches))
    else:
        cond_dir_acc = float("nan")

    uncond_matches = np.sign(y_p) == np.sign(y_t)
    uncond_dir_acc = float(np.mean(uncond_matches))

    # Standard regression error metrics
    mae = float(np.mean(np.abs(y_t - y_p)))
    rmse = float(np.sqrt(np.mean((y_t - y_p) ** 2)))

    # Out-of-sample R^2 (preserves negative values without truncation)
    ss_res = float(np.sum((y_t - y_p) ** 2))
    if y_train is not None and len(y_train) > 0:
        y_tr = np.asarray(y_train, dtype=float).ravel()
        ss_tot = float(np.sum((y_t - np.mean(y_tr)) ** 2))
    else:
        ss_tot = float(np.sum((y_t - np.mean(y_t)) ** 2))

    oos_r2 = float(1.0 - (ss_res / ss_tot)) if ss_tot > 0 else float("nan")

    # Pearson correlation
    if std_true > 0 and std_pred > 0 and np.isfinite(std_true) and np.isfinite(std_pred):
        corr = float(np.corrcoef(y_t, y_p)[0, 1])
    else:
        corr = float("nan")

    return RegressionShrinkageDiagnostics(
        realized_std=std_true,
        pred_std=std_pred,
        shrinkage_ratio=shrinkage_ratio,
        variance_ratio=variance_ratio,
        neutral_threshold=float(threshold),
        fraction_in_neutral=frac_neutral,
        active_coverage=active_coverage,
        active_count=active_count,
        total_count=n_samples,
        conditional_directional_accuracy=cond_dir_acc,
        unconditional_directional_accuracy=uncond_dir_acc,
        mae=mae,
        rmse=rmse,
        out_of_sample_r2=oos_r2,
        correlation=corr,
    )


# ==============================================================================
# 3. Dynamic Volatility-Scaled Threshold Investigation
# ==============================================================================

@dataclass
class DynamicThresholdResult:
    """Dataclass holding evaluation metrics for a specific threshold configuration."""
    threshold_type: str  # "dynamic" or "fixed"
    k: Optional[float]
    threshold: float
    neutral_fraction: float
    active_coverage: float
    active_count: int
    total_count: int
    conditional_directional_accuracy: float
    unconditional_directional_accuracy: float
    overall_accuracy: float
    balanced_accuracy: float
    macro_f1: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "threshold_type": self.threshold_type,
            "k": self.k,
            "threshold": self.threshold,
            "neutral_fraction": self.neutral_fraction,
            "active_coverage": self.active_coverage,
            "active_count": self.active_count,
            "total_count": self.total_count,
            "conditional_directional_accuracy": self.conditional_directional_accuracy,
            "unconditional_directional_accuracy": self.unconditional_directional_accuracy,
            "overall_accuracy": self.overall_accuracy,
            "balanced_accuracy": self.balanced_accuracy,
            "macro_f1": self.macro_f1,
        }


def evaluate_dynamic_thresholds(
    y_true_returns: Union[np.ndarray, Sequence[float]],
    y_pred_returns: Union[np.ndarray, Sequence[float]],
    sigma_train: float,
    k_values: Sequence[float] = (0.02, 0.05, 0.10, 0.15, 0.20),
    fixed_thresholds: Sequence[float] = (0.0, 0.0005, 0.0010, 0.0025),
) -> List[DynamicThresholdResult]:
    """
    Evaluates dynamic volatility-scaled thresholds tau_t = k * sigma_train strictly out-of-sample
    against fixed absolute thresholds.
    """
    y_t = np.asarray(y_true_returns, dtype=float).ravel()
    y_p = np.asarray(y_pred_returns, dtype=float).ravel()
    n_samples = len(y_t)

    if n_samples == 0:
        raise ValueError("Inputs are empty.")
    if len(y_p) != n_samples:
        raise ValueError(f"Length mismatch: len(y_true)={n_samples}, len(y_pred)={len(y_p)}")
    if sigma_train <= 0 or not np.isfinite(sigma_train):
        raise ValueError(f"sigma_train must be positive and finite, got {sigma_train}")

    results: List[DynamicThresholdResult] = []

    configs: List[Tuple[str, Optional[float], float]] = []
    for k in k_values:
        configs.append(("dynamic", float(k), float(k * sigma_train)))
    for f_tau in fixed_thresholds:
        configs.append(("fixed", None, float(f_tau)))

    for th_type, k_val, tau in configs:
        # Discrete directional mapping
        y_true_disc = np.zeros(n_samples, dtype=int)
        y_true_disc[y_t > tau] = 1
        y_true_disc[y_t < -tau] = -1

        y_pred_disc = np.zeros(n_samples, dtype=int)
        y_pred_disc[y_p > tau] = 1
        y_pred_disc[y_p < -tau] = -1

        # Neutral & active counts
        in_neutral = y_pred_disc == 0
        neutral_fraction = float(np.mean(in_neutral))
        active_mask = ~in_neutral
        active_count = int(np.sum(active_mask))
        active_coverage = float(active_count / n_samples)

        # Conditional directional accuracy on active
        if active_count > 0:
            cond_acc = float(np.mean(np.sign(y_p[active_mask]) == np.sign(y_t[active_mask])))
        else:
            cond_acc = float("nan")

        uncond_acc = float(np.mean(np.sign(y_p) == np.sign(y_t)))

        # 3-class classification metrics
        overall_acc = float(accuracy_score(y_true_disc, y_pred_disc))
        bal_acc = float(balanced_accuracy_score(y_true_disc, y_pred_disc))
        _, _, f1_macro, _ = precision_recall_fscore_support(
            y_true_disc, y_pred_disc, average="macro", zero_division=0
        )

        results.append(
            DynamicThresholdResult(
                threshold_type=th_type,
                k=k_val,
                threshold=tau,
                neutral_fraction=neutral_fraction,
                active_coverage=active_coverage,
                active_count=active_count,
                total_count=n_samples,
                conditional_directional_accuracy=cond_acc,
                unconditional_directional_accuracy=uncond_acc,
                overall_accuracy=overall_acc,
                balanced_accuracy=bal_acc,
                macro_f1=float(f1_macro),
            )
        )

    return results


# ==============================================================================
# 4. Minimal Ensemble Architecture
# ==============================================================================

class SignalBlendEnsemble(BaseDirectionalClassifier):
    """
    Minimal Bayesian / probabilistic signal blend combining:
      1. Calibrated directional classifier probabilities (P_clf)
      2. Regularized regression Gaussian predictive distribution (P_reg)
      3. Naive baseline prior probabilities (P_base)

    Weight Provenance & Blending:
      P_ens(c) = w_clf * P_clf(c) + w_reg * P_reg(c) + w_base * P_base(c)
      where w_clf + w_reg + w_base = 1.0.

    Also produces continuous return forecasts:
      r_hat_ens = w_reg * r_hat_reg + (1 - w_reg) * r_bar_train
    and reconstructs nominal prices: P_hat_{t+1} = P_t * exp(r_hat_ens).
    """

    def __init__(
        self,
        regressor: Optional[BaseLogReturnEstimator] = None,
        classifier: Optional[BaseDirectionalClassifier] = None,
        baseline: Optional[MajorityClassBaseline] = None,
        w_clf: float = 0.50,
        w_reg: float = 0.50,
        w_base: float = 0.00,
        threshold: float = 0.001,
        classes: Sequence[int] = (-1, 0, 1),
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = "signal_blend_ensemble"
        self.regressor = regressor
        self.classifier = classifier
        self.baseline = baseline
        self.raw_w_clf = float(w_clf)
        self.raw_w_reg = float(w_reg)
        self.raw_w_base = float(w_base)
        self.threshold = float(threshold)
        self.classes_ = np.array(classes, dtype=int)

        self.w_clf_: float = 0.50
        self.w_reg_: float = 0.50
        self.w_base_: float = 0.00
        self.residual_std_: float = 0.01
        self.mean_train_return_: float = 0.0
        self.weight_provenance_: Dict[str, Any] = {}

    def _normalize_weights(self):
        """Normalizes component weights based on available active sub-models."""
        w_c = self.raw_w_clf if self.classifier is not None else 0.0
        w_r = self.raw_w_reg if self.regressor is not None else 0.0
        w_b = self.raw_w_base if self.baseline is not None else 0.0

        total = w_c + w_r + w_b
        if total <= 0:
            # Fall back to equal weighting among available models
            avail = sum([self.classifier is not None, self.regressor is not None, self.baseline is not None])
            if avail == 0:
                raise ValueError("SignalBlendEnsemble requires at least one active sub-model.")
            w_c = 1.0 / avail if self.classifier is not None else 0.0
            w_r = 1.0 / avail if self.regressor is not None else 0.0
            w_b = 1.0 / avail if self.baseline is not None else 0.0
            total = 1.0

        self.w_clf_ = float(w_c / total)
        self.w_reg_ = float(w_r / total)
        self.w_base_ = float(w_b / total)

    def fit(
        self,
        X_train: np.ndarray,
        y_train_returns: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        """
        Fits all active ensemble components exclusively on training data.
        """
        X_arr = np.asarray(X_train, dtype=float)
        y_ret = np.asarray(y_train_returns, dtype=float).ravel()

        if len(y_ret) == 0:
            raise ValueError("Training set is empty.")
        if len(X_arr) != len(y_ret):
            raise ValueError(f"Length mismatch: len(X)={len(X_arr)}, len(y)={len(y_ret)}")
        if not np.all(np.isfinite(X_arr)):
            raise ValueError("Feature matrix contains non-finite values.")

        self.feature_names = feature_names
        self.mean_train_return_ = float(np.mean(y_ret))
        self._normalize_weights()

        # Check component target provenance
        resolved_target = target_type or self.target_type
        c_tgt = getattr(self.classifier, "target_type_", None)
        r_tgt = getattr(self.regressor, "target_type_", None)
        if c_tgt is not None and r_tgt is not None and c_tgt != r_tgt:
            raise ValueError(
                f"Target mismatch between ensemble components: classifier target is {c_tgt!r} "
                f"but regressor target is {r_tgt!r}."
            )
        if resolved_target is None:
            resolved_target = c_tgt or r_tgt
        elif c_tgt is not None and c_tgt != resolved_target:
            raise ValueError(
                f"Target mismatch in SignalBlendEnsemble: classifier target {c_tgt!r} != {resolved_target!r}."
            )
        elif r_tgt is not None and r_tgt != resolved_target:
            raise ValueError(
                f"Target mismatch in SignalBlendEnsemble: regressor target {r_tgt!r} != {resolved_target!r}."
            )
        self.target_type_ = resolved_target

        # Compute directional targets for classifiers
        y_dir = compute_directional_targets(y_ret, threshold=self.threshold)

        # 1. Fit regressor
        if self.regressor is not None and self.w_reg_ > 0:
            self.regressor.fit(X_arr, y_ret, feature_names=feature_names, target_type=resolved_target)
            pred_train = self.regressor.predict_log_return(X_arr)
            resids = y_ret - pred_train
            std_val = float(np.std(resids, ddof=1)) if len(resids) > 1 else 0.01
            self.residual_std_ = max(std_val, 1e-6)

        # 2. Fit classifier
        if self.classifier is not None and self.w_clf_ > 0:
            # Check if classifier expects continuous or discrete target
            if isinstance(self.classifier, RegressionDirectionalWrapper):
                self.classifier.fit(X_arr, y_ret, feature_names=feature_names, target_type=resolved_target)
            else:
                self.classifier.fit(X_arr, y_dir, feature_names=feature_names, target_type=resolved_target)

        # 3. Fit baseline
        if self.baseline is not None and self.w_base_ > 0:
            self.baseline.fit(X_arr, y_dir, target_type=resolved_target)

        # Record weight provenance metadata
        self.weight_provenance_ = {
            "w_clf": self.w_clf_,
            "w_reg": self.w_reg_,
            "w_base": self.w_base_,
            "raw_weights": {"w_clf": self.raw_w_clf, "w_reg": self.raw_w_reg, "w_base": self.raw_w_base},
            "regressor_type": getattr(self.regressor, "model_type", None),
            "classifier_type": getattr(self.classifier, "model_type", None),
            "baseline_type": getattr(self.baseline, "model_type", None),
            "residual_std": self.residual_std_,
            "mean_train_return": self.mean_train_return_,
            "threshold": self.threshold,
            "target_type": self.target_type_,
        }

        self.is_fitted = True
        return self

        self.is_fitted = True
        return self

    def _compute_regression_probabilities(self, X: np.ndarray) -> np.ndarray:
        """Converts regression point forecast into 3-state Gaussian probability distribution."""
        pred_returns = self.regressor.predict_log_return(X)
        sigma = self.residual_std_

        if self.threshold <= 0.0:
            p_up = 1.0 - stats.norm.cdf(0.0, loc=pred_returns, scale=sigma)
            p_down = 1.0 - p_up
            p_neutral = np.zeros_like(p_up)
        else:
            p_up = 1.0 - stats.norm.cdf(self.threshold, loc=pred_returns, scale=sigma)
            p_down = stats.norm.cdf(-self.threshold, loc=pred_returns, scale=sigma)
            p_neutral = np.clip(1.0 - p_up - p_down, 0.0, 1.0)

        tot = p_up + p_down + p_neutral
        tot[tot == 0] = 1.0
        return np.column_stack([p_down / tot, p_neutral / tot, p_up / tot])

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Blends constituent probability distributions into single normalized probability simplex."""
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")

        X_arr = np.asarray(X, dtype=float)
        n_samples = len(X_arr)
        p_ens = np.zeros((n_samples, len(self.classes_)), dtype=float)

        # Classifier contribution
        if self.classifier is not None and self.w_clf_ > 0:
            p_clf_raw = self.classifier.predict_proba(X_arr)
            clf_classes = getattr(self.classifier, "classes_", self.classes_)
            p_clf_aligned = align_probabilities(p_clf_raw, clf_classes, self.classes_)
            p_ens += self.w_clf_ * p_clf_aligned

        # Regressor contribution
        if self.regressor is not None and self.w_reg_ > 0:
            p_reg = self._compute_regression_probabilities(X_arr)
            p_ens += self.w_reg_ * p_reg

        # Baseline contribution
        if self.baseline is not None and self.w_base_ > 0:
            p_base_raw = self.baseline.predict_proba(X_arr)
            base_classes = getattr(self.baseline, "classes_", self.classes_)
            p_base_aligned = align_probabilities(p_base_raw, base_classes, self.classes_)
            p_ens += self.w_base_ * p_base_aligned

        # Ensure simplex constraints
        p_ens = np.clip(p_ens, 1e-12, 1.0)
        row_sums = np.sum(p_ens, axis=1, keepdims=True)
        row_sums[row_sums == 0] = 1.0
        return p_ens / row_sums

    def predict(self, X: np.ndarray) -> np.ndarray:
        """Predicts directional state in {-1, 0, 1} via argmax of ensemble probabilities."""
        probs = self.predict_proba(X)
        pred_indices = np.argmax(probs, axis=1)
        return self.classes_[pred_indices]

    def predict_return(self, X: np.ndarray) -> np.ndarray:
        """
        Computes continuous blended return forecast:
          r_hat_ens = w_reg * r_hat_reg + (1 - w_reg) * r_bar_train
        """
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")

        X_arr = np.asarray(X, dtype=float)
        if self.regressor is not None and self.w_reg_ > 0:
            pred_reg = self.regressor.predict_log_return(X_arr)
            return (self.w_reg_ * pred_reg) + ((1.0 - self.w_reg_) * self.mean_train_return_)
        return np.full(len(X_arr), self.mean_train_return_, dtype=float)

    def predict_price(
        self,
        X: np.ndarray,
        base_prices: Union[float, np.ndarray, pd.Series, list],
    ) -> np.ndarray:
        """Reconstructs nominal price forecasts: P_hat = base_price * exp(r_hat_ens)."""
        pred_returns = self.predict_return(X)
        return reconstruct_price_from_log_return(base_prices, pred_returns)

    def evaluate(
        self,
        X_test: np.ndarray,
        y_test_returns: np.ndarray,
        base_prices: Optional[Union[float, np.ndarray, pd.Series, list]] = None,
        threshold: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Comprehensive joint evaluation of directional metrics, probabilistic calibration,
        and continuous price reconstruction metrics.
        """
        th = float(threshold if threshold is not None else self.threshold)
        y_ret = np.asarray(y_test_returns, dtype=float).ravel()
        y_dir = compute_directional_targets(y_ret, threshold=th)

        p_probs = self.predict_proba(X_test)
        p_preds = self.predict(X_test)
        p_returns = self.predict_return(X_test)

        # Classification metrics
        dir_metrics = evaluate_directional_predictions(y_dir, p_preds, p_probs, self.classes_)

        # Continuous return metrics
        mae_ret = float(np.mean(np.abs(y_ret - p_returns)))
        rmse_ret = float(np.sqrt(np.mean((y_ret - p_returns) ** 2)))
        ss_res = float(np.sum((y_ret - p_returns) ** 2))
        ss_tot = float(np.sum((y_ret - self.mean_train_return_) ** 2))
        oos_r2 = float(1.0 - (ss_res / ss_tot)) if ss_tot > 0 else float("nan")

        results = {
            **dir_metrics,
            "return_mae": mae_ret,
            "return_rmse": rmse_ret,
            "return_oos_r2": oos_r2,
            "weight_provenance": self.weight_provenance_,
        }

        # Price metrics if base prices supplied
        if base_prices is not None:
            actual_prices = reconstruct_price_from_log_return(base_prices, y_ret)
            pred_prices = self.predict_price(X_test, base_prices)
            results["price_mae"] = float(np.mean(np.abs(actual_prices - pred_prices)))
            results["price_rmse"] = float(np.sqrt(np.mean((actual_prices - pred_prices) ** 2)))

        return results


# ==============================================================================
# 5. Gated Conviction Ensemble
# ==============================================================================

class GatedConvictionEnsemble(BaseDirectionalClassifier):
    """
    Conviction-Gated Trading Rule:
      Filters signals based on directional confidence max_c P(c).
      If max_c P(c) >= conviction_threshold:
        Execute signal argmax_c P(c).
      Else:
        Return neutral_class (0) cash/flat.
    """

    def __init__(
        self,
        base_predictor: BaseDirectionalClassifier,
        conviction_threshold: float = 0.50,
        neutral_class: int = 0,
        target_type: Optional[str] = None,
    ):
        super().__init__(target_type=target_type)
        self.model_type = f"gated_{getattr(base_predictor, 'model_type', 'base')}"
        self.base_predictor = base_predictor
        self.conviction_threshold = float(conviction_threshold)
        self.neutral_class = int(neutral_class)
        self.classes_ = getattr(base_predictor, "classes_", np.array([-1, 0, 1], dtype=int))

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        feature_names: Optional[List[str]] = None,
        target_type: Optional[str] = None,
    ):
        resolved_target = target_type or self.target_type or getattr(self.base_predictor, "target_type_", None)
        bp_tgt = getattr(self.base_predictor, "target_type_", None)
        if bp_tgt is not None and resolved_target is not None and bp_tgt != resolved_target:
            raise ValueError(
                f"Target mismatch in GatedConvictionEnsemble: base_predictor target {bp_tgt!r} != {resolved_target!r}."
            )
        self.base_predictor.fit(X_train, y_train, feature_names=feature_names, target_type=resolved_target)
        self.classes_ = getattr(self.base_predictor, "classes_", self.classes_)
        self.target_type_ = resolved_target
        self.is_fitted = True
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return self.base_predictor.predict_proba(X)

    def predict(self, X: np.ndarray) -> np.ndarray:
        probs = self.predict_proba(X)
        max_p = np.max(probs, axis=1)
        raw_preds = self.classes_[np.argmax(probs, axis=1)]

        gated_preds = np.full(len(raw_preds), self.neutral_class, dtype=int)
        pass_mask = max_p >= self.conviction_threshold
        gated_preds[pass_mask] = raw_preds[pass_mask]
        return gated_preds

    def evaluate_gating(
        self,
        X_test: np.ndarray,
        y_test: np.ndarray,
        threshold: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Evaluates gating filter statistics, pass rate, and conditional directional accuracy."""
        if not self.is_fitted:
            raise RuntimeError("Model must be trained before predicting.")

        X_arr = np.asarray(X_test, dtype=float)
        y_orig = np.asarray(y_test)
        if y_orig.ndim == 0:
            raise ValueError("y_test must be a 1D sequence of directional labels or continuous returns.")
        y_flat = y_orig.ravel()

        if len(X_arr) == 0 or len(y_flat) == 0:
            raise ValueError("Cannot evaluate gating on empty X_test or y_test.")
        if len(X_arr) != len(y_flat):
            raise ValueError(f"Length mismatch: len(X_test)={len(X_arr)}, len(y_test)={len(y_flat)}.")
        if np.issubdtype(y_orig.dtype, np.bool_):
            raise ValueError("y_test cannot be boolean; expected discrete directional labels or continuous returns.")

        try:
            y_num = y_flat.astype(float)
        except (TypeError, ValueError) as exc:
            raise ValueError("y_test must contain numeric directional labels or returns.") from exc

        if not np.all(np.isfinite(y_num)):
            raise ValueError("y_test contains non-finite values (NaN or Inf).")

        if threshold is not None:
            th_val = float(threshold)
            if not math.isfinite(th_val):
                raise ValueError(f"Directional threshold must be finite, got {threshold}.")
            y_arr = compute_directional_targets(y_num, threshold=th_val)
        elif np.all(np.isin(y_num, (-1.0, 0.0, 1.0))):
            # Discrete class labels {-1, 0, 1} already encoded.
            y_arr = y_num.astype(int)
        else:
            # Continuous returns (e.g. from prepare_log_return_regression_data): convert to
            # {-1, 0, 1} directional classes rather than truncating fractional returns via int().
            inferred_thresh = getattr(self.base_predictor, "threshold", 0.0)
            y_arr = compute_directional_targets(
                y_num,
                threshold=float(inferred_thresh) if inferred_thresh is not None else 0.0,
            )

        probs = self.predict_proba(X_arr)
        max_p = np.max(probs, axis=1)
        raw_preds = self.classes_[np.argmax(probs, axis=1)]

        pass_mask = max_p >= self.conviction_threshold
        pass_count = int(np.sum(pass_mask))
        total_count = int(len(y_arr))
        pass_rate = float(pass_count / total_count) if total_count > 0 else 0.0

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*y_pred contains classes not in y_true.*")
            warnings.filterwarnings("ignore", message=".*A single label was found in 'y_true' and 'y_pred'.*")
            if pass_count > 0:
                gated_acc = float(accuracy_score(y_arr[pass_mask], raw_preds[pass_mask]))
                gated_bal_acc = float(balanced_accuracy_score(y_arr[pass_mask], raw_preds[pass_mask]))
            else:
                gated_acc = float("nan")
                gated_bal_acc = float("nan")

            ungated_acc = float(accuracy_score(y_arr, raw_preds))
            ungated_bal_acc = float(balanced_accuracy_score(y_arr, raw_preds))

        return {
            "conviction_threshold": float(self.conviction_threshold),
            "total_count": total_count,
            "pass_count": pass_count,
            "pass_rate": pass_rate,
            "gated_accuracy": gated_acc,
            "gated_balanced_accuracy": gated_bal_acc,
            "ungated_accuracy": ungated_acc,
            "ungated_balanced_accuracy": ungated_bal_acc,
        }


# ==============================================================================
# 6. Expanding-Window Walk-Forward Ensemble Evaluation
# ==============================================================================

@dataclass
class EnsembleFoldResult:
    """Dataclass recording single walk-forward fold evaluation for ensemble and components."""
    fold_index: int
    train_start_idx: int
    train_end_idx: int
    val_start_idx: int
    val_end_idx: int
    train_size: int
    val_size: int
    val_start_date: Optional[str]
    val_end_date: Optional[str]
    ridge_oos_r2: float
    ridge_rmse: float
    ridge_accuracy: float
    clf_accuracy: float
    clf_log_loss: float
    clf_brier: float
    cal_clf_accuracy: float
    cal_clf_log_loss: float
    cal_clf_brier: float
    ensemble_accuracy: float
    ensemble_balanced_accuracy: float
    ensemble_macro_f1: float
    ensemble_log_loss: float
    ensemble_brier: float
    ensemble_return_r2: float
    ensemble_return_rmse: float
    majority_baseline_accuracy: float


@dataclass
class WalkForwardEnsembleResult:
    """Dataclass recording multi-fold aggregated walk-forward ensemble evaluation."""
    n_folds_requested: int
    folds: List[EnsembleFoldResult] = field(default_factory=list)
    mean_ensemble_accuracy: float = float("nan")
    mean_ensemble_balanced_accuracy: float = float("nan")
    mean_ensemble_macro_f1: float = float("nan")
    mean_ensemble_log_loss: float = float("nan")
    mean_ensemble_brier: float = float("nan")
    mean_ensemble_return_r2: float = float("nan")
    mean_cal_clf_accuracy: float = float("nan")
    mean_cal_clf_brier: float = float("nan")
    mean_ridge_accuracy: float = float("nan")
    mean_majority_accuracy: float = float("nan")

    @property
    def n_folds(self) -> int:
        return len(self.folds)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "n_folds_requested": self.n_folds_requested,
            "n_folds": self.n_folds,
            "mean_ensemble_accuracy": self.mean_ensemble_accuracy,
            "mean_ensemble_balanced_accuracy": self.mean_ensemble_balanced_accuracy,
            "mean_ensemble_macro_f1": self.mean_ensemble_macro_f1,
            "mean_ensemble_log_loss": self.mean_ensemble_log_loss,
            "mean_ensemble_brier": self.mean_ensemble_brier,
            "mean_ensemble_return_r2": self.mean_ensemble_return_r2,
            "mean_cal_clf_accuracy": self.mean_cal_clf_accuracy,
            "mean_cal_clf_brier": self.mean_cal_clf_brier,
            "mean_ridge_accuracy": self.mean_ridge_accuracy,
            "mean_majority_accuracy": self.mean_majority_accuracy,
            "folds": [vars(f) for f in self.folds],
        }


def walk_forward_ensemble_evaluation(
    X: np.ndarray,
    y_returns: np.ndarray,
    dates: Optional[Sequence[Any]] = None,
    target_dates: Optional[Sequence[Any]] = None,
    base_prices: Optional[Sequence[float]] = None,
    threshold: float = 0.001,
    calib_method: str = "sigmoid",
    calib_ratio: float = 0.25,
    w_clf: float = 0.50,
    w_reg: float = 0.50,
    w_base: float = 0.00,
    n_splits: int = 5,
    min_train_size: Optional[int] = None,
    purge_gap: int = 1,
    feature_names: Optional[List[str]] = None,
) -> WalkForwardEnsembleResult:
    """
    Executes leakage-safe expanding-window walk-forward validation comparing
    standalone regression, standalone classification, calibrated classification,
    majority baseline, and the combined SignalBlendEnsemble.
    """
    X_arr = np.asarray(X, dtype=float)
    y_ret = np.asarray(y_returns, dtype=float).ravel()
    n_samples = len(X_arr)

    if n_samples != len(y_ret):
        raise ValueError(f"Length mismatch: len(X)={n_samples}, len(y)={len(y_ret)}")

    min_train = min_train_size or max(50, int(0.4 * n_samples))
    slices = make_walk_forward_classification_slices(
        n_samples=n_samples,
        min_train_size=min_train,
        n_splits=n_splits,
        purge_gap=purge_gap,
    )

    classes = np.array([-1, 0, 1], dtype=int)
    fold_results: List[EnsembleFoldResult] = []

    for fold_idx, (t_start, t_end, v_start, v_end) in enumerate(slices):
        X_tr = X_arr[t_start:t_end]
        y_tr_ret = y_ret[t_start:t_end]
        X_val = X_arr[v_start:v_end]
        y_val_ret = y_ret[v_start:v_end]

        y_tr_dir = compute_directional_targets(y_tr_ret, threshold=threshold)
        y_val_dir = compute_directional_targets(y_val_ret, threshold=threshold)

        # Dates metadata
        val_start_d = str(dates[v_start]) if dates is not None else None
        val_end_d = str(dates[v_end - 1]) if dates is not None else None

        # 1. Majority baseline
        maj_baseline = MajorityClassBaseline(strategy="most_frequent")
        maj_baseline.fit(X_tr, y_tr_dir)
        maj_acc = float(accuracy_score(y_val_dir, maj_baseline.predict(X_val)))

        # 2. Standalone RidgeCV
        ridge = RidgeLogReturnPredictor(purge_gap=purge_gap)
        ridge.fit(X_tr, y_tr_ret, feature_names=feature_names)
        pred_tr_ridge = ridge.predict_log_return(X_tr)
        sigma_err = float(np.std(y_tr_ret - pred_tr_ridge, ddof=1)) if len(y_tr_ret) > 1 else 0.01

        pred_val_ridge = ridge.predict_log_return(X_val)
        ridge_rmse = float(np.sqrt(np.mean((y_val_ret - pred_val_ridge) ** 2)))
        ss_res = float(np.sum((y_val_ret - pred_val_ridge) ** 2))
        ss_tot = float(np.sum((y_val_ret - np.mean(y_tr_ret)) ** 2))
        ridge_r2 = float(1.0 - (ss_res / ss_tot)) if ss_tot > 0 else float("nan")

        # Ridge directional rule
        ridge_dir = np.zeros(len(pred_val_ridge), dtype=int)
        ridge_dir[pred_val_ridge > threshold] = 1
        ridge_dir[pred_val_ridge < -threshold] = -1
        ridge_acc = float(accuracy_score(y_val_dir, ridge_dir))

        # 3. Uncalibrated Logistic Regression
        clf_uncal = LogisticRegressionDirectionalPredictor(random_state=42)
        clf_uncal.fit(X_tr, y_tr_dir, feature_names=feature_names)
        p_clf_uncal = align_probabilities(clf_uncal.predict_proba(X_val), clf_uncal.classes_, classes)
        clf_acc = float(accuracy_score(y_val_dir, classes[np.argmax(p_clf_uncal, axis=1)]))
        clf_ll = float(log_loss(y_val_dir, p_clf_uncal, labels=classes))
        clf_brier = float(multi_class_brier_score(y_val_dir, p_clf_uncal, classes))

        # 4. Calibrated Logistic Regression
        clf_cal = CalibratedDirectionalClassifier(
            base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
            method=calib_method,
            calib_ratio=calib_ratio,
            calib_purge_gap=purge_gap,
            classes=classes,
        )
        clf_cal.fit(X_tr, y_tr_dir, feature_names=feature_names)
        p_clf_cal = clf_cal.predict_proba(X_val)
        cal_acc = float(accuracy_score(y_val_dir, classes[np.argmax(p_clf_cal, axis=1)]))
        cal_ll = float(log_loss(y_val_dir, p_clf_cal, labels=classes))
        cal_brier = float(multi_class_brier_score(y_val_dir, p_clf_cal, classes))

        # 5. SignalBlendEnsemble
        ensemble = SignalBlendEnsemble(
            regressor=RidgeLogReturnPredictor(purge_gap=purge_gap),
            classifier=CalibratedDirectionalClassifier(
                base_estimator=LogisticRegressionDirectionalPredictor(random_state=42),
                method=calib_method,
                calib_ratio=calib_ratio,
                calib_purge_gap=purge_gap,
                classes=classes,
            ),
            baseline=MajorityClassBaseline(strategy="empirical_prior"),
            w_clf=w_clf,
            w_reg=w_reg,
            w_base=w_base,
            threshold=threshold,
            classes=classes,
        )
        ensemble.fit(X_tr, y_tr_ret, feature_names=feature_names)
        ens_metrics = ensemble.evaluate(X_val, y_val_ret, threshold=threshold)

        fold_res = EnsembleFoldResult(
            fold_index=fold_idx + 1,
            train_start_idx=t_start,
            train_end_idx=t_end,
            val_start_idx=v_start,
            val_end_idx=v_end,
            train_size=t_end - t_start,
            val_size=v_end - v_start,
            val_start_date=val_start_d,
            val_end_date=val_end_d,
            ridge_oos_r2=ridge_r2,
            ridge_rmse=ridge_rmse,
            ridge_accuracy=ridge_acc,
            clf_accuracy=clf_acc,
            clf_log_loss=clf_ll,
            clf_brier=clf_brier,
            cal_clf_accuracy=cal_acc,
            cal_clf_log_loss=cal_ll,
            cal_clf_brier=cal_brier,
            ensemble_accuracy=float(ens_metrics["accuracy"]),
            ensemble_balanced_accuracy=float(ens_metrics["balanced_accuracy"]),
            ensemble_macro_f1=float(ens_metrics["macro_f1"]),
            ensemble_log_loss=float(ens_metrics["log_loss"]),
            ensemble_brier=float(ens_metrics["brier_score"]),
            ensemble_return_r2=float(ens_metrics["return_oos_r2"]),
            ensemble_return_rmse=float(ens_metrics["return_rmse"]),
            majority_baseline_accuracy=maj_acc,
        )
        fold_results.append(fold_res)

    # Compute overall aggregates
    def _safe_mean(vals: List[float]) -> float:
        valid = [v for v in vals if np.isfinite(v)]
        return float(np.mean(valid)) if valid else float("nan")

    return WalkForwardEnsembleResult(
        n_folds_requested=n_splits,
        folds=fold_results,
        mean_ensemble_accuracy=_safe_mean([f.ensemble_accuracy for f in fold_results]),
        mean_ensemble_balanced_accuracy=_safe_mean([f.ensemble_balanced_accuracy for f in fold_results]),
        mean_ensemble_macro_f1=_safe_mean([f.ensemble_macro_f1 for f in fold_results]),
        mean_ensemble_log_loss=_safe_mean([f.ensemble_log_loss for f in fold_results]),
        mean_ensemble_brier=_safe_mean([f.ensemble_brier for f in fold_results]),
        mean_ensemble_return_r2=_safe_mean([f.ensemble_return_r2 for f in fold_results]),
        mean_cal_clf_accuracy=_safe_mean([f.cal_clf_accuracy for f in fold_results]),
        mean_cal_clf_brier=_safe_mean([f.cal_clf_brier for f in fold_results]),
        mean_ridge_accuracy=_safe_mean([f.ridge_accuracy for f in fold_results]),
        mean_majority_accuracy=_safe_mean([f.majority_baseline_accuracy for f in fold_results]),
    )
