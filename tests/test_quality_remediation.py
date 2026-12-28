"""Unit tests for quality remediation: shared backtest metrics, atomic pipeline save,
CSV/PDF null and ₹ safety, conformal min_obs enforcement, and warning on skipped annualization."""

import os
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import backtest
import backtest_metrics
import evaluation as ev
from models import calibrated_pipeline as cp
from webapp import export_utils


def test_shared_backtest_metrics_helpers():
    vals = np.array([100.0, 120.0, 90.0, 110.0])
    dd, max_dd = backtest_metrics.compute_drawdowns(vals)
    assert dd[0] == 0.0
    assert max_dd == pytest.approx(-25.0)

    rets = np.array([0.01, -0.02, 0.03, 0.015, -0.005])
    s_pop = backtest_metrics.compute_sharpe_ratio(rets, 0.0, 252, ddof=0, min_std=0.0)
    s_samp = backtest_metrics.compute_sharpe_ratio(rets, 0.0, 252, ddof=1, min_std=1e-9)
    assert s_pop is not None and s_samp is not None and s_pop > s_samp

    assert backtest_metrics.compute_sharpe_ratio(np.array([0.01]), 0.0) is None
    assert backtest_metrics.compute_sharpe_ratio(np.array([0.01, 0.01]), 0.0) is None

    so = backtest_metrics.compute_sortino_ratio(rets, 0.0, 252, min_std=0.0)
    assert so is not None and so > 0.0
    assert backtest_metrics.compute_sortino_ratio(np.array([0.01, 0.02]), 0.0) is None

    assert backtest_metrics.compute_calmar_ratio(20.0, -10.0) == pytest.approx(2.0)
    assert backtest_metrics.compute_calmar_ratio(20.0, 0.0) is None
    assert backtest_metrics.compute_calmar_ratio(None, -10.0) is None

    wr, pf = backtest_metrics.compute_trade_stats([10.0, -5.0, 15.0])
    assert wr == pytest.approx(200.0 / 3.0)
    assert pf == pytest.approx(5.0)
    wr_win, pf_win = backtest_metrics.compute_trade_stats([10.0, 5.0])
    assert wr_win == 100.0 and pf_win is None
    assert backtest_metrics.compute_trade_stats([]) == (None, None)


def test_backtest_logs_warning_on_bad_annualization_date(caplog):
    dates = ["not-a-date-0", "not-a-date-1", "not-a-date-2", "not-a-date-3"]
    actual = np.array([100.0, 102.0, 101.0, 103.0])
    pred = np.array([100.0, 101.0, 103.0, 102.0])
    with caplog.at_level("WARNING", logger="backtest"):
        res = backtest.run_backtest(dates, actual, pred, buy_threshold_pct=0.5, sell_threshold_pct=-0.5)
    assert res.annualized_return_pct is None
    assert any("Annualized return calculation skipped" in r.message for r in caplog.records)


def test_pipeline_save_is_atomic_on_failure(tmp_path, monkeypatch):
    ckpt = tmp_path / "pipeline.joblib"
    sentinel = b"ORIGINAL_GOOD_CHECKPOINT_BYTES"
    ckpt.write_bytes(sentinel)

    pipe = cp.CalibratedEnsemblePipeline()
    pipe.fitted_ = True
    pipe.feature_names_ = ["f1", "f2"]
    pipe.feature_hash_ = cp.compute_feature_schema_hash(pipe.feature_names_)
    pipe.metadata_ = {"unit": "test"}
    pipe.oos_evaluation_ = {"test_sample_count": 10}

    def boom(*args, **kwargs):
        # Simulate writing partial bytes before crashing
        target = args[1]
        if hasattr(target, "write"):
            target.write(b"PARTIAL_CORRUPT")
        raise IOError("simulated disk failure")

    # 1. Unsigned path failure
    monkeypatch.delenv("CAL_PIPELINE_HMAC_KEY", raising=False)
    monkeypatch.setattr(cp.joblib, "dump", boom)
    with pytest.raises(IOError, match="simulated disk failure"):
        pipe.save(str(ckpt))
    assert ckpt.read_bytes() == sentinel
    assert list(tmp_path.glob(".tmp_*.ckpt")) == []

    # 2. Signed HMAC path failure
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "x" * 32)
    with pytest.raises(IOError, match="simulated disk failure"):
        pipe.save(str(ckpt))
    assert ckpt.read_bytes() == sentinel
    assert list(tmp_path.glob(".tmp_*.ckpt")) == []


