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
        loaded = CalibratedEnsemblePipeline.load(save_file, expected_target_type=TARGET_OPEN_TO_OPEN, allow_unsigned=True)
        f1 = pipeline.predict_live(synthetic_ohlcv_df)
        f2 = loaded.predict_live(synthetic_ohlcv_df)

        assert f1["predicted_signal"] == f2["predicted_signal"]
        assert f1["conviction_score"] == f2["conviction_score"]
        assert f1["calibrated_probabilities"] == f2["calibrated_probabilities"]

        # 2. Target provenance check on load
        with pytest.raises(TargetProvenanceError):
            CalibratedEnsemblePipeline.load(save_file, expected_target_type=TARGET_OPEN_TO_CLOSE, allow_unsigned=True)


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


# ------------------------------------------------------------------------------------------------------
# API v2 calibrated routes -- fully offline.
#
# The routes run through Flask's test client with their real logic: CSRF/origin checks, rate limiting,
# parameter validation, instrument resolution, MarketDataService.get_history (period validation, caching,
# data-quality report, bar serialisation), MarketDataService.get_quote (freshness classification),
# partial-bar removal, the calibrated pipeline and the backtest engine. Only the two outbound provider calls
# are replaced with deterministic fixtures:
#   * the quote provider list            -> one fake "yahoo" QuoteProvider returning a fixed raw quote;
#   * data_sources.yfinance_source.fetch -> synthetic business-day bars from tests/v17_helpers.py.
# The fixture-backed service is injected through market_data.get_service (the seam every route calls), so
# the process-wide singleton is never touched. A guard fails the test on ANY outbound network attempt.
# ------------------------------------------------------------------------------------------------------
from tests.offline_market import NetworkBlocked as _NetworkBlocked, no_network, offline_market  # noqa: E402,F401

_CSRF = "valid_csrf_token_test"


@pytest.fixture
def api_client():
    from webapp.app import app
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["csrf_token"] = _CSRF
        yield c


def _post(c, path, body, token=_CSRF):
    return c.post(path, headers={"X-CSRF-Token": token}, json=body)


def test_no_network_guard_blocks_outbound_calls(no_network):
    """The guard used by the calibrated-route tests really stops each transport (and records it)."""
    import socket
    import requests
    import yfinance
    import curl_cffi.requests as curl_requests

    probes = [
        lambda: socket.create_connection(("203.0.113.10", 443), timeout=1),     # TEST-NET-3, never routable
        lambda: requests.get("https://query1.finance.yahoo.com/", timeout=1),
        lambda: curl_requests.get("https://query1.finance.yahoo.com/", timeout=1),
        lambda: yfinance.download("AAPL", period="5d", progress=False),
        lambda: yfinance.Ticker("AAPL"),
    ]
    for probe in probes:
        with pytest.raises(_NetworkBlocked):
            probe()
    assert len(no_network) == len(probes)
    no_network.clear()          # expected attempts; keep the fixture's teardown assertion for real leaks


