"""Buying on Yahoo's fallback quote, and putting the comparison with naive before any price or signal."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import ensemble
import evaluation
import market_data
import webapp.app as webapp_app
from tests.test_v17_evaluation import make_result
from tests.test_v24_p2_remediation import _run_all_three_buy_paths, _setup_paper

ROOT = Path(__file__).resolve().parents[1]


def _yahoo_with_blocked_summary(monkeypatch, bar_age_seconds, session="regular"):
    """Yahoo refuses the summary call; the chart answers with the metadata it really sends: no delay field."""
    bar = pd.Timestamp(datetime.now(timezone.utc) - timedelta(seconds=bar_age_seconds))
    t = MagicMock()
    type(t).info = property(lambda self: (_ for _ in ()).throw(Exception("401 Client Error: Unauthorized")))
    t.get_history_metadata.return_value = {"currency": "USD", "regularMarketTime": int(bar.timestamp()),
                                           "exchangeTimezoneName": "America/New_York", "chartPreviousClose": 149.0}
    t.history.return_value = pd.DataFrame({"Open": [150.0], "High": [151.0], "Low": [149.0], "Close": [150.0], "Volume": [10]},
                                          index=pd.DatetimeIndex([bar]))
    svc = market_data.MarketDataService([market_data.YahooProvider()])
    monkeypatch.setattr(market_data, "_service", svc)
    monkeypatch.setattr(market_data, "get_service", lambda: svc)
    monkeypatch.setattr("market_session.get_exchange_session", lambda inst, *a, **k: session)
    return patch("yfinance.Ticker", return_value=t)


def test_recent_price_with_no_stated_delay_can_be_bought(monkeypatch, tmp_path):
    _setup_paper(monkeypatch, tmp_path)
    with _yahoo_with_blocked_summary(monkeypatch, 16 * 60):
        q = market_data.get_service().get_quote("MSFT", force=True)
        assert q.freshness == "unverified" and "provider_does_not_state_delay" in q.quality_flags
        assert _run_all_three_buy_paths(monkeypatch) == ((200, None), True, True)


@pytest.mark.parametrize("age, session", [(2 * 3600, "regular"), (5 * 86400, "closed")])
def test_old_price_with_no_stated_delay_is_still_refused(monkeypatch, tmp_path, age, session):
    _setup_paper(monkeypatch, tmp_path)
    with _yahoo_with_blocked_summary(monkeypatch, age, session):
        assert _run_all_three_buy_paths(monkeypatch) == ((409, "no_fresh_quote"), False, False)


def _with_skill(r):
    close = r["df"]["Close"]
    idx = [close.index.get_loc(d) for d in r["lr_dates_test"]]
    base = close.iloc[[i - 1 for i in idx]].to_numpy()
    skilled = base + 0.8 * (close.iloc[idx].to_numpy() - base)
    r["lr_eval"]["predictions"] = r["lstm_eval"]["predictions"] = skilled
    return r


def test_verdict_says_whether_the_shown_forecast_beats_naive():
    bad = evaluation.build_evaluation(make_result(lr_noise=0.05, ls_noise=0.05))
    assert bad["beats_naive"] is False and bad["verdict"].startswith("Does not beat naive")
    good = evaluation.build_evaluation(_with_skill(make_result()))
    assert good["beats_naive"] is True and good["verdict"].startswith("Beat naive")
    few = evaluation.build_evaluation(make_result(n_test=10))
    assert few["beats_naive"] is False and few["verdict"].startswith("Not enough past days")


def test_forecast_is_named_after_the_models_that_have_weight():
    assert ensemble.model_label({"linear_regression": 0.0, "lstm": 1.0, "llm_panel": 0.0, "mode": "fixed"}) == "LSTM"
    assert ensemble.model_label({"linear_regression": 0.4, "lstm": 0.6, "llm_panel": 0.0}) == "Linear Regression + LSTM"


def _pipeline_result():
    r = make_result(lr_noise=0.05, ls_noise=0.05)
    m = {"rmse": 1.0, "mae": 1.0, "r2": 0.1, "mape": 1.0, "accuracy_pct": 50.0}
    r["lr_eval"].update(m); r["lstm_eval"].update(m)
    cur = float(r["df"]["Close"].iloc[-1])
    r.update(current_price=cur, lr_next_price=cur * 1.05, lstm_next_price=cur * 1.05, data_quality={"is_valid": True},
             llm_panel_summary=None, llm_results=None, confidence=None, walk_forward_lr=None, walk_forward_lstm=None, run_metadata={},
             final_ensemble={"current_price": cur, "final_predicted_price": cur * 1.05, "predicted_pct_change": 5.0,
                             "component_predictions": {"lstm": cur * 1.05},
                             "weights_used": {"linear_regression": 0.0, "lstm": 1.0, "llm_panel": 0.0}})
    return r


@pytest.mark.parametrize("compute", [
    lambda job: webapp_app._compute_api_predict("T", "2y", 1, "auto", True, False, False, False, job),
    lambda job: webapp_app._compute_api_signal("T", "2y", 1, job)])
def test_both_older_apis_return_the_naive_comparison(monkeypatch, compute):
    monkeypatch.setattr(webapp_app.pipeline, "run_pipeline", lambda **kw: _pipeline_result())
    job = {}; compute(job)
    b = job["_payload"]["baseline"]
    assert b["beats_naive"] is False and b["verdict"].startswith("Does not beat naive") and b["naive_rmse"] > 0
    assert job["_payload"]["model"] == "LSTM"


def test_a_failed_comparison_makes_no_claim(monkeypatch):
    monkeypatch.setattr(evaluation, "build_evaluation", MagicMock(side_effect=ValueError("misaligned")))
    b = webapp_app._naive_comparison({})
    assert b["beats_naive"] is False and "could not be computed" in b["verdict"]


def test_verdict_comes_before_any_price_or_signal():
    page = (ROOT / "webapp/templates/results.html").read_text(encoding="utf-8")
    verdict = page.index("r.evaluation.verdict")
    assert verdict < page.index("final_predicted_price") and verdict < page.index("Ensemble Vote")
    js = (ROOT / "webapp/static/ws.js").read_text(encoding="utf-8")
    body = js[js.index("function renderForecast("):]; body = body[body.index("root.append(bento("):]
    assert body.index("verdictNote(") < body.index("f.final_price")
    snap = js[js.index("panel('Model Forecast Snapshot'"):]
    assert snap.index("verdictNote(") < snap.index("fc.final_price")


def test_no_page_promises_real_time_prices():
    for p in ("webapp/templates/workstation.html", "public/index.html", "webapp/static/ws.js", "public/static/ws.js"):
        text = (ROOT / p).read_text(encoding="utf-8")
        assert not re.search(r"real-time (quotes|charts)", text), p
        assert "on 12 instruments" not in text, p
