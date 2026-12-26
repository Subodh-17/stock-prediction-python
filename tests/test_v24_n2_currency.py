"""V24-N2 & N4 regression tests: mixed-currency portfolios, stale/missing equity, sizing, paper orders, and formatting."""
import json
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

import market_data
import research_workspace
import webapp.api_v2 as api_v2
import webapp.app as webapp_app


def _setup_isolated(monkeypatch, tmp_path, state):
    import config
    p_path = tmp_path / "paper.json"
    p_path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(p_path))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    api_v2._hits.clear()


def _q(sym, price, currency=None, freshness="delayed", exchange="US/UNSPECIFIED", source_ts="AUTO", quality_flags=None):
    ts = datetime.now(timezone.utc).isoformat() if source_ts == "AUTO" else source_ts
    return market_data.Quote(
        provider="stub",
        symbol=sym,
        exchange=exchange,
        price=price,
        currency=currency,
        freshness=freshness,
        source_ts=ts,
        data_type="delayed" if freshness == "delayed" else ("realtime" if freshness == "live" else "unknown"),
        delay_seconds=900.0 if freshness == "delayed" else None,
        quality_flags=list(quality_flags or ()),
    )


def test_n2_mixed_usd_and_inr_never_summed_across_portfolio_risk_sizing_and_buy(monkeypatch, tmp_path):
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 1000.0,
        "holdings": {"AAPL": 10, "TCS.NS": 10},
        "avg_price": {"AAPL": 180.0, "TCS.NS": 3500.0},
    })

    class _Svc:
        def get_quote(self, sym, force=False):
            if sym == "AAPL":
                return _q("AAPL", 200.0, "USD")
            return _q(sym, 4000.0, "INR", exchange="NSE")

        def get_history(self, sym, period="1y"):
            return {"bars": []}

    monkeypatch.setattr(market_data, "_service", _Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: _Svc())

    # Compatibility 3-tuple returns None equity on mixed currencies (never 43000.0)
    _, positions, equity = api_v2._portfolio_snapshot()
    assert equity is None
    assert {p["symbol"]: p["currency"] for p in positions} == {"AAPL": "USD", "TCS.NS": "INR"}

    c = webapp_app.app.test_client()
    hdr = {"X-CSRF-Token": c.get("/api/v2/auth/status").get_json()["csrf_token"]}

    rp = c.get("/api/v2/portfolio")
    assert rp.status_code == 200
    jp = rp.get_json()
    assert jp["currency"] is None
    assert jp["equity_estimate"] is None
    assert jp["equity_available"] is False
    assert "more than one currency" in jp["equity_reason"]

    rr = c.get("/api/v2/risk")
    assert rr.status_code == 200
    jr = rr.get_json()
    assert jr["equity_estimate"] is None
    assert jr["cash_weight_pct"] is None
    assert jr["largest_position_pct"] is None
    assert all(p["weight_pct"] is None for p in jr["positions"])

    rs = c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5")
    assert rs.status_code == 409
    assert rs.get_json()["error"] == "mixed_currency"

    # Blocking cross-currency/mixed-currency BUY cleanly returns 409 without mutating holdings
    r_buy = c.post("/api/v2/paper/order", json={"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True}, headers=hdr)
    assert r_buy.status_code == 409
    assert r_buy.get_json()["error"] == "mixed_currency"

    # Existing position unwind via SELL remains permitted so users can exit mixed positions (within MAX_ORDER_VALUE)
    r_sell = c.post("/api/v2/paper/order", json={"symbol": "NSE:TCS", "side": "SELL", "quantity": 2, "confirm": True}, headers=hdr)
    assert r_sell.status_code == 200
    assert r_sell.get_json()["currency"] == "INR"


def test_n2_valid_single_currency_usd_and_inr_portfolios(monkeypatch, tmp_path):
    # USD-only portfolio
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 5000.0, "holdings": {"AAPL": 10}, "avg_price": {"AAPL": 180.0},
    })

    class _Svc:
        def get_quote(self, sym, force=False):
            if sym == "AAPL":
                return _q("AAPL", 200.0, "USD")
            if sym == "NSE:TCS":
                return _q("NSE:TCS", 4000.0, "INR", exchange="NSE")
            raise market_data.InvalidSymbol(sym)

        def get_history(self, sym, period="1y"):
            return {"bars": []}

    monkeypatch.setattr(market_data, "_service", _Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: _Svc())
    c = webapp_app.app.test_client()
    hdr = {"X-CSRF-Token": c.get("/api/v2/auth/status").get_json()["csrf_token"]}

    jp = c.get("/api/v2/portfolio").get_json()
    assert jp["currency"] == "USD"
    assert jp["equity_available"] is True
    assert jp["incomplete"] is False
    assert jp["equity_estimate"] == 7000.0

    jr = c.get("/api/v2/risk").get_json()
    assert jr["currency"] == "USD"
    assert round(jr["largest_position_pct"], 2) == 28.57

    # Same-currency sizing succeeds; cross-currency sizing & BUY rejected cleanly
    assert c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=2&stop_pct=5").status_code == 200
    rs_inr = c.get("/api/v2/risk/size?symbol=NSE:TCS&risk_pct=2&stop_pct=5")
    assert rs_inr.status_code == 409 and rs_inr.get_json()["error"] == "mixed_currency"

    r_bad_buy = c.post("/api/v2/paper/order", json={"symbol": "NSE:TCS", "side": "BUY", "quantity": 1, "confirm": True}, headers=hdr)
    assert r_bad_buy.status_code == 409 and r_bad_buy.get_json()["error"] == "mixed_currency"

    # INR-only portfolio
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 20000.0, "holdings": {"NSE:TCS": 5}, "avg_price": {"NSE:TCS": 3900.0},
    })
    jp_in = c.get("/api/v2/portfolio").get_json()
    assert jp_in["currency"] == "INR" and jp_in["equity_estimate"] == 40000.0
    rs_in = c.get("/api/v2/risk/size?symbol=NSE:TCS&risk_pct=2&stop_pct=5")
    assert rs_in.status_code == 200 and rs_in.get_json()["currency"] == "INR"


