"""Sprint 5: read-only portfolio analytics (portfolio_analytics.py, GET /api/v2/portfolio/analytics).

Numerical results are checked against independent re-implementations (plain loops, np.polyfit, explicit sample
covariance) or hand-computed values. Offline and isolated: synthetic daily history via a fake yfinance fetch, a fake
per-symbol quote provider, and the paper portfolio / trade log in tmp_path. The analytics must never create or change
either file.
"""
import csv
import hashlib
import inspect
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import config                                # noqa: E402
import market_data as md                     # noqa: E402
import portfolio_analytics as pa             # noqa: E402
from market_data import ProviderError, QuoteProvider   # noqa: E402
from tests.v17_helpers import fixture_bars   # noqa: E402

UTC = timezone.utc
NOW = datetime(2025, 3, 3, 23, 0, tzinfo=UTC)                 # Monday after the US close; 3 Mar is complete
TRADE_FIELDS = ["timestamp", "ticker", "action", "mode", "broker", "predicted_pct_change", "current_price", "predicted_price",
                "quantity", "order_value", "status", "broker_order_id", "message"]


class Quotes(QuoteProvider):
    """Per-symbol fake quotes: {yahoo_symbol: (price, prev_close, currency)}; anything else -> provider error."""
    name = "yahoo"

    def __init__(self, table):
        self.table, self.supplies_realtime, self.covers_exchanges = table, False, ()
        super().__init__()

    def fetch_raw(self, inst):
        if inst.yahoo_symbol not in self.table:
            raise ProviderError("No data found for symbol", kind="no_data")
        px, prev, cur = self.table[inst.yahoo_symbol]
        return {"price": px, "open": px, "high": px, "low": px, "prev_close": prev, "volume": 10, "currency": cur,
                "source_ts": datetime.now(UTC) - timedelta(seconds=950), "data_type": "delayed", "delay_seconds": 900.0,
                "session": "regular", "timezone": "UTC"}


def frame(closes, end="2025-03-03", dates=None):
    idx = pd.DatetimeIndex(dates) if dates is not None else pd.bdate_range(end=end, periods=len(closes))
    c = np.asarray(closes, float)
    return pd.DataFrame({"Open": c, "High": c * 1.001, "Low": c * 0.999, "Close": c, "Volume": 1e6}, index=idx)


@pytest.fixture
def env(monkeypatch, tmp_path):
    import data_sources.yfinance_source as ys
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    monkeypatch.setattr(pa, "_now", lambda: NOW)
    pa._CACHE.clear()
    st = {"frames": {}, "errors": {}, "calls": [], "quotes": {}, "tmp": tmp_path}

    def fetch(ticker, period, interval, max_retries=None, timeout=None, keep_tz=False):
        st["calls"].append(ticker)
        if ticker in st["errors"]:
            from data_sources.base import DataSourceError
            raise DataSourceError(st["errors"][ticker])
        if ticker in st["frames"]:
            return st["frames"][ticker].copy()
        seed = int(hashlib.sha256(ticker.encode()).hexdigest()[:6], 16)
        return frame(list(fixture_bars(252, seed=seed)["Close"]))
    monkeypatch.setattr(ys, "fetch", fetch)

    def setup(holdings, cash, quotes, avg=None):
        st["quotes"] = quotes
        svc = md.MarketDataService([Quotes(quotes)])
        monkeypatch.setattr(md, "_service", svc)
        st["svc"] = svc
        doc = {"cash": cash, "holdings": holdings, "avg_price": avg or {s: quotes[s][0] * 0.9 for s in holdings if s in quotes}}
        (tmp_path / "paper.json").write_text(json.dumps(doc, indent=2))
        return svc
    st["setup"] = setup
    return st


