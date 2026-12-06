"""
Offline regression tests for F-BE-08:
Classic `POST /predict` input validation & lower-layer LSTM epoch bounds.

Zero network calls, zero real market data fetching, zero real TensorFlow training.
"""
from __future__ import annotations

import pathlib
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_WEBAPP_DIR = _REPO_ROOT / "webapp"
for _p in (str(_REPO_ROOT), str(_WEBAPP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config
import forecast_service as fs
import pipeline
from models.lstm_model import LSTMPredictor
from webapp import api_v2 as webapp_api_v2
from webapp import app as webapp_mod


@pytest.fixture
def classic_client(monkeypatch):
    """Test client with local forecasting enabled, stubbed worker queue, and fresh CSRF token."""
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("FORECASTING_ENABLED", raising=False)
    monkeypatch.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10_000)

    queued_calls: list[dict] = []

    def _stub_submit(kind, key, fn):
        queued_calls.append({"kind": kind, "key": key})
        return {"id": f"job{len(queued_calls)}", "kind": kind, "status": "queued"}

    monkeypatch.setattr(webapp_mod.forecast_service, "submit_task", _stub_submit)
    monkeypatch.setattr(webapp_mod.forecast_service, "wait_for", lambda job, timeout: False)

    with webapp_api_v2._hits_lock:
        webapp_api_v2._hits.clear()

    client = webapp_mod.app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        csrf_token = sess["csrf_token"]
    yield client, csrf_token, queued_calls

    with webapp_api_v2._hits_lock:
        webapp_api_v2._hits.clear()


def _post_predict(client, csrf_token, data: dict):
    payload = {"csrf_token": csrf_token, "async": "1", **data}
    return client.post("/predict", data=payload)


# ---------------------------------------------------------------------------
# 1 & 2 & 9. Valid /predict requests (omitted, empty string, bounds, callers)
# ---------------------------------------------------------------------------

def test_predict_valid_and_omitted_epochs_preserve_default_and_compatibility(classic_client):
    client, tok, queued = classic_client

    # Omitted epochs / period / source (<noscript> workstation form): defaults apply
    resp_default = _post_predict(client, tok, {"ticker": "AAPL"})
    assert resp_default.status_code == 202

    # Empty string epochs/period/source (cleared HTML input): defaults apply
    resp_empty = _post_predict(client, tok, {"ticker": "MSFT", "epochs": "", "period": "", "source": ""})
    assert resp_empty.status_code == 202

    # Workstation classic template & boundary epochs (1, 15, +25, 200, 500) + valid periods
    for extra in (
        {"ticker": "AAPL", "period": "2y", "epochs": "15"},
        {"ticker": "AAPL", "period": "1mo", "epochs": "1", "source": "auto"},
        {"ticker": "NVDA", "period": "5y", "epochs": " 25 ", "source": "yfinance"},
        {"ticker": "VOD.L", "period": "10y", "epochs": "005", "source": "auto"},
        {"ticker": "TSLA", "period": "ytd", "epochs": "+20", "source": "yfinance"},
        {"ticker": "SPY", "period": "max", "epochs": "200", "source": "auto"},
        {"ticker": "QQQ", "period": "6mo", "epochs": str(config.MAX_LSTM_EPOCHS), "source": "auto"},
    ):
        resp = _post_predict(client, tok, extra)
        assert resp.status_code == 202, (extra, resp.status_code, resp.get_data(as_text=True))

    assert len(queued) == 9
    assert all(call["kind"] == "legacy_predict" for call in queued)
    # Confirm omitted/empty forms queued configured LSTM_EPOCHS & PERIOD & DATA_SOURCE
    assert f'"epochs": {config.LSTM_EPOCHS}' in queued[0]["key"]
    assert f'"period": "{config.PERIOD}"' in queued[0]["key"]
    assert f'"source": "{config.DATA_SOURCE}"' in queued[0]["key"]
    assert f'"epochs": {config.LSTM_EPOCHS}' in queued[1]["key"]


# ---------------------------------------------------------------------------
# 3, 4, 5, 7, 10. Invalid /predict epochs never default silently & never queue
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_epochs",
    [
        "0",
        "-0",
        "-1",
        "-5",
        "-999999",
        "501",
        "999999",
        "9" * 4000,
        "9" * 5000,
        "-" + "9" * 5000,
        "0" * 5000,
        "12.5",
        "12.0",
        "1e2",
        "1_0",
        "abc",
        "   ",
        "\t\n",
        "1 2",
        "٢٥",  # non-ASCII Arabic-Indic digits
        "NaN",
        "<script>alert(1)</script>",
    ],
)
def test_predict_rejects_invalid_epochs_with_400_and_never_queues(classic_client, bad_epochs):
    client, tok, queued = classic_client
    resp = _post_predict(client, tok, {"ticker": "AAPL", "period": "2y", "source": "auto", "epochs": bad_epochs})
    body = resp.get_data(as_text=True)

    assert resp.status_code == 400, (repr(bad_epochs[:30]), resp.status_code, body)
    assert queued == [], f"Invalid epochs={bad_epochs[:30]!r} entered worker queue!"
    assert "Traceback" not in body
    assert "<script>alert(1)</script>" not in body
    assert "epochs" in body.lower()


# ---------------------------------------------------------------------------
# 6, 7, 10. Unsupported periods and sources on /predict
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_period", ["99y", "1d", "2w", "2Y", "   ", "bad<script>"])
def test_predict_rejects_unsupported_period_and_never_queues(classic_client, bad_period):
    client, tok, queued = classic_client
    resp = _post_predict(client, tok, {"ticker": "AAPL", "period": bad_period, "epochs": "10"})
    body = resp.get_data(as_text=True)

    assert resp.status_code == 400
    assert queued == []
    assert "Traceback" not in body
    assert "<script>" not in body
    assert "period" in body.lower()