def test_api_v2_calibrated_routes(offline_market, api_client):
    """Calibrated forecast + backtest through their real route logic, on fixture market data, offline."""
    import math
    m, c = offline_market, api_client
    first_bar, last_bar = str(m.bars.index[0])[:10], str(m.bars.index[-1])[:10]

    # 1. POST /api/v2/forecast/calibrated (default target open_to_open -> next_open execution)
    resp = _post(c, "/api/v2/forecast/calibrated", {"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.40})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["model_id"] == "GatedConvictionEnsemble"
    assert data["target_type"] == "open_to_open"
    assert data["execution_mode"] == "next_open"
    assert data["conviction_threshold"] == pytest.approx(0.40)
    assert data["instrument"]["symbol"] == "AAPL" and data["currency"] == "USD"
    # The forecast is anchored to the fixture's last settled bar, not to "today".
    assert data["as_of_date"] == last_bar
    assert data["base_price"] == pytest.approx(float(m.bars["Close"].iloc[-1]), abs=1e-3)
    assert data["dropped_partial_bar"] is None
    assert data["predicted_signal"] in (-1, 0, 1)
    probs = data["calibrated_probabilities"]
    assert probs and all(0.0 <= v <= 1.0 for v in probs.values())
    assert sum(probs.values()) == pytest.approx(1.0, abs=1e-3)
    assert 0.0 <= data["conviction_score"] <= 1.0
    assert math.isfinite(data["predicted_price"]) and math.isfinite(data["expected_log_return"])
    assert "guarantee" in data["risk_warning"].lower()
    # The route really went through the (fixture-backed) market-data service with the requested inputs.
    assert m.history_calls == [("AAPL", "1y", "1d")]
    assert m.quote_provider.calls == 1

    # Determinism: the same request on the same fixture yields the same forecast (history now served from cache).
    again = _post(c, "/api/v2/forecast/calibrated", {"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.40}).get_json()
    for k in ("predicted_signal", "calibrated_probabilities", "expected_log_return", "predicted_price", "conviction_score"):
        assert again[k] == data[k], k
    assert m.history_calls == [("AAPL", "1y", "1d")]

    # 2. CSRF rejection
    resp_csrf = _post(c, "/api/v2/forecast/calibrated", {"symbol": "AAPL"}, token="wrong_token")
    assert resp_csrf.status_code == 403

    # 3. POST /api/v2/backtest/calibrated
    resp_bt = _post(c, "/api/v2/backtest/calibrated",
                    {"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.40, "cost_bps": 5.0})
    assert resp_bt.status_code == 200, resp_bt.get_json()
    bt = resp_bt.get_json()
    assert bt["target_type"] == "open_to_open" and bt["execution_mode"] == "next_open"
    assert bt["strategy_name"] == "GatedConvictionEnsemble (c=0.40)"
    assert bt["initial_capital"] == pytest.approx(100000.0)
    for k in ("net_return_pct", "gross_return_pct", "final_equity", "max_drawdown_pct", "total_friction_cost"):
        assert isinstance(bt[k], (int, float)) and math.isfinite(bt[k]), k
    assert isinstance(bt["trade_count"], int) and bt["trade_count"] >= 0
    assert bt["total_friction_cost"] >= 0.0
    curve = bt["equity_curve"]
    assert curve, "equity curve must not be empty"
    dates = [p["date"] for p in curve]
    assert dates == sorted(dates) and first_bar <= dates[0] and dates[-1] <= last_bar   # out-of-sample, inside the fixture
    assert all(math.isfinite(p["equity"]) and p["equity"] > 0 for p in curve)
    assert "simulated" in bt["risk_warning"].lower()

    # 4. Target/execution alignment (BUG-03 regression): next_close_to_close must pair with next_close.
    for path in ("/api/v2/forecast/calibrated", "/api/v2/backtest/calibrated"):
        r = _post(c, path, {"symbol": "AAPL", "period": "1y", "target_type": "next_close_to_close"})
        assert r.status_code == 200, (path, r.get_json())
        assert r.get_json()["target_type"] == "next_close_to_close"
        assert r.get_json()["execution_mode"] == "next_close"

    assert m.network_attempts == []


@pytest.mark.parametrize("path, body, code", [
    ("/api/v2/forecast/calibrated", {}, "invalid_symbol"),
    ("/api/v2/forecast/calibrated", {"symbol": "AAPL", "conviction_threshold": 1.5}, "invalid_parameter"),
    ("/api/v2/forecast/calibrated", {"symbol": "AAPL", "conviction_threshold": "abc"}, "invalid_parameter"),
    ("/api/v2/forecast/calibrated", {"symbol": "AAPL", "target_type": "tomorrow"}, "invalid_parameter"),
    ("/api/v2/backtest/calibrated", {}, "invalid_symbol"),
    ("/api/v2/backtest/calibrated", {"symbol": "AAPL", "cost_bps": -1}, "invalid_parameter"),
    ("/api/v2/backtest/calibrated", {"symbol": "AAPL", "initial_capital": 0}, "invalid_parameter"),
    ("/api/v2/backtest/calibrated", {"symbol": "AAPL", "target_type": "tomorrow"}, "invalid_parameter"),
])
def test_api_v2_calibrated_routes_validation(offline_market, api_client, path, body, code):
    """Invalid input is rejected with a structured 400 before any market data is requested."""
    resp = _post(api_client, path, body)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == code
    assert offline_market.history_calls == [] and offline_market.quote_provider.calls == 0


def test_api_v2_calibrated_routes_provider_outage(offline_market, api_client, monkeypatch):
    """A history-provider failure surfaces as a structured 502, never as a fabricated forecast or backtest."""
    from data_sources import yfinance_source
    from data_sources.base import DataSourceError

    def outage(*a, **k):
        raise DataSourceError("yfinance returned no data for 'AAPL' (fixture outage)")
    monkeypatch.setattr(yfinance_source, "fetch", outage)

    for path in ("/api/v2/forecast/calibrated", "/api/v2/backtest/calibrated"):
        resp = _post(api_client, path, {"symbol": "AAPL", "period": "1y"})
        assert resp.status_code == 502, resp.get_json()
        body = resp.get_json()
        assert body["error"] == "data_unavailable"
        assert "predicted_price" not in body and "equity_curve" not in body


def test_calibrated_pipeline_and_api_gating_semantics_and_strict_json(offline_market, api_client):
    """F-BE-03: CalibratedEnsemblePipeline & /api/v2/forecast/calibrated use directional targets and valid strict JSON."""
    import json
    from data_loader import compute_directional_targets, prepare_log_return_regression_data

    m, c = offline_market, api_client

    # 1. Pipeline directly: fixture bars lack held-out skill (beats_base_rate=False),
    # so live effective gating_pass_rate must be 0.0 and gated_accuracy must be None,
    # while conviction_pass_rate / conviction_gated_accuracy preserve the conviction-only stats.
    res = run_calibrated_ensemble_pipeline(df=m.bars, ticker="AAPL", conviction_threshold=0.40)
    oos = res["forecast"]["oos_test_metrics"]
    assert oos["beats_base_rate"] is False
    assert oos["gating_pass_rate"] == pytest.approx(0.0)
    assert oos["gated_accuracy"] is None
    assert oos["conviction_pass_rate"] == pytest.approx(1.0)
    assert oos["conviction_gated_accuracy"] == pytest.approx(oos["directional_accuracy"])

    ds = prepare_log_return_regression_data(
        m.bars, as_dataset=True, target_type=res["pipeline"].target_type, purge_gap=res["pipeline"].purge_gap
    )
    y_dir = compute_directional_targets(ds.y_test, threshold=res["pipeline"].threshold)
    expected_gstats = res["pipeline"].gated_.evaluate_gating(ds.X_test, y_dir)
    assert oos["conviction_gated_accuracy"] == pytest.approx(expected_gstats["gated_accuracy"])
    json.dumps(res["forecast"], allow_nan=False)

    # 2. HTTP endpoint with active gating (c=0.40)
    r_active = _post(c, "/api/v2/forecast/calibrated", {"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.40})
    assert r_active.status_code == 200
    raw_active = r_active.get_data(as_text=True)
    assert "NaN" not in raw_active and "Infinity" not in raw_active
    d_active = json.loads(raw_active)
    json.dumps(d_active, allow_nan=False)
    m_active = d_active["oos_test_metrics"]
    assert m_active["gating_pass_rate"] == pytest.approx(0.0)
    assert m_active["gated_accuracy"] is None
    assert m_active["conviction_pass_rate"] == pytest.approx(1.0)
    assert m_active["conviction_gated_accuracy"] == pytest.approx(m_active["directional_accuracy"])

    # 3. HTTP endpoint with zero passing samples (c=0.95 -> pass_count == 0 -> null, never raw NaN)
    r_zero = _post(c, "/api/v2/forecast/calibrated", {"symbol": "AAPL", "period": "1y", "conviction_threshold": 0.95})
    assert r_zero.status_code == 200
    raw_zero = r_zero.get_data(as_text=True)
    assert "NaN" not in raw_zero and "Infinity" not in raw_zero
    d_zero = json.loads(raw_zero)
    json.dumps(d_zero, allow_nan=False)
    m_zero = d_zero["oos_test_metrics"]
    assert m_zero["gating_pass_rate"] == pytest.approx(0.0)
    assert m_zero["gated_accuracy"] is None
    assert m_zero["conviction_pass_rate"] == pytest.approx(0.0)
    assert m_zero["conviction_gated_accuracy"] is None


def _signal_on(returns):
    close = 100 * np.exp(np.cumsum(returns))
    df = pd.DataFrame({"Open": close, "High": close * 1.004, "Low": close * 0.996, "Close": close, "Volume": 1e6},
                      index=pd.bdate_range("2023-01-02", periods=len(close)))
    return run_calibrated_ensemble_pipeline(df=df, ticker="AAA", target_type="close_to_close")["forecast"]


def test_a_signal_needs_held_out_skill():
    noise = np.random.default_rng(3).normal(0, 0.015, 500)
    pattern = noise.copy()
    for k in range(1, 500):
        pattern[k] -= 0.7 * pattern[k - 1]
    random_walk, predictable = _signal_on(noise), _signal_on(pattern)
    assert random_walk["predicted_signal"] == 0 and random_walk["gate_reason"] == "no_held_out_skill"
    assert random_walk["oos_test_metrics"]["gating_pass_rate"] == pytest.approx(0.0)
    assert random_walk["oos_test_metrics"]["gated_accuracy"] is None
    assert predictable["oos_test_metrics"]["beats_base_rate"] and predictable["predicted_signal"] != 0
    assert predictable["oos_test_metrics"]["gating_pass_rate"] == pytest.approx(
        predictable["oos_test_metrics"]["conviction_pass_rate"]
    )
    assert predictable["oos_test_metrics"]["gated_accuracy"] == pytest.approx(
        predictable["oos_test_metrics"]["conviction_gated_accuracy"]
    )


def test_checkpoint_load_preserves_beats_base_rate_bool(tmp_path):
    from models.calibrated_pipeline import CalibratedEnsemblePipeline, compute_feature_schema_hash
    from sklearn.linear_model import LogisticRegression, Ridge

    pipe = CalibratedEnsemblePipeline(target_type="close_to_close")
    pipe.feature_names_ = ["f0"]
    pipe.feature_hash_ = compute_feature_schema_hash(pipe.feature_names_)
    pipe.oos_evaluation_ = {
        "test_sample_count": 120,
        "beats_base_rate": True,
        "brier_score": 0.18,
        "gating_pass_rate": 1.0,
    }
    pipe.ridge_ = Ridge()
    pipe.classifier_ = LogisticRegression()
    pipe.fitted_ = True
    ckpt = tmp_path / "pipeline.joblib"
    pipe.save(str(ckpt))
    reloaded = CalibratedEnsemblePipeline.load(str(ckpt), allow_unsigned=True)
    assert reloaded.oos_evaluation_["beats_base_rate"] is True
    assert reloaded.oos_evaluation_["test_sample_count"] == 120
    assert reloaded.oos_evaluation_["brier_score"] == pytest.approx(0.18)

    pipe.oos_evaluation_["beats_base_rate"] = False
    ckpt_false = tmp_path / "pipeline_false.joblib"
    pipe.save(str(ckpt_false))
    reloaded_false = CalibratedEnsemblePipeline.load(str(ckpt_false), allow_unsigned=True)
    assert reloaded_false.oos_evaluation_["beats_base_rate"] is False


def test_checkpoint_tampered_feature_hash_rejected(tmp_path, synthetic_ohlcv_df):
    import joblib

    pipe = CalibratedEnsemblePipeline(target_type=TARGET_OPEN_TO_OPEN)
    pipe.fit(synthetic_ohlcv_df, ticker="HASH_CHECK")
    ckpt = tmp_path / "tampered.joblib"
    pipe.save(str(ckpt))

    payload = joblib.load(str(ckpt))
    payload["feature_hash"] = "0000000000000000"
    joblib.dump(payload, str(ckpt))

    with pytest.raises(ValueError, match="Feature schema hash mismatch"):
        CalibratedEnsemblePipeline.load(str(ckpt), allow_unsigned=True)


def test_checkpoint_hmac_verification(tmp_path, monkeypatch, synthetic_ohlcv_df):
    import joblib
    from models.calibrated_pipeline import _SIGNED_ENVELOPE_MAGIC, _SIGNED_DIGEST_LEN

    pipe = CalibratedEnsemblePipeline(target_type=TARGET_OPEN_TO_OPEN)
    pipe.fit(synthetic_ohlcv_df, ticker="HMAC_CHECK")
    ckpt = tmp_path / "signed.joblib"

    # Short HMAC key must be rejected on save
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "short-key")
    with pytest.raises(ValueError, match="at least 16 characters"):
        pipe.save(str(ckpt))

    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "unit-test-secret-key-32-bytes-ok")
    pipe.save(str(ckpt))
    reloaded = CalibratedEnsemblePipeline.load(str(ckpt))
    assert reloaded.fitted_ is True

    # Short key rejected on load too, without calling joblib.load
    def _must_not_run(*args, **kwargs):
        raise AssertionError("must not run")

    monkeypatch.setattr(joblib, "load", _must_not_run)
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "short-key")
    with pytest.raises(ValueError, match="at least 16 characters"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Restore valid key while keeping joblib.load poisoned
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "unit-test-secret-key-32-bytes-ok")
    valid_raw = ckpt.read_bytes()
    header_len = len(_SIGNED_ENVELOPE_MAGIC) + _SIGNED_DIGEST_LEN
    assert valid_raw.startswith(_SIGNED_ENVELOPE_MAGIC)

    # Flipping 1 byte inside signed payload must fail BEFORE joblib.load runs
    tampered_payload = bytearray(valid_raw)
    tampered_payload[header_len] ^= 0xFF
    ckpt.write_bytes(bytes(tampered_payload))
    with pytest.raises(ValueError, match="HMAC-SHA256 verification failed"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Tampered signature byte must fail BEFORE joblib.load runs
    tampered_sig = bytearray(valid_raw)
    tampered_sig[len(_SIGNED_ENVELOPE_MAGIC)] ^= 0xFF
    ckpt.write_bytes(bytes(tampered_sig))
    with pytest.raises(ValueError, match="HMAC-SHA256 verification failed"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Forged unsigned pickle header must fail BEFORE joblib.load runs
    ckpt.write_bytes(b"\x80\x04\x95\x05\x00\x00\x00\x00\x00\x00\x00}\x94.")
    with pytest.raises(ValueError, match="Unsigned pipeline checkpoint rejected"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Truncated signed envelope must fail BEFORE joblib.load runs
    ckpt.write_bytes(_SIGNED_ENVELOPE_MAGIC + b"\x00" * _SIGNED_DIGEST_LEN)
    with pytest.raises(ValueError, match="Malformed signed pipeline checkpoint envelope"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Wrong key must fail closed BEFORE joblib.load runs
    ckpt.write_bytes(valid_raw)
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "different-secret-key-32-bytes-xx")
    with pytest.raises(ValueError, match="HMAC-SHA256 verification failed"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Missing key must fail closed on signed checkpoint BEFORE joblib.load runs
    monkeypatch.delenv("CAL_PIPELINE_HMAC_KEY", raising=False)
    with pytest.raises(ValueError, match="requires CAL_PIPELINE_HMAC_KEY"):
        CalibratedEnsemblePipeline.load(str(ckpt))

    # Unsigned checkpoint must fail closed when key is configured BEFORE joblib.load runs
    unsigned_ckpt = tmp_path / "unsigned.joblib"
    pipe.save(str(unsigned_ckpt))
    with pytest.raises(ValueError, match="allow_unsigned=True"):  # and without a key it needs the caller's word, BEFORE joblib.load runs
        CalibratedEnsemblePipeline.load(str(unsigned_ckpt))
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "unit-test-secret-key-32-bytes-ok")
    with pytest.raises(ValueError, match="Unsigned pipeline checkpoint rejected"):
        CalibratedEnsemblePipeline.load(str(unsigned_ckpt))


def _signed(payload, key):
    import hashlib, hmac, io, joblib
    from models.calibrated_pipeline import _SIGNED_ENVELOPE_MAGIC
    buf = io.BytesIO()
    joblib.dump(payload, buf)
    return _SIGNED_ENVELOPE_MAGIC + hmac.new(key.encode(), buf.getvalue(), hashlib.sha256).digest() + buf.getvalue()


def test_a_correctly_signed_file_of_another_format_or_library_version_is_refused(tmp_path, monkeypatch, synthetic_ohlcv_df):
    import joblib
    import sklearn.base

    key = "unit-test-secret-key-32-bytes-ok"
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", key)
    pipe = CalibratedEnsemblePipeline(target_type=TARGET_OPEN_TO_OPEN)
    pipe.fit(synthetic_ohlcv_df, ticker="VERSIONS")
    good, other = tmp_path / "good.joblib", tmp_path / "other.joblib"
    pipe.save(str(good))
    assert CalibratedEnsemblePipeline.load(str(good)).predict_live(synthetic_ohlcv_df)["base_price"] == pipe.predict_live(synthetic_ohlcv_df)["base_price"]

    with monkeypatch.context() as m:
        m.setattr(sklearn.base, "__version__", "0.0.1")
        pipe.save(str(other))
    with pytest.raises(ValueError, match="Failed to deserialize verified pipeline payload.*version 0.0.1"):
        CalibratedEnsemblePipeline.load(str(other))

    payload = {"feature_names": pipe.feature_names_, "feature_hash": pipe.feature_hash_, "target_type": TARGET_OPEN_TO_OPEN}
    for version in ({}, {"version": "0.9"}, {"version": "2.0"}):   # the oldest files had no version
        other.write_bytes(_signed({**payload, **version}, key))
        with pytest.raises(ValueError, match="is not supported"):
            CalibratedEnsemblePipeline.load(str(other))
    other.write_bytes(_signed(["not", "a", "pipeline"], key))
    with pytest.raises(ValueError, match="expected dict"):
        CalibratedEnsemblePipeline.load(str(other))

    # A new key: files signed with the old one are refused, saving again with the new key makes them usable.
    monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", "rotated-" + key)
    with pytest.raises(ValueError, match="verification failed"):
        CalibratedEnsemblePipeline.load(str(good))
    pipe.save(str(good))
    assert CalibratedEnsemblePipeline.load(str(good)).fitted_


def test_the_signing_key_never_reaches_the_log_or_the_error(tmp_path, monkeypatch, caplog):
    pipe = CalibratedEnsemblePipeline(target_type=TARGET_OPEN_TO_OPEN)
    pipe.feature_names_, pipe.feature_hash_, pipe.fitted_ = ["f0"], "x", True
    for key in ("short-key", "unit-test-secret-key-32-bytes-ok"):
        monkeypatch.setenv("CAL_PIPELINE_HMAC_KEY", key)
        try:
            pipe.save(str(tmp_path / "p.joblib"))
        except ValueError as e:
            assert key not in str(e)
        with pytest.raises((ValueError, FileNotFoundError)) as err:
            CalibratedEnsemblePipeline.load(str(tmp_path / "p.joblib"))
        assert key not in str(err.value) and key not in caplog.text


def test_an_interrupted_save_leaves_no_half_written_file(tmp_path, monkeypatch, synthetic_ohlcv_df):
    import joblib

    pipe = CalibratedEnsemblePipeline(target_type=TARGET_OPEN_TO_OPEN)
    pipe.fit(synthetic_ohlcv_df, ticker="CTRL_C")

    def _ctrl_c(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.delenv("CAL_PIPELINE_HMAC_KEY", raising=False)
    monkeypatch.setattr(joblib, "dump", _ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        pipe.save(str(tmp_path / "p.joblib"))
    assert list(tmp_path.iterdir()) == []


def test_predict_live_currency_defaults_to_unknown_and_accepts_override(synthetic_ohlcv_df):
    pipe = CalibratedEnsemblePipeline(target_type=TARGET_OPEN_TO_OPEN)
    pipe.fit(synthetic_ohlcv_df, ticker="INFY.NS")
    assert pipe.predict_live(synthetic_ohlcv_df)["currency"] == "UNKNOWN"
    assert pipe.predict_live(synthetic_ohlcv_df, currency="INR")["currency"] == "INR"