def write_trades(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        w.writeheader()
        for ts, tic, act, qty, px, *rest in rows:
            mode = rest[0] if rest else "paper"
            status = rest[1] if len(rest) > 1 else "FILLED"
            w.writerow({"timestamp": ts, "ticker": tic, "action": act, "mode": mode, "broker": mode, "predicted_pct_change": "0",
                        "current_price": f"{px:.4f}", "predicted_price": f"{px:.4f}", "quantity": qty,
                        "order_value": f"{qty * px:.2f}", "status": status, "broker_order_id": "x", "message": ""})


def run(env, benchmark="auto", rf=0.0):
    return pa.build({"benchmark": benchmark, "rf": rf}, svc=env["svc"], now=NOW)


# ================================================================================================= pure maths
def test_risk_stats_match_an_independent_implementation():
    r = np.array([0.01, -0.02, 0.015, 0.0, -0.005, 0.03, -0.01] * 12)
    out = pa.risk_stats(r, rf_annual_pct=5.0)
    n = len(r)
    mean = sum(r) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in r) / (n - 1))
    down = math.sqrt(sum(min(x, 0.0) ** 2 for x in r) / n)
    assert out["annualized_volatility_pct"] == pytest.approx(sd * math.sqrt(252) * 100, abs=1e-3)
    assert out["downside_deviation_pct"] == pytest.approx(down * math.sqrt(252) * 100, abs=1e-3)
    assert out["sharpe"] == pytest.approx((mean - 0.05 / 252) / sd * math.sqrt(252), abs=1e-3)
    wealth = 1.0
    for x in r:
        wealth *= 1 + x
    assert out["cumulative_return_pct"] == pytest.approx((wealth - 1) * 100, abs=1e-3)
    assert out["annualized_return_pct"] == pytest.approx((wealth ** (252 / n) - 1) * 100, abs=1e-3)
    assert out["observations"] == n


def test_zero_volatility_has_no_sharpe():
    out = pa.risk_stats(np.zeros(80), 0.0)
    assert out["annualized_volatility_pct"] == 0 and out["sharpe"] is None and "undefined" in out["sharpe_note"]


def test_drawdown_peak_trough_recovery_and_duration():
    r = np.array([0.10, -0.20, 0.05, 0.30, -0.01])
    dates = ["d0", "d1", "d2", "d3", "d4", "d5"]
    out = pa.drawdown_stats(r, dates)
    # wealth: 1, 1.1, 0.88, 0.924, 1.2012, 1.189188
    assert out["max_drawdown_pct"] == pytest.approx((0.88 / 1.1 - 1) * 100, abs=1e-3)
    assert (out["peak_date"], out["trough_date"], out["recovery_date"]) == ("d1", "d2", "d4")
    assert out["longest_drawdown_days"] == 2 and out["current_drawdown_pct"] == pytest.approx((1.189188 / 1.2012 - 1) * 100, abs=1e-3)
    never = pa.drawdown_stats(np.array([0.1, -0.5, 0.1]), ["a", "b", "c", "d"])
    assert never["recovery_date"] is None and never["recovered"] is False
    crash = pa.drawdown_stats(np.array([-0.9, -0.5]), ["a", "b", "c"])
    assert crash["max_drawdown_pct"] == pytest.approx(-95.0, abs=1e-9)
    flat_up = pa.drawdown_stats(np.full(5, 0.01), ["d0", "d1", "d2", "d3", "d4", "d5"])
    assert flat_up["max_drawdown_pct"] == 0.0 and flat_up["recovery_date"] is None and flat_up["recovered"] is True


def test_beta_correlation_and_tracking_error():
    rng = np.random.default_rng(4)
    rb = rng.normal(0, 0.01, 200)
    rp = 1.3 * rb + rng.normal(0, 0.004, 200)
    out = pa.beta_stats(rp, rb)
    assert out["beta"] == pytest.approx(np.polyfit(rb, rp, 1)[0], abs=1e-3)
    assert out["correlation"] == pytest.approx(np.corrcoef(rp, rb)[0, 1], abs=1e-3)
    assert out["tracking_error_pct"] == pytest.approx(np.std(rp - rb, ddof=1) * math.sqrt(252) * 100, abs=1e-3)
    flat = pa.beta_stats(rp, np.zeros(200))
    assert flat["beta"] is None and flat["note"]


def test_risk_contributions_sum_to_portfolio_volatility():
    rng = np.random.default_rng(7)
    R = rng.normal(0, 0.01, (300, 3)) + rng.normal(0, 0.01, (300, 1))
    w = np.array([0.5, 0.3, 0.1])                    # 10% cash
    sig, rc = pa.risk_contributions(R, w)
    S = np.zeros((3, 3))
    m = R.mean(axis=0)
    for t in range(len(R)):
        d = R[t] - m
        S += np.outer(d, d)
    S = S / (len(R) - 1) * 252
    assert sig == pytest.approx(math.sqrt(w @ S @ w), rel=1e-9)
    assert rc.sum() == pytest.approx(sig, rel=1e-9) and rc == pytest.approx(w * (S @ w) / sig, rel=1e-9)
    assert pa.risk_stats(R @ w, 0)["annualized_volatility_pct"] == pytest.approx(sig * 100, abs=1e-3)
    one_sig, one_rc = pa.risk_contributions(R[:, :1], np.array([0.4]))
    assert one_rc[0] / one_sig == pytest.approx(1.0)
    assert pa.risk_contributions(np.zeros((100, 2)), np.array([0.5, 0.5])) == (None, None)


