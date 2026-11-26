"""Regression tests for bugs identified and fixed during the Antigravity stability & bug audit."""
import json
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]

from tests.v17_helpers import fixture_bars  # noqa: E402


# --------------------------------------------------------------------------- 1. forecast_service concurrency
def test_cancel_queued_job_stops_worker_and_cleans_active_key():
    import forecast_service as fs

    fs.JOBS.clear()
    fs._ACTIVE_BY_KEY.clear()

    ran = []
    job = {"id": "j-cancel-1", "kind": "forecast", "key": "K1", "status": "queued", "stage": "queued",
           "created": time.time(), "started": None, "finished": None, "error": None, "cancel": True,
           "result_key": None, "timings": {}, "_event": threading.Event()}
    fs.JOBS[job["id"]] = job
    fs._ACTIVE_BY_KEY["K1"] = job["id"]

    fs._worker(job, "AAPL", None, "1y", 1, "K1", None, lambda *a: ran.append("ran"))
    assert ran == []
    assert job["status"] == "cancelled"
    assert "K1" not in fs._ACTIVE_BY_KEY
    assert job["_event"].is_set()

    # Same contract for _task_worker
    job2 = {"id": "j-cancel-2", "kind": "legacy_predict", "key": "K2", "status": "queued", "stage": "queued",
            "created": time.time(), "started": None, "finished": None, "error": None, "cancel": True,
            "result_key": None, "timings": {}, "_event": threading.Event()}
    fs.JOBS[job2["id"]] = job2
    fs._ACTIVE_BY_KEY["K2"] = job2["id"]
    fs._task_worker(job2, "K2", lambda j: ran.append("task_ran"))
    assert ran == []
    assert job2["status"] == "cancelled"
    assert "K2" not in fs._ACTIVE_BY_KEY
    assert job2["_event"].is_set()


def test_cancel_job_clears_active_key_and_recent_jobs_is_thread_safe():
    import forecast_service as fs

    fs.JOBS.clear()
    fs._ACTIVE_BY_KEY.clear()
    job = fs._new_job("forecast", "K_QUEUED")
    fs._ACTIVE_BY_KEY["K_QUEUED"] = job["id"]

    assert fs.cancel_job(job["id"]) is True
    assert job["status"] == "cancelled"
    assert "K_QUEUED" not in fs._ACTIVE_BY_KEY
    assert job["_event"].is_set()

    # Concurrent _end() mutations vs recent_jobs() snapshot must not raise RuntimeError
    stop = threading.Event()
    errors = []

    def mutator():
        i = 0
        while not stop.is_set():
            try:
                fs._stage(job, f"stage-{i}")
            except fs.Cancelled:
                with fs._lock:
                    job["cancel"] = False
            fs._end(job, f"step_{i % 20}")
            i += 1

    t = threading.Thread(target=mutator)
    t.start()
    try:
        for _ in range(100):
            snap = fs.recent_jobs(10)
            assert isinstance(snap, list)
    except Exception as exc:  # pragma: no cover
        errors.append(exc)
    finally:
        stop.set()
        t.join(timeout=5)
    assert not errors


def test_submit_forecast_rejects_zero_epochs():
    import forecast_service as fs

    with pytest.raises(ValueError, match="epochs must be between 1 and 200"):
        fs.submit_forecast("AAPL", "1y", epochs=0)


# --------------------------------------------------------------------------- 2. webapp _RESULTS_CACHE thread safety
def test_results_cache_concurrent_store_and_read():
    import app as webapp

    errors = []
    with webapp._RESULTS_LOCK:
        webapp._RESULTS_CACHE.clear()

    def writer():
        try:
            for i in range(60):
                webapp._store_result({"created_at": time.time() + i, "val": i})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def reader():
        try:
            for _ in range(120):
                with webapp.app.test_request_context("/results"):
                    with webapp._RESULTS_LOCK:
                        keys = list(webapp._RESULTS_CACHE.keys())
                    if keys:
                        webapp.session["result_id"] = keys[0]
                        webapp._get_cached_result()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors


