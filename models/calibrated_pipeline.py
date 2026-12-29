"""
models/calibrated_pipeline.py
-----------------------------
Production Model Integration Pipeline for Phase P1.7.

Encapsulates the empirical conclusion of Phase P1.6:
  - Base Regressor: RidgeLogReturnPredictor with cross-validated shrinkage (L2 regularization)
  - Base Classifier: LogisticRegressionDirectionalPredictor
  - Probability Calibration: CalibratedDirectionalClassifier (Platt scaling / sigmoid with causal purge gap)
  - Probabilistic Blending: SignalBlendEnsemble
  - Signal Gating: GatedConvictionEnsemble (conviction threshold c=0.40, flat cash when confidence is below threshold)
  - Target Horizon: TARGET_OPEN_TO_OPEN (or user-specified target)
  - Execution Alignment: ExecutionMode.NEXT_OPEN

Engineering and Safety Guarantees:
  1. Target provenance enforcement across all sub-models and pipeline lifecycle stages.
  2. Strict chronological validation: purge gap G >= G_min (e.g. G=1 for open-to-open).
  3. Numerical safety guards: finite check, probability simplex constraints (sum to 1.0, >= 0).
  4. Explicit metadata: timestamps, units, horizons, risk disclaimers, no false accuracy claims.
  5. Artifact integrity: load() always verifies the SHA-256 feature schema hash (feature_hash),
     and verifies an HMAC-SHA256 signature over payload bytes when CAL_PIPELINE_HMAC_KEY is set.
"""

from __future__ import annotations

import os
import io
import hmac
import math
import hashlib
import tempfile
import warnings
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List, Sequence

import numpy as np
import pandas as pd
import joblib
from sklearn.exceptions import InconsistentVersionWarning

import config
import logging_utils
import data_loader
from data_loader import (
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
    VALID_TARGET_TYPES,
    STATIONARY_LR_FEATURE_COLUMNS,
    compute_directional_targets,
    get_minimum_safe_purge_gap,
    InsufficientDataError,
)
from models.regularized_regression import RidgeLogReturnPredictor
from models.directional_classification import LogisticRegressionDirectionalPredictor
from models.ensemble_and_calibration import (
    CalibratedDirectionalClassifier,
    SignalBlendEnsemble,
    GatedConvictionEnsemble,
)
from models.backtesting import (
    TargetProvenanceError,
    validate_target_execution_compatibility,
)

_logger = logging_utils.get_logger("calibrated_pipeline")

DEFAULT_CONVICTION_THRESHOLD = 0.40
DEFAULT_TARGET_TYPE = TARGET_OPEN_TO_OPEN
DEFAULT_EXECUTION_MODE = "next_open"
_SIGNED_ENVELOPE_MAGIC = b"CALP_HMAC_V1\x00\x00\x00\x00"  # 16-byte raw header
_SIGNED_DIGEST_LEN = 32  # SHA-256 digest size in bytes
_MIN_HMAC_KEY_LEN = 16
_FORMAT_VERSION = "1.0"


def _deserialize(raw: bytes) -> Any:
    with warnings.catch_warnings():
        # scikit-learn only warns about a model from another version, which may then give wrong results.
        warnings.simplefilter("error", InconsistentVersionWarning)
        return joblib.load(io.BytesIO(raw))