def test_alignment_uses_common_dates_only_and_never_fills():
    us = {"t": None}
    a = [{"t": d, "c": c} for d, c in (("2025-01-02", 10), ("2025-01-03", 11), ("2025-01-06", 12), ("2025-01-07", 13))]
    b = [{"t": d, "c": c} for d, c in (("2025-01-02", 100), ("2025-01-06", 90), ("2025-01-07", 99), ("2025-01-08", 98))]
    dates, P = pa.align({"A": a, "B": b}, ["A", "B"])
    assert dates == ["2025-01-02", "2025-01-06", "2025-01-07"] and us
    R = pa.simple_returns(P)
    assert R[0, 0] == pytest.approx(12 / 10 - 1) and R[0, 1] == pytest.approx(90 / 100 - 1)   # same 2-day span for both


# ================================================================================================= snapshot & allocation
def test_exact_cost_basis_unrealized_pnl_and_day_change(env):
    env["setup"]({"AAPL": 10, "MSFT": 5}, 1000.0, {"AAPL": (150.0, 148.0, "USD"), "MSFT": (300.0, 303.0, "USD")},
                 avg={"AAPL": 120.0, "MSFT": 310.0})
    out = run(env)
    h = {r["symbol"]: r for r in out["holdings"]}
    assert h["AAPL"]["cost_basis"] == 1200.0 and h["AAPL"]["market_value"] == 1500.0 and h["AAPL"]["unrealized_pnl"] == 300.0
    assert h["AAPL"]["unrealized_pct"] == pytest.approx(25.0) and h["AAPL"]["day_change"] == 20.0
    assert h["MSFT"]["unrealized_pnl"] == -50.0 and h["MSFT"]["day_change"] == -15.0
    t = out["totals"]
    assert (t["cash"], t["invested_value"], t["equity"], t["cost_basis"], t["unrealized_pnl"]) == (1000.0, 3000.0, 4000.0, 2750.0, 250.0)
    assert t["day_change"] == 5.0 and t["day_change_pct"] == pytest.approx(5 / 3995 * 100, abs=1e-3)
    assert t["currency"] == "USD" and t["quote_freshness"] == ["delayed"]


def test_allocation_concentration_and_warnings(env):
    q = {"AAPL": (100.0, 100.0, "USD"), "MSFT": (100.0, 100.0, "USD"), "NVDA": (100.0, 100.0, "USD"), "AMZN": (100.0, 100.0, "USD")}
    env["setup"]({"AAPL": 50, "MSFT": 20, "NVDA": 20, "AMZN": 10}, 0.0, q)
    a = run(env)["allocation"]
    w = np.array([0.5, 0.2, 0.2, 0.1])
    c = a["concentration"]
    assert c["largest_symbol"] == "AAPL" and c["largest_pct"] == 50.0 and c["top3_pct"] == 90.0 and c["top5_pct"] == 100.0
    assert c["hhi"] == pytest.approx(float((w ** 2).sum()), abs=1e-4) and c["effective_holdings"] == pytest.approx(1 / (w ** 2).sum(), abs=0.01)
    assert {x["id"] for x in a["warnings"]} == {"largest_position", "top3", "hhi"}
    assert a["sector"]["available"] is False and "not available" in a["sector"]["reason"]
    assert a["by_market"] == [{"name": "US", "value": 10000.0, "weight_pct": 100.0}]
    env["setup"]({"AAPL": 1}, 99_900.0, {"AAPL": (100.0, 100.0, "USD")})
    a = run(env)["allocation"]
    assert {x["id"] for x in a["warnings"]} == {"single_holding", "cash_high"}
    eq = run(env)["allocation"]["positions"][0]
    assert eq["weight_pct"] == pytest.approx(0.1) and eq["weight_of_invested_pct"] == 100.0


