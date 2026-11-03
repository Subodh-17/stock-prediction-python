"""
tests/test_p1_7_integration.py
-------------------------------
Integration Test Suite for Phase P1.7: Model Integration & Engineering.

Verifies:
  1. CalibratedEnsemblePipeline end-to-end execution.
  2. Target provenance enforcement across all sub-models.
  3. Chronological validation & minimum safe purge gap enforcement.
  4. Numerical bounds, probability simplex invariants, and data validation guards.
  5. Checkpoint serialization, HMAC/schema integrity, and safe loading.
  6. Integration with pipeline.run_pipeline and forecast_service.
  7. API v2 endpoints (/api/v2/forecast/calibrated, /api/v2/backtest/calibrated).
"""

import os
import tempfile
import pytest
import numpy as np
import pandas as pd

from data_loader import (
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
    TARGET_CLOSE_TO_CLOSE,
    InsufficientDataError,
    get_minimum_safe_purge_gap,
)
from models.calibrated_pipeline import (
    CalibratedEnsemblePipeline,
    run_calibrated_ensemble_pipeline,
    validate_input_dataframe,
    validate_probability_simplex,
)
from models.backtesting import TargetProvenanceError


@pytest.fixture
def synthetic_ohlcv_df():
    """Generates 80 daily bars of clean synthetic OHLCV data."""
    dates = pd.date_range("2024-01-01", periods=80, freq="D")
    rng = np.random.default_rng(42)
    log_rets = rng.normal(0.0005, 0.015, size=80)
    prices = 150.0 * np.exp(np.cumsum(log_rets))

    df = pd.DataFrame(
        {
            "Open": prices * (1.0 + rng.normal(0.0, 0.002, 80)),
            "High": prices * 1.015,
            "Low": prices * 0.985,
            "Close": prices,
            "Volume": rng.integers(100000, 500000, size=80),
        },
        index=dates,
    )
    return df


def test_calibrated_pipeline_end_to_end(synthetic_ohlcv_df):
    """Verifies end-to-end training and live inference of the integrated pipeline."""
    pipeline = CalibratedEnsemblePipeline(
        target_type=TARGET_OPEN_TO_OPEN,
        execution_mode="next_open",
        conviction_threshold=0.40,
    )
    pipeline.fit(synthetic_ohlcv_df, ticker="TEST_TICKER")

    assert pipeline.fitted_ is True
    assert pipeline.ridge_ is not None
    assert pipeline.classifier_ is not None
    assert pipeline.blend_ is not None
    assert pipeline.gated_ is not None

    forecast = pipeline.predict_live(synthetic_ohlcv_df)

    assert forecast["model_id"] == "GatedConvictionEnsemble"
    assert forecast["target_type"] == TARGET_OPEN_TO_OPEN
    assert forecast["execution_mode"] == "next_open"
    assert forecast["predicted_signal"] in (-1, 0, 1)
    assert 0.0 <= forecast["conviction_score"] <= 1.0
    assert 0.0 <= forecast["conviction_threshold"] <= 1.0

    probs = forecast["calibrated_probabilities"]
    assert set(probs.keys()) == {"down", "neutral", "up"}
    assert abs(sum(probs.values()) - 1.0) < 1e-4

    assert np.isfinite(forecast["expected_log_return"])
    assert np.isfinite(forecast["predicted_pct_change"])
    assert forecast["predicted_price"] > 0.0
    assert "risk_warning" in forecast


def test_target_provenance_enforcement(synthetic_ohlcv_df):
    """Verifies that mismatched execution modes and targets raise ValueError/TargetProvenanceError."""
    with pytest.raises(ValueError):
        # open_to_open cannot execute on next_close
        CalibratedEnsemblePipeline(
            target_type=TARGET_OPEN_TO_OPEN,
            execution_mode="next_close",
        )

    # Valid execution mode should construct cleanly
    p = CalibratedEnsemblePipeline(
        target_type=TARGET_OPEN_TO_OPEN,
        execution_mode="next_open",
    )
    assert p.target_type == TARGET_OPEN_TO_OPEN


def test_chronological_purge_gap_enforcement():
    """Verifies that requested purge gaps smaller than the mathematical minimum raise ValueError."""
    min_gap = get_minimum_safe_purge_gap(TARGET_OPEN_TO_OPEN)
    assert min_gap >= 1

    with pytest.raises(ValueError, match="unsafe for target"):
        CalibratedEnsemblePipeline(
            target_type=TARGET_OPEN_TO_OPEN,
            purge_gap=0,  # Below min safe gap of 1
        )