def _finite_float_or_none(value: Any) -> Optional[float]:
    """Converts numeric evaluation metrics to native finite float or None for strict JSON."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def validate_input_dataframe(df: pd.DataFrame, min_rows: int = 25) -> pd.DataFrame:
    """
    Validates that the input DataFrame is suitable for stationary feature extraction
    and model training/inference.
    """
    if not isinstance(df, pd.DataFrame):
        raise TypeError(f"Expected pandas DataFrame, got {type(df).__name__}")
    if len(df) < min_rows:
        raise InsufficientDataError(
            f"Need at least {min_rows} observations for stationary model pipeline, got {len(df)}."
        )

    out = df.copy()
    if not out.index.is_monotonic_increasing:
        out = out.sort_index()
    if out.index.duplicated().any():
        out = out[~out.index.duplicated(keep="last")]

    req_cols = ("Close", "High", "Low")
    for col in req_cols:
        if col not in out.columns:
            raise ValueError(f"Missing required price column: '{col}'")

    for col in req_cols:
        series = out[col].astype(float)
        if not np.all(np.isfinite(series)):
            raise ValueError(f"Column '{col}' contains non-finite values (NaN or Inf).")
        if (series <= 0).any():
            raise ValueError(f"Column '{col}' contains non-positive values (<= 0).")

    high = out["High"].astype(float)
    low = out["Low"].astype(float)
    if (high < low).any():
        raise ValueError("High price is less than Low price in one or more bars.")

    return out


def validate_probability_simplex(probs: Dict[str, float]) -> Dict[str, float]:
    """
    Validates that a 3-state probability distribution dictionary is mathematically valid:
    all probabilities in [0, 1] and summing to 1.0 within numerical tolerance.
    """
    expected_keys = {"down", "neutral", "up"}
    if set(probs.keys()) != expected_keys:
        raise ValueError(f"Probabilities must contain keys {expected_keys}, got {set(probs.keys())}")

    total = 0.0
    cleaned = {}
    for k, v in probs.items():
        val = float(v)
        if not math.isfinite(val):
            raise ValueError(f"Probability '{k}' is non-finite: {val}")
        if val < 0.0 or val > 1.0 + 1e-6:
            raise ValueError(f"Probability '{k}' out of range [0, 1]: {val}")
        val = min(max(val, 0.0), 1.0)
        cleaned[k] = val
        total += val

    if abs(total - 1.0) > 1e-4:
        raise ValueError(f"Probabilities do not sum to 1.0 (sum={total:.6f})")

    # Normalize to exact 1.0
    cleaned = {k: float(v / total) for k, v in cleaned.items()}
    return cleaned


def compute_feature_schema_hash(feature_names: Sequence[str]) -> str:
    """Computes SHA-256 fingerprint of the ordered feature column schema."""
    encoded = "|".join(feature_names).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def brier_skill_vs_base_rate(probs, classes, y_true, y_train) -> Dict[str, Any]:
    """Compare the model's probabilities with always quoting the training-set class frequencies.

    beats_base_rate needs a lower Brier score by more than chance (one-sided 5% test on the daily differences).
    shortcut: treats days as independent, use a block bootstrap if overlapping multi-day targets are ever added.
    """
    classes = np.asarray(classes)
    actual = (np.asarray(y_true)[:, None] == classes).astype(float)
    base = (np.asarray(y_train)[:, None] == classes).mean(axis=0)
    gain = ((base - actual) ** 2).sum(axis=1) - ((np.asarray(probs) - actual) ** 2).sum(axis=1)
    se = float(np.std(gain, ddof=1) / math.sqrt(len(gain))) if len(gain) >= 20 else 0.0
    base_brier = float(((base - actual) ** 2).sum(axis=1).mean())
    return {
        "brier_skill_vs_base_rate": round(float(gain.mean()) / base_brier, 4) if base_brier > 0 else None,
        "beats_base_rate": bool(se > 0 and gain.mean() / se > 1.645),
    }


class CalibratedEnsemblePipeline:
    """
    Production-grade end-to-end pipeline integrating the P1.6-selected
    GatedConvictionEnsemble with strict target provenance and reliability guards.
    """

    def __init__(
        self,
        target_type: str = DEFAULT_TARGET_TYPE,
        execution_mode: str = DEFAULT_EXECUTION_MODE,
        conviction_threshold: float = DEFAULT_CONVICTION_THRESHOLD,
        calib_method: str = "sigmoid",
        calib_ratio: float = 0.25,
        purge_gap: Optional[int] = None,
        w_clf: float = 0.50,
        w_reg: float = 0.50,
        w_base: float = 0.00,
        threshold: float = 0.001,
        random_seed: int = 42,
    ):
        if target_type not in VALID_TARGET_TYPES:
            raise ValueError(f"Invalid target_type {target_type!r}. Must be one of {VALID_TARGET_TYPES}.")

        validate_target_execution_compatibility(target_type, execution_mode)

        min_gap = get_minimum_safe_purge_gap(target_type)
        if purge_gap is None:
            purge_gap = min_gap
        elif purge_gap < min_gap:
            raise ValueError(
                f"Requested purge_gap={purge_gap} is unsafe for target {target_type!r}. "
                f"Minimum safe gap is {min_gap}."
            )

        if not 0.0 <= conviction_threshold <= 1.0:
            raise ValueError(f"conviction_threshold must be in [0, 1], got {conviction_threshold}")

        self.target_type = target_type
        self.execution_mode = execution_mode
        self.conviction_threshold = float(conviction_threshold)
        self.calib_method = calib_method
        self.calib_ratio = float(calib_ratio)
        self.purge_gap = int(purge_gap)
        self.w_clf = float(w_clf)
        self.w_reg = float(w_reg)
        self.w_base = float(w_base)
        self.threshold = float(threshold)
        self.random_seed = int(random_seed)

        self.fitted_ = False
        self.feature_names_: List[str] = list(STATIONARY_LR_FEATURE_COLUMNS)
        self.feature_hash_: str = compute_feature_schema_hash(self.feature_names_)
        self.metadata_: Dict[str, Any] = {}

        # Component models
        self.ridge_: Optional[RidgeLogReturnPredictor] = None
        self.classifier_: Optional[CalibratedDirectionalClassifier] = None
        self.blend_: Optional[SignalBlendEnsemble] = None
        self.gated_: Optional[GatedConvictionEnsemble] = None
        self.oos_evaluation_: Dict[str, Any] = {}

    def fit(self, df: pd.DataFrame, ticker: str = "ASSET") -> CalibratedEnsemblePipeline:
        """
        Fits the complete ensemble on historical bars, enforcing chronological
        purging and target provenance across all sub-models.
        """
        clean_df = validate_input_dataframe(df)

        dataset = data_loader.prepare_log_return_regression_data(
            clean_df,
            split_ratio=config.TRAIN_TEST_SPLIT,
            as_dataset=True,
            target_type=self.target_type,
            purge_gap=self.purge_gap,
        )

        self.feature_names_ = list(dataset.feature_names)
        self.feature_hash_ = compute_feature_schema_hash(self.feature_names_)

        # 1. Base Regressor (Ridge)
        self.ridge_ = RidgeLogReturnPredictor(
            cv_splits=5,
            purge_gap=self.purge_gap,
            target_type=self.target_type,
        )

        # 2. Base Classifier + Calibration
        base_lr = LogisticRegressionDirectionalPredictor(
            C=1.0,
            penalty="l2",
            target_type=self.target_type,
            random_state=self.random_seed,
        )
        self.classifier_ = CalibratedDirectionalClassifier(
            base_estimator=base_lr,
            method=self.calib_method,
            calib_ratio=self.calib_ratio,
            calib_purge_gap=self.purge_gap,
            target_type=self.target_type,
        )

        # 3. Probabilistic Blend
        self.blend_ = SignalBlendEnsemble(
            classifier=self.classifier_,
            regressor=self.ridge_,
            baseline=None,
            w_clf=self.w_clf,
            w_reg=self.w_reg,
            w_base=self.w_base,
            threshold=self.threshold,
            target_type=self.target_type,
        )

        # 4. Gated Conviction Ensemble
        self.gated_ = GatedConvictionEnsemble(
            base_predictor=self.blend_,
            conviction_threshold=self.conviction_threshold,
            neutral_class=0,
            target_type=self.target_type,
        )

        # Fit full gated ensemble
        self.gated_.fit(
            dataset.X_train,
            dataset.y_train,
            feature_names=self.feature_names_,
            target_type=self.target_type,
        )

        # Evaluate on held-out test split
        eval_metrics = self.blend_.evaluate(
            dataset.X_test,
            dataset.y_test,
            base_prices=dataset.base_prices_test,
            threshold=self.threshold,
        )
        y_test_dir = compute_directional_targets(dataset.y_test, threshold=self.threshold)
        gating_stats = self.gated_.evaluate_gating(dataset.X_test, y_test_dir)

        skill = brier_skill_vs_base_rate(self.blend_.predict_proba(dataset.X_test), self.blend_.classes_, y_test_dir,
                                         compute_directional_targets(dataset.y_train, threshold=self.threshold))

        conviction_pass_rate = _finite_float_or_none(gating_stats.get("pass_rate"))
        conviction_gated_accuracy = _finite_float_or_none(gating_stats.get("gated_accuracy"))
        beats_base_rate = bool(skill.get("beats_base_rate"))
        effective_pass_rate = conviction_pass_rate if beats_base_rate else 0.0
        effective_gated_accuracy = conviction_gated_accuracy if beats_base_rate else None

        self.oos_evaluation_ = {
            **skill,
            "test_sample_count": int(len(dataset.y_test)),
            "directional_accuracy": _finite_float_or_none(eval_metrics.get("accuracy")),
            "balanced_accuracy": _finite_float_or_none(eval_metrics.get("balanced_accuracy")),
            "brier_score": _finite_float_or_none(eval_metrics.get("brier_score")),
            "log_loss": _finite_float_or_none(eval_metrics.get("log_loss")),
            "return_rmse": _finite_float_or_none(eval_metrics.get("return_rmse")),
            "return_mae": _finite_float_or_none(eval_metrics.get("return_mae")),
            "gating_pass_rate": effective_pass_rate,
            "gated_accuracy": effective_gated_accuracy,
            "conviction_pass_rate": conviction_pass_rate,
            "conviction_gated_accuracy": conviction_gated_accuracy,
        }

        self.metadata_ = {
            "ticker": ticker,
            "fitted_at_utc": datetime.now(timezone.utc).isoformat(),
            "target_type": self.target_type,
            "execution_mode": self.execution_mode,
            "conviction_threshold": self.conviction_threshold,
            "calib_method": self.calib_method,
            "purge_gap": self.purge_gap,
            "n_train_rows": len(dataset.y_train),
            "n_test_rows": len(dataset.y_test),
            "feature_names": self.feature_names_,
            "feature_hash": self.feature_hash_,
            "data_start_date": str(clean_df.index[0])[:10],
            "data_end_date": str(clean_df.index[-1])[:10],
            "train_end_date": str(dataset.feature_dates_train[-1])[:10] if (dataset.feature_dates_train is not None and len(dataset.feature_dates_train) > 0) else "",
            "test_start_date": str(dataset.feature_dates_test[0])[:10] if len(dataset.feature_dates_test) > 0 else "",
        }

        self.fitted_ = True
        return self

    def predict_live(self, df: pd.DataFrame, currency: Optional[str] = None) -> Dict[str, Any]:
        """
        Generates live out-of-sample prediction for the upcoming trading session
        from the most recent settled candle in df.
        """
        if not self.fitted_:
            raise RuntimeError("Pipeline must be fitted before calling predict_live().")

        clean_df = validate_input_dataframe(df, min_rows=15)
        features_1d, latest_close, latest_date = data_loader.build_latest_stationary_feature_row(clean_df)

        if not np.all(np.isfinite(features_1d)):
            raise ValueError("Live feature row contains non-finite values.")

        X_live = features_1d.reshape(1, -1)

        # Probability distribution over {-1, 0, 1}
        probs_matrix = self.gated_.predict_proba(X_live)
        probs_row = probs_matrix[0]
        classes = self.gated_.classes_

        class_to_prob = {int(c): float(p) for c, p in zip(classes, probs_row)}
        prob_dict = {
            "down": class_to_prob.get(-1, 0.0),
            "neutral": class_to_prob.get(0, 0.0),
            "up": class_to_prob.get(1, 0.0),
        }
        validated_probs = validate_probability_simplex(prob_dict)

        conviction_score = float(np.max(probs_row))
        raw_signal = int(classes[np.argmax(probs_row)])
        # Confidence alone never gates: one direction is close to 50% on most days, above any usual threshold. All 300
        # random price series we tried got a BUY or SELL, so the model must also have shown skill on its held-out days.
        gate_reason = None
        if not (self.oos_evaluation_ or {}).get("beats_base_rate"):
            gate_reason = "no_held_out_skill"
        elif conviction_score < self.conviction_threshold:
            gate_reason = "low_conviction"
        is_gated = gate_reason is not None
        predicted_signal = 0 if is_gated else raw_signal

        # Return and price forecast
        expected_log_return = float(self.blend_.predict_return(X_live)[0])
        if not math.isfinite(expected_log_return):
            raise ValueError(f"Predicted log return is non-finite: {expected_log_return}")

        # Clip excessive log return to +/- 20% daily for stability
        clamped_log_return = float(np.clip(expected_log_return, -0.20, 0.20))
        predicted_pct_change = float((math.exp(clamped_log_return) - 1.0) * 100.0)

        # Base price for price reconstruction
        base_price = float(latest_close)
        predicted_price = float(base_price * math.exp(clamped_log_return))

        # Horizon description
        if self.target_type == TARGET_OPEN_TO_OPEN:
            target_def = "ln(Open[t+2] / Open[t+1])"
            horizon_desc = "Execution at next market Open (t+1), holding through Open (t+2)"
            base_price_type = "Latest Close(t) [Execution fills at Open(t+1)]"
        elif self.target_type == TARGET_OPEN_TO_CLOSE:
            target_def = "ln(Close[t+1] / Open[t+1])"
            horizon_desc = "Same-day execution: entry at Open (t+1), exit at Close (t+1)"
            base_price_type = "Latest Close(t) [Execution fills at Open(t+1)]"
        elif self.target_type == TARGET_NEXT_CLOSE_TO_CLOSE:
            target_def = "ln(Close[t+2] / Close[t+1])"
            horizon_desc = "Execution at Close (t+1), holding through Close (t+2)"
            base_price_type = "Latest Close(t)"
        else:
            target_def = "ln(Close[t+1] / Close[t])"
            horizon_desc = "Immediate Close-to-Close horizon"
            base_price_type = "Latest Close(t)"

        signal_label = {1: "LONG / BUY", 0: "NEUTRAL / CASH", -1: "SHORT / SELL"}.get(
            predicted_signal, "UNKNOWN"
        )

        return {
            "model_id": "GatedConvictionEnsemble",
            "model_type": self.gated_.model_type,
            "target_type": self.target_type,
            "target_definition": target_def,
            "execution_mode": self.execution_mode,
            "horizon_description": horizon_desc,
            "generated_ts_utc": datetime.now(timezone.utc).isoformat(),
            "as_of_date": str(latest_date)[:10],
            "base_price": round(base_price, 4),
            "base_price_type": base_price_type,
            "currency": currency or "UNKNOWN",
            "predicted_signal": predicted_signal,
            "signal_label": signal_label,
            "raw_signal": raw_signal,
            "is_gated": is_gated,
            "gate_reason": gate_reason,
            "conviction_score": round(conviction_score, 4),
            "conviction_threshold": self.conviction_threshold,
            "calibrated_probabilities": {k: round(v, 4) for k, v in validated_probs.items()},
            "expected_log_return": round(clamped_log_return, 6),
            "predicted_pct_change": round(predicted_pct_change, 3),
            "predicted_price": round(predicted_price, 4),
            "oos_test_metrics": self.oos_evaluation_,
            "training_metadata": self.metadata_,
            "features_used": self.feature_names_,
            "risk_warning": (
                "Statistical forecast from historical market data. Past performance is no guarantee "
                "of future results. Active trading involves risk of capital loss and execution friction."
            ),
        }

    def save(self, filepath: str) -> str:
        """
        Serializes pipeline artifacts and provenance manifest to a .joblib archive.
        """
        if not self.fitted_:
            raise RuntimeError("Cannot save unfitted pipeline.")

        os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
        payload = {
            "version": _FORMAT_VERSION,
            "saved_at_utc": datetime.now(timezone.utc).isoformat(),
            "target_type": self.target_type,
            "execution_mode": self.execution_mode,
            "conviction_threshold": self.conviction_threshold,
            "calib_method": self.calib_method,
            "purge_gap": self.purge_gap,
            "feature_names": self.feature_names_,
            "feature_hash": self.feature_hash_,
            "metadata": self.metadata_,
            "oos_evaluation": self.oos_evaluation_,
            "ridge": self.ridge_,
            "classifier": self.classifier_,
            "blend": self.blend_,
            "gated": self.gated_,
        }
        target_dir = os.path.dirname(os.path.abspath(filepath))
        os.makedirs(target_dir, exist_ok=True)
        hmac_key = os.getenv("CAL_PIPELINE_HMAC_KEY", "").strip()
        if hmac_key and len(hmac_key) < _MIN_HMAC_KEY_LEN:
            raise ValueError(
                f"CAL_PIPELINE_HMAC_KEY must be at least {_MIN_HMAC_KEY_LEN} characters long."
            )

        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target_dir, prefix=".tmp_", suffix=".ckpt", delete=False
            ) as tmp_f:
                tmp_path = tmp_f.name
                if hmac_key:
                    buf = io.BytesIO()
                    joblib.dump(payload, buf, compress=3)
                    payload_bytes = buf.getvalue()
                    digest = hmac.new(hmac_key.encode("utf-8"), payload_bytes, hashlib.sha256).digest()
                    tmp_f.write(_SIGNED_ENVELOPE_MAGIC)
                    tmp_f.write(digest)
                    tmp_f.write(payload_bytes)
                else:
                    _logger.warning(
                        "CAL_PIPELINE_HMAC_KEY is not configured; saving %s with feature_hash only (no HMAC signature).",
                        filepath,
                    )
                    joblib.dump(payload, tmp_f, compress=3)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(tmp_path, filepath)
            tmp_path = None
        except BaseException:  # Ctrl+C and exit included: never leave a half-written file behind
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    _logger.warning("Failed to remove temporary checkpoint file: %s", tmp_path)
            raise
        _logger.info("Saved CalibratedEnsemblePipeline to %s", filepath)
        return filepath

    @classmethod
    def load(
        cls, filepath: str, expected_target_type: Optional[str] = None, allow_unsigned: bool = False,
    ) -> CalibratedEnsemblePipeline:
        """
        Loads and validates a serialized pipeline: HMAC-SHA256 signature before
        deserialization, feature schema hash, and target provenance.

        Reading the file can run code hidden in it, and the feature hash is checked
        only afterwards. Without CAL_PIPELINE_HMAC_KEY the caller must therefore say
        allow_unsigned=True, for a file it made itself.
        """
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Pipeline checkpoint file not found: {filepath}")

        with open(filepath, "rb") as f:
            raw = f.read()

        hmac_key = os.getenv("CAL_PIPELINE_HMAC_KEY", "").strip()
        if hmac_key:
            if len(hmac_key) < _MIN_HMAC_KEY_LEN:
                raise ValueError(
                    f"CAL_PIPELINE_HMAC_KEY must be at least {_MIN_HMAC_KEY_LEN} characters long."
                )
            if not raw.startswith(_SIGNED_ENVELOPE_MAGIC):
                raise ValueError(
                    "Unsigned pipeline checkpoint rejected because CAL_PIPELINE_HMAC_KEY is configured."
                )
            header_len = len(_SIGNED_ENVELOPE_MAGIC) + _SIGNED_DIGEST_LEN
            if len(raw) <= header_len:
                raise ValueError("Malformed signed pipeline checkpoint envelope.")
            actual_sig = raw[len(_SIGNED_ENVELOPE_MAGIC):header_len]
            payload_bytes = raw[header_len:]
            expected_sig = hmac.new(hmac_key.encode("utf-8"), payload_bytes, hashlib.sha256).digest()
            if not hmac.compare_digest(actual_sig, expected_sig):
                raise ValueError("Pipeline checkpoint HMAC-SHA256 verification failed.")
            try:
                payload = _deserialize(payload_bytes)
            except Exception as e:
                raise ValueError(f"Failed to deserialize verified pipeline payload: {e}") from e
        else:
            if raw.startswith(_SIGNED_ENVELOPE_MAGIC):
                raise ValueError(
                    "Signed pipeline checkpoint requires CAL_PIPELINE_HMAC_KEY to verify HMAC-SHA256 signature."
                )
            if not allow_unsigned:
                raise ValueError(
                    "Unsigned pipeline checkpoint refused: set CAL_PIPELINE_HMAC_KEY, or pass allow_unsigned=True for a file you made yourself."
                )
            try:
                payload = _deserialize(raw)
            except Exception as e:
                raise ValueError(f"Failed to deserialize pipeline checkpoint: {e}") from e

        if not isinstance(payload, dict):
            raise ValueError("Invalid pipeline checkpoint payload: expected dict.")
        if payload.get("version") != _FORMAT_VERSION:
            raise ValueError(f"Pipeline checkpoint format {payload.get('version')!r} is not supported (expected {_FORMAT_VERSION!r}); train and save the model again.")

        saved_feature_names = payload.get("feature_names")
        if not saved_feature_names or not isinstance(saved_feature_names, (list, tuple)):
            raise ValueError("Pipeline checkpoint is missing valid feature_names.")
        saved_feature_hash = payload.get("feature_hash")
        expected_feature_hash = compute_feature_schema_hash(saved_feature_names)
        if not isinstance(saved_feature_hash, str) or not hmac.compare_digest(saved_feature_hash, expected_feature_hash):
            raise ValueError(
                f"Feature schema hash mismatch: artifact claims {saved_feature_hash!r}, "
                f"computed {expected_feature_hash!r} from feature_names."
            )

        saved_target = payload.get("target_type")
        if expected_target_type and saved_target != expected_target_type:
            raise TargetProvenanceError(
                f"Loaded model target {saved_target!r} does not match expected {expected_target_type!r}."
            )

        pipeline = cls(
            target_type=saved_target,
            execution_mode=payload.get("execution_mode", DEFAULT_EXECUTION_MODE),
            conviction_threshold=payload.get("conviction_threshold", DEFAULT_CONVICTION_THRESHOLD),
            calib_method=payload.get("calib_method", "sigmoid"),
            purge_gap=payload.get("purge_gap", 1),
        )
        pipeline.feature_names_ = payload.get("feature_names", list(STATIONARY_LR_FEATURE_COLUMNS))
        pipeline.feature_hash_ = payload.get("feature_hash", compute_feature_schema_hash(pipeline.feature_names_))
        pipeline.metadata_ = payload.get("metadata", {})
        raw_oos = payload.get("oos_evaluation") or {}
        pipeline.oos_evaluation_ = {
            k: (
                int(v) if k == "test_sample_count" and v is not None
                else (v if k == "beats_base_rate" and isinstance(v, bool) else _finite_float_or_none(v))
            )
            for k, v in raw_oos.items()
        }
        pipeline.ridge_ = payload.get("ridge")
        pipeline.classifier_ = payload.get("classifier")
        pipeline.blend_ = payload.get("blend")
        pipeline.gated_ = payload.get("gated")
        pipeline.fitted_ = True

        _logger.info("Loaded and verified CalibratedEnsemblePipeline from %s (target=%s)", filepath, saved_target)
        return pipeline


def run_calibrated_ensemble_pipeline(
    df: Optional[pd.DataFrame] = None,
    ticker: Optional[str] = None,
    period: str = "2y",
    target_type: str = DEFAULT_TARGET_TYPE,
    conviction_threshold: float = DEFAULT_CONVICTION_THRESHOLD,
    execution_mode: str = DEFAULT_EXECUTION_MODE,
    save_path: Optional[str] = None,
    currency: Optional[str] = None,
) -> Dict[str, Any]:
    """
    High-level entry point: fetches data if needed, fits the calibrated ensemble,
    evaluates performance, generates live forecast, and optionally serializes the model.
    """
    if df is None:
        if not ticker:
            raise ValueError("Either df or ticker must be provided.")
        df = data_loader.fetch_stock_data(ticker=ticker, period=period)

    clean_df = validate_input_dataframe(df)

    pipeline = CalibratedEnsemblePipeline(
        target_type=target_type,
        execution_mode=execution_mode,
        conviction_threshold=conviction_threshold,
    )
    pipeline.fit(clean_df, ticker=ticker or "ASSET")

    forecast = pipeline.predict_live(clean_df, currency=currency)

    if save_path:
        pipeline.save(save_path)
        forecast["saved_checkpoint_path"] = save_path

    return {
        "status": "success",
        "pipeline": pipeline,
        "forecast": forecast,
        "oos_metrics": pipeline.oos_evaluation_,
        "metadata": pipeline.metadata_,
    }