def test_n2_stale_missing_zero_equity_and_all_cash(monkeypatch, tmp_path):
    # 1. All holdings stale -> equity unavailable (not cash-only), weights None, sizing refuses cleanly
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 10000.0, "holdings": {"AAPL": 5}, "avg_price": {"AAPL": 150.0},
    })

    class _StaleSvc:
        def get_quote(self, sym, force=False):
            return _q("AAPL", 200.0, "USD", freshness="stale")

        def get_history(self, sym, period="1y"):
            return {"bars": []}

    monkeypatch.setattr(market_data, "_service", _StaleSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _StaleSvc())
    c = webapp_app.app.test_client()

    jp = c.get("/api/v2/portfolio").get_json()
    assert jp["equity_estimate"] is None
    assert jp["equity_available"] is False
    assert jp["incomplete"] is True
    assert jp["positions"][0]["price"] is None and jp["positions"][0]["market_value"] is None

    jr = c.get("/api/v2/risk").get_json()
    assert jr["largest_position_pct"] is None and jr["cash_weight_pct"] is None

    rs_stale = c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5")
    assert rs_stale.status_code == 409 and rs_stale.get_json()["error"] == "no_quote"

    # Even if target has fresh quote, unavailable portfolio equity refuses cleanly with 409 (never 500 TypeError)
    class _SplitSvc:
        def get_quote(self, sym, force=False):
            return _q(sym, 200.0 if sym == "MSFT" else 200.0, "USD", freshness="delayed" if sym == "MSFT" else "stale")

        def get_history(self, sym, period="1y"):
            return {"bars": []}

    monkeypatch.setattr(market_data, "_service", _SplitSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _SplitSvc())
    rs_eq_unavail = c.get("/api/v2/risk/size?symbol=MSFT&risk_pct=1&stop_pct=5")
    assert rs_eq_unavail.status_code == 409 and rs_eq_unavail.get_json()["error"] == "equity_unavailable"

    # 2. Zero equity on held single-currency position -> weights None
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": -1000.0, "holdings": {"AAPL": 5}, "avg_price": {"AAPL": 200.0},
    })

    class _FreshSvc:
        def get_quote(self, sym, force=False):
            return _q(sym, 200.0, "USD", freshness="delayed")

        def get_history(self, sym, period="1y"):
            return {"bars": []}

    monkeypatch.setattr(market_data, "_service", _FreshSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _FreshSvc())
    jr_zero = c.get("/api/v2/risk").get_json()
    assert jr_zero["equity_estimate"] == 0.0
    assert jr_zero["largest_position_pct"] is None and jr_zero["cash_weight_pct"] is None
    assert jr_zero["positions"][0]["weight_pct"] is None

    # 3. All-cash empty portfolio -> largest_position_pct is None (not 0), cash_weight_pct is 100.0, C1 sizing note
    _setup_isolated(monkeypatch, tmp_path, {"cash": 50000.0, "holdings": {}, "avg_price": {}})
    jp_cash = c.get("/api/v2/portfolio").get_json()
    assert jp_cash["currency"] is None and jp_cash["equity_estimate"] == 50000.0
    jr_cash = c.get("/api/v2/risk").get_json()
    assert jr_cash["largest_position_pct"] is None and jr_cash["cash_weight_pct"] == 100.0
    rs_cash = c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5").get_json()
    assert rs_cash["currency"] == "USD" and "unitless" in rs_cash["cash_currency_note"].lower()


