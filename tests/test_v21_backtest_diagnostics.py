"""Regression tests for Quant Workstation V21: Backtest Signal Diagnostics and Position Sizing Normalization."""
import os
import sys

import pytest
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import backtest as bt

DATES = [f"2026-05-{i:02d}" for i in range(1, 11)]
CLOSE = [100.0, 100.5, 101.0, 100.8, 101.2, 101.5, 101.3, 101.8, 102.0, 102.2]


def test_zero_trade_generates_truthful_signal_diagnostics():
    """When a model's predicted returns are too small to clear the BUY threshold,
    signal_diagnostics must explain the exact min/max predicted returns and why 0 trades occurred."""
    # Forecasts only +0.1% to +0.2% every day -> strictly below default +0.50% buy threshold
    pred = [100.0] + [c * 1.002 for c in CLOSE[:-1]]
    
    r = bt.run_backtest(DATES, CLOSE, pred, buy_threshold_pct=0.5, sell_threshold_pct=-0.5)
    assert r.num_trades == 0
    assert r.total_return_pct == 0.0
    assert r.exposure_pct == 0.0
    
    diag = r.signal_diagnostics
    assert diag is not None
    assert diag["buy_signals"] == 0
    assert diag["sell_signals"] == 0
    assert diag["hold_signals"] == len(DATES) - 1
    assert diag["max_predicted_pct_change"] < 0.50
    assert "never reaching the Buy threshold" in diag["zero_trade_reason"]
    assert "Zero-trade explanation:" in r.summary_text()


def test_position_size_pct_normalization():
    """If a caller passes position_size_pct=100 (intending 100%), it must be normalized
    to 1.0 rather than trading on 100x margin."""
    # Forecasts +1.0% on day 1 (triggering BUY) and -1.0% on day 3 (triggering SELL)
    pred = [100.0, 101.0, 101.0, 99.0] + [100.0] * 6
    
    r = bt.run_backtest(DATES, CLOSE, pred, initial_capital=10000, buy_threshold_pct=0.5,
                        sell_threshold_pct=-0.5, position_size_pct=100.0)
    assert r.position_size_pct == 1.0
    # First buy trade notional should be ~10,000, not 1,000,000
    assert len(r.trades) >= 1
    buy_trade = r.trades[0]
    assert buy_trade.shares * buy_trade.price <= 10001.0


def _seed_backtest_client(monkeypatch):
    """Create an authenticated local Flask test client with a cached synthetic forecast."""
    import pandas as pd
    import config
    import forecast_service as fs
    import app as webapp
    from webapp import api_v2

    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    api_v2._hits.clear()

    idx = pd.date_range("2026-01-05", periods=12, freq="B")
    str_idx = [d.strftime("%Y-%m-%d") for d in idx]
    closes = [100.0 + i for i in range(12)]
    df = pd.DataFrame({"Open": closes, "Close": closes}, index=idx)
    actuals = closes[2:]
    preds = [c * 1.02 if i % 3 == 0 else c * 0.98 for i, c in enumerate(closes[1:-1])]
    frame = pd.DataFrame(
        {
            "actual": actuals,
            "lr_lstm_ensemble": preds,
            "linear_regression": preds,
            "lstm": preds,
        },
        index=str_idx[2:],
    )
    key = "test-fbe04-validation"
    fs._RESULTS[key] = {"frame": frame, "df": df, "payload": {}}
    client = webapp.app.test_client()
    tok = client.get("/api/v2/meta").get_json()["csrf_token"]
    return fs, client, {"X-CSRF-Token": tok}, key, str_idx


def test_v2_backtest_valid_boundary_and_strict_json(monkeypatch):
    """Valid /api/v2/backtest inputs (including boundary zero fees, close execution, 100% sizing) succeed with strict JSON."""
    import json

    fs, client, hdr, key, str_idx = _seed_backtest_client(monkeypatch)
    try:
        r1 = client.post(
            "/api/v2/backtest",
            json={
                "key": key,
                "model": "lr_lstm_ensemble",
                "initial_capital": 10000,
                "transaction_cost_pct": 0.0,
                "slippage_bps": 0.0,
                "buy_threshold_pct": 0.5,
                "sell_threshold_pct": -0.5,
                "position_size_pct": 1.0,
                "execution": "next_open",
                "start": "",
                "end": "",
            },
            headers=hdr,
        )
        assert r1.status_code == 200, r1.get_data(as_text=True)
        body1 = r1.get_json()
        json.dumps(body1, allow_nan=False)
        assert body1["window"]["n_days"] == 10
        assert body1["position_size_pct"] == 1.0

        r2 = client.post(
            "/api/v2/backtest",
            json={
                "key": key,
                "model": "linear_regression",
                "execution": "close",
                "position_size_pct": 100.0,
                "start": str_idx[2],
                "end": str_idx[-1],
            },
            headers=hdr,
        )
        assert r2.status_code == 200, r2.get_data(as_text=True)
        body2 = r2.get_json()
        json.dumps(body2, allow_nan=False)
        assert body2["execution"] == "close"
        assert body2["position_size_pct"] == 1.0
    finally:
        fs._RESULTS.pop(key, None)


