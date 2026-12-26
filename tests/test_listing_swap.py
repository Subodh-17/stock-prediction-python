"""A busy or broken Yahoo must never turn INFY (New York) into INFY.NS (Mumbai), and a forecast made from one listing must
never trade another. The network is replaced; yfinance's own exceptions are the real ones."""
import pandas as pd
import pytest
import yfinance as yf
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError, YFTzMissingError

import config
import data_sources as ds
from data_sources.base import DataSourceError
from tests.test_v24_p2_remediation import _setup_paper
from tests.v17_helpers import fixture_bars
from trading import trade_executor
from trading.brokers.paper_broker import PaperBroker


def _missing(sym):
    return YFPricesMissingError(sym, "", yahoo_reason="No data found, symbol may be delisted")


@pytest.fixture
def yahoo(monkeypatch):
    """answers[symbol] is a frame or the exception Yahoo's library raises; every other symbol does not exist."""
    answers, calls = {}, []

    class FakeTicker:
        def __init__(self, sym):
            self.sym = sym

        def history(self, **kw):
            assert kw["raise_errors"] is True      # without it the library hides errors in an empty table
            calls.append(self.sym)
            a = answers.get(self.sym, _missing(self.sym))
            if isinstance(a, Exception):
                raise a
            return a

    monkeypatch.setattr(yf, "Ticker", FakeTicker)
    monkeypatch.setattr(config, "DATA_FETCH_MAX_RETRIES", 0)
    monkeypatch.setattr(config, "UPSTOX_CLIENT_ID", "")
    monkeypatch.setattr(config, "GROWW_ACCESS_TOKEN", "")
    monkeypatch.setattr(config, "GROWW_API_KEY", "")
    return answers, calls


@pytest.mark.parametrize("source", ["yfinance", "auto"])
@pytest.mark.parametrize("trouble", [
    YFRateLimitError(),
    ConnectionError("Connection timed out"),
    ValueError("Expecting value: line 1 column 1 (char 0)"),
    YFPricesMissingError("INFY", "(period=2y)(Yahoo status_code = 500)"),
    pd.DataFrame(),
])
def test_trouble_at_yahoo_never_switches_to_the_indian_listing(yahoo, source, trouble):
    answers, calls = yahoo
    answers.update({"INFY": trouble, "INFY.NS": fixture_bars(30), "INFY.BO": fixture_bars(30)})
    with pytest.raises(DataSourceError) as e:
        ds.fetch_stock_data("INFY", source=source, verbose=False)
    assert calls == ["INFY"] and "INFY.NS" in str(e.value)      # the message tells an Indian user what to type


def test_a_symbol_yahoo_does_not_know_still_finds_its_indian_listing(yahoo):
    answers, calls = yahoo
    answers["RELIANCE.NS"] = fixture_bars(30)
    df = ds.fetch_stock_data("RELIANCE", source="auto", verbose=False)
    assert df.attrs["resolved_ticker"] == "RELIANCE.NS" and calls == ["RELIANCE", "RELIANCE.NS"]


def test_the_longest_period_tells_unknown_from_busy_too(yahoo, monkeypatch):
    """For period="max" the library first looks up a timezone and reports every problem as "no timezone found"."""
    answers, _ = yahoo
    short, busy = yf.Ticker.history, set()

    def history(self, **kw):
        if kw["period"] == "max" and (self.sym in busy or self.sym not in answers):
            raise YFTzMissingError(self.sym)
        return short(self, **kw)

    monkeypatch.setattr(yf.Ticker, "history", history)
    answers["RELIANCE.NS"] = fixture_bars(30)
    assert ds.fetch_stock_data("RELIANCE", period="max", verbose=False).attrs["resolved_ticker"] == "RELIANCE.NS"
    answers.update({"INFY": YFRateLimitError(), "INFY.NS": fixture_bars(30)})
    busy.add("INFY")
    with pytest.raises(DataSourceError):
        ds.fetch_stock_data("INFY", period="max", verbose=False)


def test_trouble_on_nse_does_not_switch_to_bse(yahoo):
    answers, calls = yahoo
    answers.update({"RELIANCE.NS": YFRateLimitError(), "RELIANCE.BO": fixture_bars(30)})
    with pytest.raises(DataSourceError):
        ds.fetch_stock_data("RELIANCE", source="yfinance", verbose=False)
    assert calls == ["RELIANCE", "RELIANCE.NS"]


@pytest.mark.parametrize("ticker,trouble,served", [
    ("INFY", YFRateLimitError(), None),                 # may be the New York listing: an Indian broker must not answer
    ("INFY.NS", YFRateLimitError(), "INFY.NS"),         # the same listing from another source is fine
    ("RELIANCE", None, "RELIANCE.NS"),                  # unknown to Yahoo: allowed, and labelled as the NSE listing
])
def test_indian_brokers_answer_only_for_an_indian_listing(yahoo, monkeypatch, ticker, trouble, served):
    answers, _ = yahoo
    if trouble:
        answers[ticker] = trouble
    asked = []
    monkeypatch.setattr(config, "UPSTOX_CLIENT_ID", "fake")
    monkeypatch.setattr(config, "is_broker_market_data_allowed", lambda: True)
    monkeypatch.setattr(ds.upstox_source, "fetch", lambda t, *a, **k: (asked.append(t), fixture_bars(30))[1])
    if served is None:
        with pytest.raises(DataSourceError):
            ds.fetch_stock_data(ticker, source="auto", verbose=False)
        assert asked == []
    else:
        df = ds.fetch_stock_data(ticker, source="auto", verbose=False)
        assert asked == [ticker] and df.attrs.get("resolved_ticker", ticker) == served