def test_n4_research_workspace_price_formatting_no_scientific_notation():
    assert research_workspace._fmt_price(0.00005) == "0.0001"
    assert research_workspace._fmt_price(0.43219) == "0.4322"
    assert research_workspace._fmt_price(1234.5) == "1,234.50"
    assert research_workspace._fmt_price(None) == "—"

    bars = [
        {"t": d.strftime("%Y-%m-%d"), "o": 0.00005, "h": 0.0005, "l": 0.00004, "c": 0.000045, "v": 1000}
        for d in pd.bdate_range("2026-01-01", periods=30)
    ]
    bars[5]["c"] = 0.0005
    bars[-1]["c"] = 0.0001
    res = research_workspace.technical_from_bars(bars)
    rng_item = next(x for x in res["descriptions"] if x["id"] == "range")
    assert "e-" not in rng_item["text"] and "0.0005" in rng_item["text"]


# --------------------------------------------------------------------- BUY guard: currency comes from quotes, not suffixes
def _guard_client(monkeypatch, tmp_path, holdings, quotes):
    """`quotes`: yahoo symbol -> (price, currency). A symbol that is absent has no quote (provider outage)."""
    _setup_isolated(monkeypatch, tmp_path, {"cash": 100000.0, "holdings": holdings,
                                            "avg_price": {s: 50.0 for s in holdings}})

    class _Svc:
        def get_quote(self, sym, force=False):
            y = market_data.resolve_instrument(sym).yahoo_symbol
            price, cur = quotes.get(y, (None, None))
            return _q(y, price, cur, freshness="delayed" if price else "unavailable")

    monkeypatch.setattr(market_data, "get_service", lambda: _Svc())
    c = webapp_app.app.test_client()
    hdr = {"X-CSRF-Token": c.get("/api/v2/auth/status").get_json()["csrf_token"]}

    def buy(sym):
        r = c.post("/api/v2/paper/order", json={"symbol": sym, "side": "BUY", "quantity": 1, "confirm": True}, headers=hdr)
        return r.status_code, r.get_json().get("error")

    return c, buy


def test_n2_pence_quoted_lse_shares_can_be_bought_again(monkeypatch, tmp_path):
    c, buy = _guard_client(monkeypatch, tmp_path, {}, {"VOD.L": (75.0, "GBp"), "BP.L": (420.0, "GBp"), "AAPL": (200.0, "USD")})
    assert [buy("VOD.L"), buy("VOD.L"), buy("BP.L")] == [(200, None)] * 3
    assert buy("AAPL") == (409, "mixed_currency")
    assert c.get("/api/v2/portfolio").get_json()["currency"] == "GBp"