def test_build_csv_handles_none_and_nan_prices():
    result = {
        "ticker": "INFY.NS",
        "lr_eval": {"rmse": None, "mae": float("nan"), "r2": 0.5, "mape": float("inf"), "accuracy_pct": 52.0},
        "lstm_eval": {"rmse": 1.2, "mae": 0.8, "r2": None, "mape": 1.5, "accuracy_pct": None},
        "final_ensemble": {
            "current_price": None,
            "final_predicted_price": float("nan"),
            "predicted_pct_change": None,
        },
        "final_signal": {"action": "HOLD"},
        "export_rows": [
            {"date": "2026-01-01", "actual": None, "lr_predicted": float("nan"), "lstm_predicted": 1500.25},
            {"date": "2026-01-02", "actual": 1510.5, "lr_predicted": float("inf"), "lstm_predicted": None},
        ],
    }
    text = export_utils.build_csv(result)
    assert "Current Price,n/a" in text
    assert "Predicted Next Price (Ensemble),n/a" in text
    assert "Predicted % Change,n/a" in text
    assert "2026-01-01,,,1500.2500" in text
    assert "2026-01-02,1510.5000,," in text


def test_build_pdf_unicode_rupee_and_helvetica_fallback():
    result = {
        "ticker": "INFY.NS <script> ₹",
        "lr_eval": {"rmse": 1.0, "mae": 0.5, "r2": 0.2, "mape": 1.2, "accuracy_pct": 55.0},
        "lstm_eval": {"rmse": None, "mae": None, "r2": None, "mape": None, "accuracy_pct": None},
        "final_ensemble": {"current_price": 1500.0, "final_predicted_price": None, "predicted_pct_change": None},
        "final_signal": {"action": "HOLD", "reasoning": "Price ₹1500 <script>alert(1)</script> Café"},
        "charts": {},
        "export_rows": [],
    }
    pdf_unicode = export_utils.build_pdf(result)
    assert isinstance(pdf_unicode, bytes) and pdf_unicode.startswith(b"%PDF-")

    # Force Helvetica fallback path (e.g. environment without matplotlib TTF)
    with mock.patch.object(export_utils, "_register_unicode_fonts", return_value=("Helvetica", "Helvetica-Bold")):
        pdf_fallback = export_utils.build_pdf(result)
        assert isinstance(pdf_fallback, bytes) and pdf_fallback.startswith(b"%PDF-")
    assert export_utils._pdf_text("₹1500 <x>", False) == "INR 1500 &lt;x&gt;"
    assert export_utils._pdf_text("₹1500 <x>", True) == "₹1500 &lt;x&gt;"


def _make_aligned_frame(n_rows: int) -> pd.DataFrame:
    dates = pd.bdate_range("2025-01-01", periods=n_rows)
    rng = np.random.default_rng(7)
    actual = 100.0 + np.cumsum(rng.normal(0.0, 1.0, size=n_rows))
    pred = actual + rng.normal(0.0, 0.5, size=n_rows)
    base = np.r_[actual[0], actual[:-1]]
    return pd.DataFrame(
        {"actual": actual, "lr_lstm_ensemble": pred, "naive": base, "base": base},
        index=[d.strftime("%Y-%m-%d") for d in dates],
    )


def test_conformal_interval_enforces_min_obs_boundary():
    # _abs_return_residuals drops non-positive/missing; here all n rows are usable.
    n = ev.CONFORMAL_MIN_CAL + ev.CONFORMAL_MIN_EVAL + 5
    f = _make_aligned_frame(n)

    # Strictly below min_obs (n == min_obs - 1) -> explicit insufficient_evaluation_data
    res_below = ev.conformal_interval(f, "lr_lstm_ensemble", 100.0, 100.0, min_obs=n + 1)
    assert res_below["status"] == "insufficient_evaluation_data"
    assert res_below["min_obs"] == n + 1
    assert res_below["n_residuals"] == n

    # Exactly at min_obs (n == min_obs) -> proceeds to forecast_interval and succeeds
    res_eq = ev.conformal_interval(f, "lr_lstm_ensemble", 100.0, 100.0, min_obs=n)
    assert res_eq["status"] == "ok"
    assert res_eq["low"] < res_eq["high"]

    with pytest.raises(ValueError, match="min_obs"):
        ev.conformal_interval(f, "lr_lstm_ensemble", 100.0, 100.0, min_obs=0)