def test_mixed_currencies_and_missing_or_invalid_quotes_never_produce_partial_totals(env):
    env["setup"]({"AAPL": 10, "TCS.NS": 5}, 100.0, {"AAPL": (150.0, 149.0, "USD"), "TCS.NS": (4000.0, 3990.0, "INR")})
    out = run(env)
    assert out["totals"]["available"] is False and "more than one currency" in out["totals"]["reason"]
    assert out["totals"]["equity"] is None and out["allocation"]["available"] is False and out["risk"]["available"] is False
    assert {r["symbol"]: r["market_value"] for r in out["holdings"]} == {"AAPL": 1500.0, "TCS.NS": 20000.0}
    assert out["benchmark"]["available"] is False and "Choose a benchmark" in out["benchmark"]["reason"]
    env["setup"]({"AAPL": 10, "MSFT": 5}, 100.0, {"AAPL": (150.0, 149.0, "USD")})               # MSFT: no quote
    out = run(env)
    assert out["totals"]["available"] is False and "MSFT" in out["totals"]["reason"] and out["totals"]["equity"] is None
    assert [r["market_value"] for r in out["holdings"]] == [1500.0, None]
    env["setup"]({"AAPL": 10}, 100.0, {"AAPL": (0.0, 149.0, "USD")})                            # invalid price
    assert run(env)["totals"]["available"] is False


def test_empty_portfolio_and_zero_equity(env):
    env["setup"]({}, 5000.0, {})
    out = run(env)
    assert out["totals"]["equity"] == 5000.0 and out["totals"]["holdings_count"] == 0
    assert out["risk"]["available"] is False and "no positions" in out["risk"]["reason"]
    assert out["allocation"]["available"] and out["allocation"]["positions"] == [] and out["allocation"]["concentration"]["hhi"] is None
    env["setup"]({}, 0.0, {})
    assert run(env)["allocation"]["available"] is False


def test_no_portfolio_file_is_reported_and_not_created(env, tmp_path):
    md._service = md.MarketDataService([Quotes({})])
    out = pa.build({"benchmark": "auto", "rf": 0}, svc=md._service, now=NOW)
    assert out["available"] is False and "No paper portfolio" in out["reason"]
    assert not (tmp_path / "paper.json").exists() and not (tmp_path / "trade_log.csv").exists()


# ================================================================================================= hypothetical risk
def test_portfolio_risk_uses_todays_weights_on_aligned_returns(env):
    q = {"AAPL": (100.0, 100.0, "USD"), "MSFT": (200.0, 200.0, "USD")}
    env["setup"]({"AAPL": 30, "MSFT": 10}, 3000.0, q)                     # equity 8000: weights .375 / .25, cash .375
    out = run(env)
    r = out["risk"]
    assert r["available"] and r["window"]["observations"] == 251 and r["rf_annual_pct"] == 0.0
    a = pa.simple_returns(np.array([env_close(env, "AAPL"), env_close(env, "MSFT")]).T)
    rp = a @ np.array([0.375, 0.25])
    assert r["annualized_volatility_pct"] == pytest.approx(np.std(rp, ddof=1) * math.sqrt(252) * 100, abs=1e-3)
    assert r["portfolio_volatility_check_pct"] == pytest.approx(r["annualized_volatility_pct"], abs=1e-3)
    assert sum(hh["risk_contribution_pct"] for hh in r["holdings"]) == pytest.approx(100.0, abs=1e-2)
    corr = np.corrcoef(a, rowvar=False)
    assert r["correlation"]["matrix"][0][1] == pytest.approx(corr[0, 1], abs=1e-3)
    assert r["equity_curve"][0] == {"t": r["window"]["start"], "value": 1.0} and len(r["drawdown"]["series"]) == 252


def env_close(env, sym):
    seed = int(hashlib.sha256(sym.encode()).hexdigest()[:6], 16)
    return np.array(list(fixture_bars(252, seed=seed)["Close"]), float)


def test_short_history_and_missing_history_are_unavailable(env):
    env["frames"]["AAPL"] = frame([100 + i for i in range(40)])
    env["setup"]({"AAPL": 1}, 0.0, {"AAPL": (140.0, 139.0, "USD")})
    r = run(env)["risk"]
    assert r["available"] is False and "Only 39 daily returns" in r["reason"]
    env["errors"]["MSFT"] = "upstream exploded token=abc at C:\\Users\\x"
    env["setup"]({"MSFT": 1}, 0.0, {"MSFT": (140.0, 139.0, "USD")})
    out = run(env)
    assert out["risk"]["available"] is False and "MSFT" in out["risk"]["reason"]
    text = json.dumps(out)
    assert "token=abc" not in text and "Users" not in text