def test_choosing_a_broker_for_a_bare_symbol_names_the_listing(monkeypatch):
    monkeypatch.setattr(config, "is_broker_market_data_allowed", lambda: True)
    monkeypatch.setattr(ds.groww_source, "fetch", lambda *a, **k: fixture_bars(30))
    assert ds.fetch_stock_data("INFY", source="groww", verbose=False).attrs["resolved_ticker"] == "INFY.NS"


def test_daily_bars_keep_plain_dates_and_intraday_bars_keep_the_exchange_zone(yahoo):
    answers, _ = yahoo
    bars = fixture_bars(5)
    bars.index = pd.date_range("2026-03-02", periods=5, tz="America/New_York")
    answers["INFY"] = bars
    fetch = ds.yfinance_source.fetch
    assert fetch("INFY", interval="1d", keep_tz=True).index.tz is None
    assert str(fetch("INFY", interval="5m", keep_tz=True).index.tz) == "America/New_York"


@pytest.mark.parametrize("predicted", [1600.0, 1500.0, 1400.0])      # buy, hold, sell
def test_a_forecast_from_another_listing_never_trades(monkeypatch, tmp_path, predicted):
    _setup_paper(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "STOP_LOSS_PCT", 1.0)
    monkeypatch.setattr(config, "TAKE_PROFIT_PCT", 1.0)              # 12 -> 1500 would look like a huge profit
    PaperBroker().place_order("INFY", "BUY", 3, 12.0)
    ens = {"current_price": 1500.0, "final_predicted_price": predicted,
           "predicted_pct_change": (predicted / 1500.0 - 1) * 100}
    out = trade_executor.execute_trade_decision("INFY", ens, verbose=False, data_ticker="INFY.NS")
    assert not out["executed"] and "INFY.NS" in out["reason"]
    assert PaperBroker().get_position("INFY") == 3
    same = trade_executor.execute_trade_decision("INFY", {**ens, "final_predicted_price": 1400.0, "predicted_pct_change": -6.7},
                                                 verbose=False, data_ticker="INFY")
    assert same["executed"]


def test_the_command_line_passes_the_real_listing_on(monkeypatch):
    import trade
    seen = {}
    monkeypatch.setattr("sys.argv", ["trade.py", "--ticker", "INFY"])
    monkeypatch.setattr(trade.pipeline, "run_pipeline", lambda **k: {"final_ensemble": {}, "resolved_ticker": "INFY.NS"})
    monkeypatch.setattr(trade, "execute_trade_decision", lambda **k: (seen.update(k), {"executed": False, "reason": "x"})[1])
    trade.main()
    assert seen["ticker"] == "INFY" and seen["data_ticker"] == "INFY.NS"


def test_web_trade_and_api_pass_the_real_listing_on(monkeypatch):
    from webapp import app as webapp
    seen = {}
    monkeypatch.setattr(webapp, "_get_cached_result", lambda: {"ticker": "INFY", "resolved_ticker": "INFY.NS", "final_ensemble": {}})
    monkeypatch.setattr(webapp, "execute_trade_decision", lambda **k: (seen.update(k), {"executed": False, "reason": "x"})[1])
    monkeypatch.setitem(webapp.app.config, "WTF_CSRF_ENABLED", False)
    with webapp.app.test_request_context("/trade", method="POST", data={"mode": "paper"}):
        webapp.trade()
    assert seen["data_ticker"] == "INFY.NS"

    result = {"resolved_ticker": "INFY.NS", "current_price": 1.0, "data_quality": {}, "lr_next_price": 1.0, "lstm_next_price": 1.0,
              "lr_eval": {}, "lstm_eval": {}, "llm_panel_summary": None, "confidence": {}, "walk_forward_lr": None,
              "walk_forward_lstm": None, "run_metadata": {}, "final_ensemble": {"weights_used": {}}}
    monkeypatch.setattr(webapp, "_pipeline_or_task_error", lambda **k: result)
    monkeypatch.setattr(webapp, "generate_signal", lambda e: {})
    monkeypatch.setattr(webapp, "_naive_comparison", lambda r: None)
    monkeypatch.setattr(webapp, "_public_metrics", lambda e: {})
    monkeypatch.setattr(webapp.backtest_mod, "backtest_from_pipeline_result",
                        lambda r, **k: type("B", (), {"to_dict": lambda self: {}})())
    for compute, args in ((webapp._compute_api_predict, ("INFY", "2y", 1, "auto", True, False, False, False)),
                          (webapp._compute_api_signal, ("INFY", "2y", 1)),
                          (webapp._compute_api_backtest, ("INFY", "2y", 1, "lr", "auto", False))):
        job = {}
        compute(*args, job)
        assert job["_payload"]["resolved_ticker"] == "INFY.NS"