def test_numerical_guards_and_validation(synthetic_ohlcv_df):
    """Verifies that invalid data, non-positive prices, and invalid probabilities are rejected."""
    # 1. Non-positive price
    bad_df = synthetic_ohlcv_df.copy()
    bad_df.iloc[10, bad_df.columns.get_loc("Close")] = -5.0
    with pytest.raises(ValueError, match="non-positive"):
        validate_input_dataframe(bad_df)

    # 2. High < Low violation
    bad_hl = synthetic_ohlcv_df.copy()
    bad_hl.iloc[5, bad_hl.columns.get_loc("High")] = 50.0
    bad_hl.iloc[5, bad_hl.columns.get_loc("Low")] = 100.0
    with pytest.raises(ValueError, match="High price is less than Low price"):
        validate_input_dataframe(bad_hl)

    # 3. Insufficient data
    with pytest.raises(InsufficientDataError):
        validate_input_dataframe(synthetic_ohlcv_df.iloc[:10])

    # 4. Probability simplex validation
    valid_probs = {"down": 0.30, "neutral": 0.20, "up": 0.50}
    clean = validate_probability_simplex(valid_probs)
    assert abs(sum(clean.values()) - 1.0) < 1e-6

    # Probabilities not summing to 1
    invalid_sum = {"down": 0.50, "neutral": 0.50, "up": 0.50}
    with pytest.raises(ValueError, match="do not sum to 1.0"):
        validate_probability_simplex(invalid_sum)


def test_serialization_and_artifact_integrity(synthetic_ohlcv_df):
    """Verifies checkpoint saving, reloading, and target provenance validation upon loading."""
    pipeline = CalibratedEnsemblePipeline(
        target_type=TARGET_OPEN_TO_OPEN,
        execution_mode="next_open",
        conviction_threshold=0.40,
    )
    pipeline.fit(synthetic_ohlcv_df, ticker="TEST_SERIALIZE")

    with tempfile.TemporaryDirectory() as tmpdir:
        save_file = os.path.join(tmpdir, "calibrated_model.joblib")
        pipeline.save(save_file)

        # 1. Reload and verify equivalence
        loaded = CalibratedEnsemblePipeline.load(save_file, expected_target_type=TARGET_OPEN_TO_OPEN)
        f1 = pipeline.predict_live(synthetic_ohlcv_df)
        f2 = loaded.predict_live(synthetic_ohlcv_df)

        assert f1["predicted_signal"] == f2["predicted_signal"]
        assert f1["conviction_score"] == f2["conviction_score"]
        assert f1["calibrated_probabilities"] == f2["calibrated_probabilities"]

        # 2. Target provenance check on load
        with pytest.raises(TargetProvenanceError):
            CalibratedEnsemblePipeline.load(save_file, expected_target_type=TARGET_OPEN_TO_CLOSE)


def test_pipeline_module_integration(synthetic_ohlcv_df):
    """Verifies that pipeline.run_pipeline cleanly integrates calibrated ensemble results."""
    import pipeline

    res = pipeline.run_pipeline(
        ticker="SYNTH_TEST",
        df=synthetic_ohlcv_df,
        epochs=1,
        skip_llm=True,
        verbose=False,
        include_calibrated_ensemble=True,
    )

    assert "calibrated_ensemble" in res
    cal = res["calibrated_ensemble"]
    assert cal is not None
    assert cal.get("model_id") == "GatedConvictionEnsemble"
    assert cal.get("predicted_signal") in (-1, 0, 1)


def test_api_v2_calibrated_routes():
    """Verifies Flask API v2 endpoints for calibrated forecast and backtest."""
    from webapp.app import app

    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["csrf_token"] = "valid_csrf_token_test"

        # 1. POST /api/v2/forecast/calibrated
        resp = c.post(
            "/api/v2/forecast/calibrated",
            headers={"X-CSRF-Token": "valid_csrf_token_test"},
            json={"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.40},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["model_id"] == "GatedConvictionEnsemble"
        assert data["target_type"] == "open_to_open"
        assert "calibrated_probabilities" in data

        # 2. CSRF rejection test
        resp_csrf = c.post(
            "/api/v2/forecast/calibrated",
            headers={"X-CSRF-Token": "wrong_token"},
            json={"symbol": "AAPL"},
        )
        assert resp_csrf.status_code == 403

        # 3. POST /api/v2/backtest/calibrated
        resp_bt = c.post(
            "/api/v2/backtest/calibrated",
            headers={"X-CSRF-Token": "valid_csrf_token_test"},
            json={"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.40, "cost_bps": 5.0},
        )
        assert resp_bt.status_code == 200
        bt_data = resp_bt.get_json()
        assert "net_return_pct" in bt_data
        assert "trade_count" in bt_data
        assert "equity_curve" in bt_data