def test_different_trading_calendars_are_aligned(env):
    us_days = pd.bdate_range(end="2025-03-03", periods=150)
    in_days = [d for d in us_days if d.day != 15]                           # a different set of closed days
    env["frames"]["AAPL"] = frame(np.linspace(100, 130, len(us_days)), dates=us_days)
    env["frames"]["TCS.NS"] = frame(np.linspace(3000, 3300, len(in_days)), dates=in_days)
    env["frames"]["^GSPC"] = frame(np.linspace(5000, 5200, len(us_days)), dates=us_days)
    env["setup"]({"AAPL": 10}, 0.0, {"AAPL": (130.0, 129.0, "USD")})
    out = run(env, benchmark="^GSPC")
    assert out["benchmark"]["available"] and out["benchmark"]["window"]["observations"] == len(us_days) - 1
    assert out["benchmark"]["portfolio_return_pct"] == pytest.approx(30.0, abs=1e-6)
    assert out["benchmark"]["benchmark_return_pct"] == pytest.approx(4.0, abs=1e-6)
    assert out["benchmark"]["excess_return_pct_points"] == pytest.approx(26.0, abs=1e-6)


def test_still_forming_bar_is_excluded(env):
    env["setup"]({"AAPL": 10}, 0.0, {"AAPL": (130.0, 129.0, "USD")})
    session = datetime(2025, 3, 3, 16, 0, tzinfo=UTC)                     # 11:00 New York: 3 March still trading
    out = pa.build({"benchmark": "none", "rf": 0}, svc=env["svc"], now=session)
    assert out["risk"]["window"]["end"] == "2025-02-28"


# ================================================================================================= benchmark
def test_benchmark_choice_and_relative_statistics(env):
    env["setup"]({"TCS.NS": 5}, 0.0, {"TCS.NS": (4000.0, 3990.0, "INR")})
    out = run(env)
    assert out["benchmark_used"] == "^NSEI" and out["benchmark"]["available"] and out["benchmark"]["label"] == "NIFTY 50"
    b = out["benchmark"]
    assert b["window"]["observations"] == 251 and b["beta"] is not None and len(b["series"]) == 252 and b["caveats"]
    env["setup"]({"AAPL": 5}, 0.0, {"AAPL": (130.0, 129.0, "USD")})
    assert run(env)["benchmark_used"] == "^GSPC"
    assert run(env, benchmark="none")["benchmark"]["reason"] == "No benchmark selected."
    env["errors"]["^IXIC"] = "No data found"
    assert run(env, benchmark="^IXIC")["benchmark"]["available"] is False


# ================================================================================================= actual history
def test_reconciled_history_gives_exact_pnl_and_equity_curve(env):
    days = pd.bdate_range(end="2025-03-03", periods=100)
    closes = np.full(100, 100.0)
    closes[60:] = 110.0
    closes[80:] = 99.0
    env["frames"]["AAPL"] = frame(closes, dates=days)
    d0, d1 = days[50].date().isoformat(), days[70].date().isoformat()
    write_trades(config.TRADE_LOG_PATH, [
        ("2024-01-02T10:00:00", "MSFT", "BUY", 5, 50.0),               # before a reset: must be ignored
        ("2024-01-03T10:00:00", "MSFT", "SELL", 5, 60.0),
        (d0 + "T10:00:00", "AAPL", "BUY", 10, 100.0),
        (d1 + "T10:00:00", "AAPL", "SELL", 4, 110.0),
        (d1 + "T11:00:00", "AAPL", "BUY", 99, 1.0, "live"),            # live rows are ignored
        (d1 + "T12:00:00", "AAPL", "BUY", 1, 105.0, "paper", "BLOCKED")])
    env["setup"]({"AAPL": 6}, 9440.0, {"AAPL": (99.0, 99.0, "USD")}, avg={"AAPL": 100.0})
    out = run(env, benchmark="none")
    p = out["performance"]
    assert p["available"] and p["trades"] == 2
    # start cash = 9440 + 1000 - 440 = 10000 ; realised = (110 - 100) x 4 = 40
    assert p["start_equity"] == 10000.0 and p["realized_pnl"] == 40.0
    curve = {x["t"]: x["value"] for x in p["equity_curve"]}
    assert curve[d0] == 10000.0                                          # bought 10 @100, close 100
    assert curve[days[65].date().isoformat()] == 9000.0 + 10 * 110       # 10100
    assert curve[d1] == 9440.0 + 6 * 110                                 # sold 4 @110 at close 110 -> 10100
    assert curve[days[-1].date().isoformat()] == 9440.0 + 6 * 99         # 10034
    assert p["cumulative_return_pct"] == pytest.approx((10034 / 10000 - 1) * 100, abs=1e-6)
    assert p["total_pnl_now"] == 34.0 and p["unrealized_pnl_now"] == -6.0     # 40 realised - 6 unrealised
    months = {m["month"]: m["return_pct"] for m in p["monthly_returns"]}
    total = np.prod([1 + v / 100 for v in months.values()]) - 1
    assert total * 100 == pytest.approx(p["cumulative_return_pct"], abs=5e-3)   # monthly values are reported to 3 decimals
    assert p["drawdown"]["max_drawdown_pct"] == pytest.approx((10034 / 10100 - 1) * 100, abs=1e-3)   # reported to 3 decimals
    assert p["equity_curve"][0]["t"] == "before first trade"