@pytest.mark.parametrize("held, price, ccy", [("NESN.SW", 90.0, "CHF"), ("005930.KS", 700.0, "KRW"), ("BTC-INR", 500.0, "INR")])
def test_n2_unlisted_suffix_is_never_assumed_to_be_usd(monkeypatch, tmp_path, held, price, ccy):
    c, buy = _guard_client(monkeypatch, tmp_path, {held: 5}, {held: (price, ccy), "AAPL": (200.0, "USD")})
    assert buy("AAPL") == (409, "mixed_currency")
    assert buy(held) == (200, None)
    assert c.get("/api/v2/portfolio").get_json()["positions"][0]["quantity"] == 6


def test_n2_buy_is_refused_while_a_held_currency_cannot_be_confirmed(monkeypatch, tmp_path):
    c, buy = _guard_client(monkeypatch, tmp_path, {"NESN.SW": 5}, {"AAPL": (200.0, "USD")})
    assert buy("AAPL") == (409, "unknown_currency")
    assert c.get("/api/v2/portfolio").get_json()["positions"][0]["currency"] is None


def test_n2_missing_quote_does_not_block_a_plain_us_holding_or_invent_a_second_lse_currency(monkeypatch, tmp_path):
    _, buy = _guard_client(monkeypatch, tmp_path, {"AAPL": 5}, {"MSFT": (400.0, "USD")})
    assert buy("MSFT") == (200, None)
    c, _ = _guard_client(monkeypatch, tmp_path, {"VOD.L": 1, "BP.L": 1}, {"VOD.L": (75.0, "GBp")})
    j = c.get("/api/v2/portfolio").get_json()
    assert (j["currency"], j["equity_available"], j["incomplete"]) == ("GBp", True, True)


def test_n2_holding_added_by_a_concurrent_order_is_not_ignored(monkeypatch, tmp_path):
    """The held quotes are fetched before the lock, so a position that appears in between must fail closed."""
    import contextlib
    from trading.brokers.paper_broker import PaperBroker
    _, buy = _guard_client(monkeypatch, tmp_path, {}, {"AAPL": (200.0, "USD"), "NESN.SW": (90.0, "CHF")})
    real = PaperBroker.transaction

    @contextlib.contextmanager
    def racing(self):
        with real(self):
            self.state["holdings"]["NESN.SW"] = 1
            yield self

    monkeypatch.setattr(PaperBroker, "transaction", racing)
    assert buy("AAPL") == (409, "unknown_currency")