def test_v2_backtest_rejects_malformed_non_object_and_unknown_json(monkeypatch):
    """Malformed, non-object, NaN literal, and unknown-field JSON payloads fail cleanly with HTTP 400."""
    fs, client, hdr, key, _ = _seed_backtest_client(monkeypatch)
    try:
        for raw in (b"{not-json", b"[1, 2, 3]", b"null", f'{{"key": "{key}", "buy_threshold_pct": NaN}}'.encode()):
            r = client.post("/api/v2/backtest", data=raw, content_type="application/json", headers=hdr)
            assert r.status_code == 400, (raw, r.status_code, r.get_data(as_text=True))
            assert r.get_json()["error"] == "invalid_input"

        r_extra = client.post("/api/v2/backtest", json={"key": key, "unknown_param": 1}, headers=hdr)
        assert r_extra.status_code == 400
        assert r_extra.get_json()["error"] == "invalid_input"
    finally:
        fs._RESULTS.pop(key, None)


def test_v2_backtest_rejects_invalid_key_model_execution_and_dates(monkeypatch):
    """Invalid key types, missing keys, invalid model/execution enums, and malformed/inverted dates return 400/404."""
    fs, client, hdr, key, str_idx = _seed_backtest_client(monkeypatch)
    try:
        r_missing = client.post("/api/v2/backtest", json={"key": "does-not-exist"}, headers=hdr)
        assert r_missing.status_code == 404
        assert r_missing.get_json()["error"] == "not_found"

        bad_payloads = [
            {"key": ["bad"]},
            {"key": None},
            {"key": 123},
            {"key": key, "model": "xgboost"},
            {"key": key, "model": ["lr_lstm_ensemble"]},
            {"key": key, "execution": "market"},
            {"key": key, "execution": 123},
            {"key": key, "start": 123},
            {"key": key, "start": "not-a-date"},
            {"key": key, "end": "2026-02-30"},
            {"key": key, "start": str_idx[-1], "end": str_idx[2]},
        ]
        for payload in bad_payloads:
            r = client.post("/api/v2/backtest", json=payload, headers=hdr)
            assert r.status_code == 400, (payload, r.status_code, r.get_data(as_text=True))
            assert r.get_json()["error"] == "invalid_input"
    finally:
        fs._RESULTS.pop(key, None)


@pytest.mark.parametrize("bad_fields", [
    {"buy_threshold_pct": None},
    {"buy_threshold_pct": True},
    {"buy_threshold_pct": "nan"},
    {"initial_capital": "inf"},
    {"initial_capital": 0},
    {"initial_capital": -1000},
    {"initial_capital": 1e13},
    {"transaction_cost_pct": -50},
    {"transaction_cost_pct": 100},
    {"slippage_bps": -10000},
    {"slippage_bps": -1},
    {"slippage_bps": 10000},
    {"position_size_pct": 0},
    {"position_size_pct": -0.5},
    {"position_size_pct": 100.1},
    {"buy_threshold_pct": 0.5, "sell_threshold_pct": 0.5},
    {"buy_threshold_pct": 0.5, "sell_threshold_pct": 1.0},
    {"buy_threshold_pct": -100.0},
    {"sell_threshold_pct": -100.0},
])
def test_v2_backtest_rejects_invalid_and_extreme_numeric_bounds(monkeypatch, bad_fields):
    """Null, boolean, non-finite, out-of-range, and inverted threshold numeric inputs are rejected with HTTP 400."""
    fs, client, hdr, key, _ = _seed_backtest_client(monkeypatch)
    try:
        r = client.post("/api/v2/backtest", json={"key": key, **bad_fields}, headers=hdr)
        assert r.status_code == 400, (bad_fields, r.status_code, r.get_data(as_text=True))
        assert r.get_json()["error"] == "invalid_input"
    finally:
        fs._RESULTS.pop(key, None)


def test_run_backtest_job_direct_validation():
    """Direct calls to forecast_service.run_backtest_job and get_result guard unhashable keys and bad params."""
    import pandas as pd
    import forecast_service as fs

    assert fs.get_result(["unhashable"]) is None

    with pytest.raises(ValueError):
        fs.run_backtest_job(["unhashable"], {})
    with pytest.raises(ValueError):
        fs.run_backtest_job("missing", "not-a-dict")  # type: ignore[arg-type]

    idx = pd.date_range("2026-01-05", periods=6, freq="B")
    str_idx = [d.strftime("%Y-%m-%d") for d in idx]
    df = pd.DataFrame({"Open": [100.0 + i for i in range(6)], "Close": [100.0 + i for i in range(6)]}, index=idx)
    frame = pd.DataFrame(
        {
            "actual": [100.0 + i for i in range(6)],
            "lr_lstm_ensemble": [101.0 + i for i in range(6)],
            "linear_regression": [101.0 + i for i in range(6)],
            "lstm": [101.0 + i for i in range(6)],
        },
        index=str_idx,
    )
    key = "test-fbe04-no-prior-close"
    fs._RESULTS[key] = {"frame": frame, "df": df, "payload": {}}
    try:
        with pytest.raises(ValueError, match="slippage_bps"):
            fs.run_backtest_job(key, {"slippage_bps": -10000})
        with pytest.raises(ValueError, match="transaction_cost_pct"):
            fs.run_backtest_job(key, {"transaction_cost_pct": -1})
        with pytest.raises(ValueError, match="prior close history"):
            fs.run_backtest_job(key, {})
    finally:
        fs._RESULTS.pop(key, None)