@pytest.mark.parametrize("rows,state,status,msg", [
    ([], ({"AAPL": 5}, 100.0, {"AAPL": 100.0}), "no_trades", "no filled"),
    ([("2025-01-02T10:00:00", "AAPL", "BUY", 5, 100.0), ("2025-01-03T10:00:00", "AAPL", "SELL", 5, 101.0)],
     ({}, 100.0, {}), "flat", "no positions now"),
    ([("2025-01-02T10:00:00", "AAPL", "BUY", 3, 100.0)], ({"AAPL": 5}, 100.0, {"AAPL": 100.0}), "inconsistent", "do not add up"),
    ([("2025-01-02T10:00:00", "AAPL", "BUY", 5, 100.0)], ({"AAPL": 5}, 100.0, {"AAPL": 95.0}), "inconsistent", "average cost"),
    # implied start cash = 0 + 1000 - 1500 < 0: an unrecorded deposit or reset must have happened
    ([("2025-01-02T10:00:00", "AAPL", "BUY", 10, 100.0), ("2025-01-03T10:00:00", "AAPL", "SELL", 5, 300.0)],
     ({"AAPL": 5}, 0.0, {"AAPL": 100.0}), "inconsistent", "negative cash"),
    ([("not a date", "AAPL", "BUY", 5, 100.0)], ({"AAPL": 5}, 100.0, {"AAPL": 100.0}), "inconsistent", "could not be read"),
])
def test_history_is_only_used_when_it_reconciles(env, rows, state, status, msg):
    write_trades(config.TRADE_LOG_PATH, rows)
    h, cash, avg = state
    env["setup"](h, cash, {s: (100.0, 100.0, "USD") for s in h}, avg=avg)
    p = run(env, benchmark="none")["performance"]
    assert p["available"] is False and p["status"] == status and msg in p["reason"]


def test_partial_valuation_dates_are_skipped_not_filled(env):
    days = pd.bdate_range(end="2025-03-03", periods=80)
    a_days = [d for i, d in enumerate(days) if i not in (70, 71)]
    env["frames"]["AAPL"] = frame(np.linspace(100, 120, len(a_days)), dates=a_days)
    write_trades(config.TRADE_LOG_PATH, [(days[60].date().isoformat() + "T10:00:00", "AAPL", "BUY", 1, 100.0)])
    env["setup"]({"AAPL": 1}, 900.0, {"AAPL": (120.0, 119.0, "USD")}, avg={"AAPL": 100.0})
    p = run(env, benchmark="none")["performance"]
    assert p["available"] and days[70].date().isoformat() not in {x["t"] for x in p["equity_curve"]}


# ================================================================================================= API & safety
@pytest.fixture
def client(env):
    import app as webapp
    from webapp import api_v2
    api_v2._hits.clear()
    return webapp.app.test_client()