# --------------------------------------------------------------------------- 3. calibrated API v2 alignment & validation
def test_calibrated_routes_support_next_close_to_close_and_validate_bounds(monkeypatch):
    import market_data as md
    from webapp import api_v2
    from webapp.app import app

    api_v2._hits.clear()
    bars = fixture_bars(160, seed=7, start="2024-01-02")

    class StubSvc:
        def get_history(self, sym, period):
            return {
                "bars": [
                    {"t": str(i)[:10], "o": float(r.Open), "h": float(r.High),
                     "l": float(r.Low), "c": float(r.Close), "v": float(r.Volume)}
                    for i, r in bars.iterrows()
                ],
                "provider": "stub",
                "last_bar": str(bars.index[-1])[:10],
            }

        def get_quote(self, sym):
            inst = md.resolve_instrument(sym)
            return md.Quote(
                provider="stub", symbol=inst.symbol, exchange=inst.exchange,
                currency=inst.currency_hint or "USD", price=float(bars["Close"].iloc[-1]),
                session="closed",
            )

    monkeypatch.setattr(md, "get_service", lambda: StubSvc())

    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["csrf_token"] = "tok-cal-test"
        hdr = {"X-CSRF-Token": "tok-cal-test"}

        # next_close_to_close used to crash 400 with "Incompatible target and execution mode"
        r_fc = c.post(
            "/api/v2/forecast/calibrated", headers=hdr,
            json={"symbol": "NSE:RELIANCE", "period": "1y", "target_type": "next_close_to_close"},
        )
        assert r_fc.status_code == 200, r_fc.get_json()
        fc_data = r_fc.get_json()
        assert fc_data["execution_mode"] == "next_close"
        assert fc_data["currency"] == "INR"

        r_bt = c.post(
            "/api/v2/backtest/calibrated", headers=hdr,
            json={"symbol": "AAPL", "period": "1y", "target_type": "next_close_to_close"},
        )
        assert r_bt.status_code == 200, r_bt.get_json()
        assert r_bt.get_json()["execution_mode"] == "next_close"

        # Invalid numeric bounds rejected with 400
        for bad_payload in (
            {"symbol": "AAPL", "conviction_threshold": 1.5},
            {"symbol": "AAPL", "conviction_threshold": float("nan")},
            {"symbol": "AAPL", "initial_capital": -100},
            {"symbol": "AAPL", "cost_bps": -5},
        ):
            r_bad = c.post(
                "/api/v2/backtest/calibrated", headers=hdr,
                data=json.dumps(bad_payload), content_type="application/json",
            )
            assert r_bad.status_code == 400


# --------------------------------------------------------------------------- 4. broker network error messages
def test_broker_network_error_messages_complete_and_redacted(monkeypatch):
    import config
    from trading.brokers import upstox_broker, groww_broker

    monkeypatch.setattr(config, "UPSTOX_CLIENT_SECRET", "topsecret_upstox_12345")
    monkeypatch.setattr(config, "GROWW_API_SECRET", "topsecret_groww_12345")
    monkeypatch.setattr(upstox_broker, "get_access_token", lambda: "u-tok")
    monkeypatch.setattr(upstox_broker, "_resolve_instrument_key", lambda t, e: "NSE_EQ|INE002A01018")
    monkeypatch.setattr(groww_broker, "get_access_token", lambda: "g-tok")

    ub = upstox_broker.UpstoxBroker()
    gb = groww_broker.GrowwBroker()

    monkeypatch.setattr(upstox_broker.requests, "post", MagicMock(side_effect=requests.exceptions.Timeout("secret topsecret_upstox_12345 timed out")))
    monkeypatch.setattr(groww_broker.requests, "post", MagicMock(side_effect=requests.exceptions.Timeout("secret topsecret_groww_12345 timed out")))

    u_res = ub.place_order("RELIANCE", "BUY", 1)
    g_res = gb.place_order("RELIANCE", "BUY", 1)

    assert u_res["status"] == "ERROR"
    assert not u_res["message"].endswith("may or may not ")
    assert "Timeout" in u_res["message"] and "topsecret_upstox_12345" not in u_res["message"]

    assert g_res["status"] == "ERROR"
    assert not g_res["message"].endswith("may or may not ")
    assert "Timeout" in g_res["message"] and "topsecret_groww_12345" not in g_res["message"]


# --------------------------------------------------------------------------- 5. evaluation aligned_frame empty guard
def test_aligned_frame_raises_value_error_when_all_rows_filtered_by_gap():
    import evaluation

    dates = pd.to_datetime(["2024-01-01", "2024-02-01", "2024-03-01"])  # > MAX_GAP_DAYS apart
    df = pd.DataFrame({"Close": [100.0, 102.0, 104.0]}, index=dates)
    result = {
        "df": df,
        "lr_dates_test": dates[1:],
        "y_test": np.array([102.0, 104.0]),
        "lr_eval": {"predictions": np.array([101.0, 103.0])},
        "lstm_dates_test": dates[1:],
        "lstm_eval": {"predictions": np.array([101.5, 103.5]), "actual": np.array([102.0, 104.0])},
    }
    with pytest.raises(ValueError, match="Fewer than 2 aligned out-of-sample observations"):
        evaluation.aligned_frame(result)


# --------------------------------------------------------------------------- 6. frontend integrity checks
def test_public_html_has_no_raw_jinja_comments_and_ws_js_fixes_present():
    html = (ROOT / "public" / "index.html").read_text(encoding="utf-8")
    assert "{#" not in html and "#}" not in html

    js = (ROOT / "public" / "static" / "ws.js").read_text(encoding="utf-8")
    assert "cloneNode(true)" not in js or "makeItem" in js
    assert "const reqSym = S.symbol;" in js
    assert "if (!bars.length)" in js
