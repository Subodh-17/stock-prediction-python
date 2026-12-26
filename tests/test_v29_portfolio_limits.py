"""The optional portfolio limits count every holding, and both paper-order routes apply them."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import config
import evaluation
import market_data
import webapp.app as webapp_app
from tests.test_v24_p2_remediation import _buy_ensemble, _setup_paper
from tests.v17_helpers import fixture_bars
from trading.brokers.paper_broker import PaperBroker
from trading.trade_executor import execute_trade_decision

# 10,000 cash + 100 MSFT at 100 = 20,000 in total, of which AAPL is 0.
STATE = {"cash": 10000.0, "holdings": {"MSFT": 100}, "avg_price": {"MSFT": 100.0}}


@pytest.fixture
def paper(monkeypatch, tmp_path):
    prices = {"MSFT": 100.0, "AAPL": 100.0}

    class Svc:
        def get_quote(self, sym, force=False):
            if prices[sym] is None:
                raise market_data.ProviderError("no quote")
            return market_data.Quote(
                provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=prices[sym], currency="USD",
                freshness="delayed", data_type="delayed", delay_seconds=900.0, session="regular",
                timezone="America/New_York", source_ts=datetime.now(timezone.utc).isoformat())
    _setup_paper(monkeypatch, tmp_path, {**STATE, "holdings": dict(STATE["holdings"]), "avg_price": dict(STATE["avg_price"])})
    monkeypatch.setattr(market_data, "_service", Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: Svc())
    monkeypatch.setattr(config, "MAX_POSITION_PCT", 1.0)
    monkeypatch.setattr(config, "MAX_ORDER_VALUE", 1e9)
    return prices


def _web(symbol, qty):
    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    return c.post("/api/v2/paper/order", json={"symbol": symbol, "side": "BUY", "quantity": qty, "confirm": True},
                  headers={"X-CSRF-Token": tok})


def _web_ok(symbol, qty):
    r = _web(symbol, qty)
    return r.status_code == 200, r.get_json().get("message", "")


def _cli_ok(symbol, qty):
    r = execute_trade_decision(symbol, _buy_ensemble(100.0), quantity_override=qty, verbose=False)
    return r["executed"], r.get("reason") or ""


BOTH = pytest.mark.parametrize("buy", [_web_ok, _cli_ok], ids=["web", "cli"])


@BOTH
def test_exposure_is_measured_against_the_whole_portfolio(paper, monkeypatch, buy):
    monkeypatch.setattr(config, "MAX_PORTFOLIO_EXPOSURE_PCT", 30.0)      # 30% of 20,000 = 6,000
    assert buy("AAPL", 50)[0]                                           # 5,000: refused when only cash was counted
    ok, why = buy("AAPL", 20)                                           # 5,000 + 2,000
    assert not ok and "MAX_PORTFOLIO_EXPOSURE_PCT" in why


@BOTH
def test_daily_loss_counts_a_fall_in_another_holding(paper, monkeypatch, buy):
    monkeypatch.setattr(config, "DAILY_LOSS_LIMIT_PCT", 5.0)
    assert buy("AAPL", 1)[0]                                            # records today's start: 20,000
    paper["MSFT"] = 80.0                                                # -2,000 = -10%
    ok, why = buy("AAPL", 1)
    assert not ok and "Daily loss limit" in why


@BOTH
def test_a_holding_without_a_price_blocks_the_limits_instead_of_being_ignored(paper, monkeypatch, buy):
    monkeypatch.setattr(config, "MAX_PORTFOLIO_EXPOSURE_PCT", 90.0)
    paper["MSFT"] = None
    ok, why = buy("AAPL", 1)
    assert not ok and "MSFT" in why
    assert PaperBroker().get_position("AAPL") == 0


def test_web_order_does_not_add_to_a_position_past_its_stop_loss(paper, monkeypatch):
    monkeypatch.setattr(config, "STOP_LOSS_PCT", 5.0)
    paper["MSFT"] = 90.0
    ok, why = _web_ok("MSFT", 1)
    assert not ok and "STOP_LOSS" in why


def test_calibrated_backtest_uses_the_open_and_close_of_the_same_day(paper, monkeypatch):
    """For a two-day target the close used to come from the day after the open."""
    from models.backtesting import RealisticBacktestEngine
    bars = fixture_bars(160, seed=7, start="2024-01-02")
    seen = {}
    real = RealisticBacktestEngine.run

    def spy(self, **kw):
        seen.update(kw)
        return real(self, **kw)
    monkeypatch.setattr(RealisticBacktestEngine, "run", spy)
    svc = market_data.get_service()
    svc.__class__.get_history = lambda self, sym, period: {"bars": [
        {"t": str(i)[:10], "o": float(r.Open), "h": float(r.High), "l": float(r.Low), "c": float(r.Close), "v": float(r.Volume)}
        for i, r in bars.iterrows()], "provider": "stub"}
    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    r = c.post("/api/v2/backtest/calibrated", json={"symbol": "AAPL", "period": "1y", "target_type": "open_to_open"},
               headers={"X-CSRF-Token": tok})
    assert r.status_code == 200, r.get_json()
    day = bars.loc[pd.DatetimeIndex(seen["dates"])]
    np.testing.assert_allclose(seen["open_prices"], day["Open"])
    np.testing.assert_allclose(seen["close_prices"], day["Close"])


def test_a_model_with_no_weight_is_not_reported_as_a_separate_ensemble(monkeypatch):
    rows = {m: {"rmse_improvement_vs_naive_pct": -1.0} for m in ("linear_regression", "lstm", "lr_lstm_ensemble")}
    monkeypatch.setattr(config, "ENSEMBLE_WEIGHTS", {"linear_regression": 0.0, "lstm": 1.0, "llm_panel": 0.0})
    assert "ensemble" not in evaluation._conclusion(rows)
    monkeypatch.setattr(config, "ENSEMBLE_WEIGHTS", {"linear_regression": 0.5, "lstm": 0.5, "llm_panel": 0.0})
    assert "ensemble" in evaluation._conclusion(rows)