def test_api_is_read_only_and_cached(env, client):
    env["setup"]({"AAPL": 10}, 1000.0, {"AAPL": (130.0, 129.0, "USD")})
    before = open(config.PAPER_PORTFOLIO_PATH, "rb").read()
    r = client.get("/api/v2/portfolio/analytics")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    j = r.get_json()
    assert j["available"] and j["read_only"] and j["from_cache"] is False and j["benchmark_used"] == "^GSPC"
    calls = len(env["calls"])
    assert client.get("/api/v2/portfolio/analytics").get_json()["from_cache"] is True and len(env["calls"]) == calls
    assert open(config.PAPER_PORTFOLIO_PATH, "rb").read() == before
    assert not os.path.exists(config.TRADE_LOG_PATH)
    os.utime(config.PAPER_PORTFOLIO_PATH, ns=(1, 1))                                  # any portfolio change invalidates
    assert client.get("/api/v2/portfolio/analytics").get_json()["from_cache"] is False


@pytest.mark.parametrize("qs", ["benchmark=EVIL", "rf=abc", "rf=25", "rf=-1", "rf=nan", "foo=1", "benchmark=" + "x" * 300])
def test_api_rejects_invalid_parameters(env, client, qs):
    env["setup"]({}, 10.0, {})
    r = client.get("/api/v2/portfolio/analytics?" + qs)
    assert r.status_code == 400 and r.get_json()["error"] == "invalid_input"
    assert env["calls"] == []


def test_api_is_rate_limited_and_get_only(env, client, monkeypatch):
    env["setup"]({}, 10.0, {})
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 2)
    codes = [client.get(f"/api/v2/portfolio/analytics?rf={i}").status_code for i in range(3)]
    assert codes == [200, 200, 429]
    from webapp.app import app
    rule = next(r for r in app.url_map.iter_rules() if str(r) == "/api/v2/portfolio/analytics")
    assert rule.methods - {"HEAD", "OPTIONS"} == {"GET"}
    assert client.post("/api/v2/portfolio/analytics").status_code in (403, 405)


def test_analytics_code_cannot_trade_or_mutate():
    src = inspect.getsource(pa)
    for word in ("place_order", "PaperBroker(", "trade_executor", "order_ledger", "log_trade", "_atomic_write", "reset(",
                 "open(config.PAPER_PORTFOLIO_PATH, \"w", "ai_integrations", "requests."):
        assert word not in src, word


def test_holdings_beyond_the_limit_are_reported_and_downloads_are_bounded(env, monkeypatch):
    monkeypatch.setattr(pa, "MAX_HOLDINGS", 3)
    syms = ["AAPL", "MSFT", "NVDA", "AMZN", "META"]
    env["setup"]({s: 1 for s in syms}, 0.0, {s: (100.0, 100.0, "USD") for s in syms}, avg={s: 10.0 * (i + 1) for i, s in enumerate(syms)})
    out = run(env, benchmark="^GSPC")
    assert len(out["holdings"]) == 3 and out["not_analysed"] == ["MSFT", "AAPL"]
    assert out["totals"]["available"] is False and "analysis limit" in out["totals"]["reason"]
    assert len(env["calls"]) <= 4 and out["data"]["downloads"] <= 4


def test_closed_reconciled_tickers_do_not_evict_active_holdings(env, monkeypatch):
    monkeypatch.setattr(pa, "MAX_HOLDINGS", 3)
    days = pd.bdate_range(end="2025-03-03", periods=100)
    held = ["MSFT", "NVDA", "TSLA"]
    for s in held + ["AAPL"]:
        env["frames"][s] = frame(np.linspace(100, 120, len(days)), dates=days)
    write_trades(config.TRADE_LOG_PATH, [
        (days[10].date().isoformat() + "T10:00:00", "MSFT", "BUY", 5, 100.0),
        (days[11].date().isoformat() + "T10:00:00", "AAPL", "BUY", 5, 100.0),
        (days[12].date().isoformat() + "T10:00:00", "AAPL", "SELL", 5, 105.0),
        (days[13].date().isoformat() + "T10:00:00", "NVDA", "BUY", 5, 100.0),
        (days[14].date().isoformat() + "T10:00:00", "TSLA", "BUY", 5, 100.0),
    ])
    env["setup"]({s: 5 for s in held}, 5025.0, {s: (120.0, 119.0, "USD") for s in held}, avg={s: 100.0 for s in held})
    out = run(env, benchmark="none")
    assert out["risk"]["available"] is True and len(out["risk"]["holdings"]) == 3
    assert out["performance"]["available"] is False and "AAPL" in out["performance"]["reason"]
    assert out["data"]["downloads"] <= 3