@pytest.mark.parametrize("bad_source", ["bogus", "UPSTOX", "Groww", "yahoo", "   ", "bad<script>"])
def test_predict_rejects_unsupported_source_and_never_queues(classic_client, bad_source):
    client, tok, queued = classic_client
    resp = _post_predict(client, tok, {"ticker": "AAPL", "period": "2y", "source": bad_source, "epochs": "10"})
    body = resp.get_data(as_text=True)

    assert resp.status_code == 400
    assert queued == []
    assert "Traceback" not in body
    assert "<script>" not in body
    assert "source" in body.lower()


def test_predict_production_gates_remain_intact(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("WEBAPP_ADMIN_PASSWORD_HASH", "pbkdf2:sha256:600000$salt$hash")
    monkeypatch.delenv("FORECASTING_ENABLED", raising=False)
    submitted = []
    monkeypatch.setattr(webapp_mod.forecast_service, "submit_task", lambda *a, **kw: submitted.append(a))

    client = webapp_mod.app.test_client()
    # Unauthenticated production POST -> 302 to /login (with CSRF passed or before auth)
    resp_unauth = client.post("/predict", data={"ticker": "AAPL", "epochs": "999999"})
    assert resp_unauth.status_code in (302, 403)

    # Authenticated production POST -> 503 forecasting disabled
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["csrf_token"] = "tok-prod"
    resp_auth = client.post("/predict", data={"ticker": "AAPL", "epochs": "999999", "csrf_token": "tok-prod"})
    assert resp_auth.status_code == 503
    assert submitted == []


# ---------------------------------------------------------------------------
# 8. Lower-level defense-in-depth: pipeline, LSTMPredictor, _validate_epochs, /api/*
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_epochs",
    [0, -1, -5, 501, 999999, True, False, 12.5, 12.0, "", "   ", "abc", "12.5", "9" * 5000, []],
)
def test_pipeline_and_lstm_train_reject_invalid_epochs_before_execution(monkeypatch, bad_epochs):
    # Ensure pipeline rejects BEFORE touching data_loader or anything downstream
    fetch_mock = MagicMock(side_effect=AssertionError("fetch_stock_data must not be called"))
    monkeypatch.setattr(pipeline.data_loader, "fetch_stock_data", fetch_mock)
    with pytest.raises(ValueError, match="epochs"):
        pipeline.run_pipeline(ticker="AAPL", period="2y", epochs=bad_epochs, skip_llm=True, verbose=False)
    fetch_mock.assert_not_called()

    # Ensure LSTMPredictor.train rejects BEFORE calling Keras fit or setting is_fitted
    predictor = LSTMPredictor.__new__(LSTMPredictor)
    predictor.lookback = 30
    predictor.units = 64
    predictor.scaler = None
    predictor.is_fitted = False
    predictor.model = MagicMock()

    X = np.zeros((10, 30, 1))
    y = np.zeros((10,))
    with pytest.raises(ValueError, match="epochs"):
        predictor.train(X, y, epochs=bad_epochs, validation_split=0.0, verbose=0)
    predictor.model.fit.assert_not_called()
    assert predictor.is_fitted is False


def test_lstm_train_valid_default_and_explicit_bounds(monkeypatch):
    monkeypatch.setattr(config, "LSTM_EPOCHS", 17)
    predictor = LSTMPredictor.__new__(LSTMPredictor)
    predictor.lookback = 30
    predictor.units = 64
    predictor.scaler = None
    predictor.is_fitted = False
    predictor.model = MagicMock()

    X = np.zeros((10, 30, 1))
    y = np.zeros((10,))
    predictor.train(X, y, epochs=None, validation_split=0.0, verbose=0)
    assert predictor.model.fit.call_args.kwargs["epochs"] == 17
    assert predictor.is_fitted is True


def test_api_predict_and_submit_forecast_share_strict_validation(classic_client):
    client, tok, queued = classic_client

    for bad_payload in (
        {"ticker": "AAPL", "epochs": True},
        {"ticker": "AAPL", "epochs": False},
        {"ticker": "AAPL", "epochs": 12.5},
        {"ticker": "AAPL", "epochs": 12.0},
        {"ticker": "AAPL", "epochs": "   "},
        {"ticker": "AAPL", "epochs": "1_0"},
        {"ticker": "AAPL", "epochs": "9" * 5000},
        {"ticker": "AAPL", "epochs": 0},
        {"ticker": "AAPL", "epochs": -5},
        {"ticker": "AAPL", "epochs": 501},
    ):
        r = client.post("/api/predict", json=bad_payload, headers={"X-CSRF-Token": tok})
        assert r.status_code == 400, (bad_payload, r.status_code, r.get_json())
        assert r.get_json()["error"] == "invalid_epochs"

    # Unhashable period/source types in JSON return 400 rather than 500 TypeError
    r_bad_period = client.post("/api/predict", json={"ticker": "AAPL", "period": ["2y"]}, headers={"X-CSRF-Token": tok})
    assert r_bad_period.status_code == 400 and r_bad_period.get_json()["error"] == "invalid_period"

    r_bad_source = client.post("/api/predict", json={"ticker": "AAPL", "source": {"s": "auto"}}, headers={"X-CSRF-Token": tok})
    assert r_bad_source.status_code == 400 and r_bad_source.get_json()["error"] == "invalid_source"

    assert queued == []

    # submit_forecast keeps its tighter 1..200 cap cleanly via config.parse_lstm_epochs
    for bad in (0, -5, 201, True, 1.5, "9" * 5000, "   "):
        with pytest.raises(ValueError, match="epochs"):
            fs.submit_forecast("AAPL", "2y", epochs=bad)