def test_n2_cli_execute_trade_decision_enforces_currency(monkeypatch, tmp_path):
    """CLI / executor path (trade.py -> execute_trade_decision) enforces the same BUY currency rules."""
    from trading.brokers.paper_broker import PaperBroker
    from trading.trade_executor import execute_trade_decision

    quotes = {
        "AAPL": (200.0, "USD", "NASDAQ"),
        "MSFT": (300.0, "USD", "NASDAQ"),
        "TCS.NS": (4000.0, "INR", "NSE"),
        "VOD.L": (75.0, "GBp", "LSE"),
    }

    class _Svc:
        def get_quote(self, sym, force=False):
            px, ccy, ex = quotes[sym]
            return _q(sym, px, ccy, exchange=ex)

    monkeypatch.setattr(market_data, "_service", _Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: _Svc())

    # 1. Holding USD (AAPL): buying INR (TCS.NS) or LSE (VOD.L) is blocked; buying USD (MSFT) succeeds.
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 50000.0, "holdings": {"AAPL": 10}, "avg_price": {"AAPL": 180.0},
    })
    buy_signal = {"final_predicted_price": 4400.0, "current_price": 4000.0, "predicted_pct_change": 10.0}
    res_inr = execute_trade_decision("TCS.NS", final_ensemble=buy_signal, mode="paper", auto_confirm=True, verbose=False)
    assert res_inr["executed"] is False and "without FX conversion" in res_inr["reason"]
    assert PaperBroker.read_only().state["holdings"] == {"AAPL": 10}

    lse_buy = {"final_predicted_price": 82.0, "current_price": 75.0, "predicted_pct_change": 9.33}
    res_lse = execute_trade_decision("VOD.L", final_ensemble=lse_buy, mode="paper", auto_confirm=True, verbose=False)
    assert res_lse["executed"] is False and "without FX conversion" in res_lse["reason"]

    msft_buy = {"final_predicted_price": 330.0, "current_price": 300.0, "predicted_pct_change": 10.0}
    res_usd = execute_trade_decision("MSFT", final_ensemble=msft_buy, mode="paper", auto_confirm=True, verbose=False)
    assert res_usd["executed"] is True
    assert PaperBroker.read_only().state["holdings"]["MSFT"] > 0

    # 2. Same-currency LSE add-on (VOD.L GBp while holding only VOD.L GBp) is allowed.
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 50000.0, "holdings": {"VOD.L": 5}, "avg_price": {"VOD.L": 70.0},
    })
    res_lse_same = execute_trade_decision("VOD.L", final_ensemble=lse_buy, mode="paper", auto_confirm=True, verbose=False)
    assert res_lse_same["executed"] is True

    # 3. Existing mixed portfolio still allows SELL unwind via execute_trade_decision.
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 5000.0, "holdings": {"AAPL": 10, "TCS.NS": 5}, "avg_price": {"AAPL": 180.0, "TCS.NS": 4000.0},
    })
    sell_signal = {"final_predicted_price": 180.0, "current_price": 200.0, "predicted_pct_change": -10.0}
    res_sell = execute_trade_decision("AAPL", final_ensemble=sell_signal, mode="paper", auto_confirm=True, verbose=False)
    assert res_sell["executed"] is True


def test_n2_classic_trade_route_enforces_currency_and_allows_same_currency(monkeypatch, tmp_path):
    """Classic POST /trade enforces the same BUY currency restrictions and permits same-currency BUYs."""
    from trading.brokers.paper_broker import PaperBroker

    quotes = {
        "AAPL": (200.0, "USD", "NASDAQ"),
        "TCS.NS": (4000.0, "INR", "NSE"),
        "INFY.NS": (1500.0, "INR", "NSE"),
    }

    class _Svc:
        def get_quote(self, sym, force=False):
            px, ccy, ex = quotes[sym]
            return _q(sym, px, ccy, exchange=ex)

    monkeypatch.setattr(market_data, "_service", _Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: _Svc())
    _setup_isolated(monkeypatch, tmp_path, {
        "cash": 100000.0, "holdings": {"TCS.NS": 5}, "avg_price": {"TCS.NS": 4000.0},
    })

    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]

    def _post_classic(sym, price):
        rid = f"n2-classic-{sym}"
        with webapp_app._RESULTS_LOCK:
            webapp_app._RESULTS_CACHE[rid] = {
                "ticker": sym,
                "final_ensemble": {
                    "final_predicted_price": price * 1.1,
                    "current_price": price,
                    "predicted_pct_change": 10.0,
                },
            }
        with c.session_transaction() as sess:
            sess["result_id"] = rid
            sess["csrf_token"] = tok
        return c.post("/trade", data={"mode": "paper", "csrf_token": tok})

    r_blocked = _post_classic("AAPL", 200.0)
    assert r_blocked.status_code == 200
    assert b"NOT EXECUTED" in r_blocked.data
    assert b"without FX conversion" in r_blocked.data
    assert PaperBroker.read_only().state["holdings"] == {"TCS.NS": 5}

    r_ok = _post_classic("INFY.NS", 1500.0)
    assert r_ok.status_code == 200
    assert b"EXECUTED" in r_ok.data
    assert PaperBroker.read_only().state["holdings"].get("INFY.NS", 0) > 0
