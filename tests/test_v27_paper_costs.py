"""Paper orders pay a trading cost and say which price they used and whether the market was closed."""
import csv
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
import market_data
import portfolio_analytics
import webapp.app as webapp_app
from tests.test_v24_p2_remediation import _buy_ensemble, _sell_ensemble, _setup_paper
from trading import trade_log
from trading.brokers.paper_broker import PaperBroker
from trading.trade_executor import execute_trade_decision

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def ten_basis_points(monkeypatch, tmp_path):
    _setup_paper(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "PAPER_TRANSACTION_COST_PCT", 0.1)


def _quotes(monkeypatch, price=100.0, session="regular", source_ts=None):
    class Svc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(
                provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=price, currency="USD", freshness="delayed",
                data_type="delayed", delay_seconds=900.0, session=session, timezone="America/New_York",
                source_ts=source_ts or datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(market_data, "_service", Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: Svc())


def _order(side="BUY", qty=5):
    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    return c.post("/api/v2/paper/order", json={"symbol": "MSFT", "side": side, "quantity": qty, "confirm": True},
                  headers={"X-CSRF-Token": tok}).get_json()


def _rows():
    return trade_log.read_all_trades()


# ------------------------------------------------------------------------------------------------------------- the cost
def test_buying_and_selling_both_pay_the_cost():
    b = PaperBroker()
    r = b.place_order("MSFT", "BUY", 5, price=100.0)
    assert b.get_available_capital() == pytest.approx(100000 - 500.50, abs=1e-9)
    assert r["fee"] == pytest.approx(0.50) and "cost 0.50" in r["message"]
    r = b.place_order("MSFT", "SELL", 5, price=100.0)
    assert b.get_available_capital() == pytest.approx(100000 - 1.00, abs=1e-9) and r["fee"] == pytest.approx(0.50)


def test_average_price_stays_the_market_price():
    b = PaperBroker()
    b.place_order("MSFT", "BUY", 5, price=100.0)
    assert b.get_avg_entry_price("MSFT") == 100.0


def test_order_is_refused_when_only_the_cost_does_not_fit():
    PaperBroker.reset(500.0)
    b = PaperBroker()
    r = b.place_order("MSFT", "BUY", 5, price=100.0)
    assert r["status"] == "REJECTED" and "500.50" in r["message"]
    assert b.get_available_capital() == 500.0 and b.get_position("MSFT") == 0


def test_automatic_size_leaves_room_for_the_cost(monkeypatch):
    monkeypatch.setattr(config, "MAX_POSITION_PCT", 1.0)
    PaperBroker.reset(500.0)
    _quotes(monkeypatch)
    out = execute_trade_decision("MSFT", _buy_ensemble(100.0), auto_confirm=True, verbose=False)
    assert out["executed"] is True and out["quantity"] == 4


def test_two_orders_at_once_are_both_charged():
    gate = threading.Barrier(2)

    def buy():
        b = PaperBroker()
        gate.wait(10)
        b.place_order("MSFT", "BUY", 5, price=100.0)
    ts = [threading.Thread(target=buy) for _ in range(2)]
    [t.start() for t in ts]; [t.join(30) for t in ts]
    b = PaperBroker()
    assert b.get_position("MSFT") == 10 and b.get_available_capital() == pytest.approx(100000 - 1001.0, abs=1e-9)


@pytest.mark.parametrize("bad", ["-1", "100", "nan"])
def test_an_impossible_cost_stops_startup(bad):
    r = subprocess.run([sys.executable, "-c", "import config"], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "PAPER_TRANSACTION_COST_PCT": bad})
    assert r.returncode != 0 and "PAPER_TRANSACTION_COST_PCT must be" in r.stderr


# ------------------------------------------------------------------------------------------------- history and old files
def test_performance_is_rebuilt_with_the_costs(monkeypatch):
    _quotes(monkeypatch)
    _order(qty=10); _order("SELL", 4)
    state, _ = portfolio_analytics.read_paper_state()
    rec = portfolio_analytics.reconcile(state, _rows())
    assert rec["status"] == "reconciled" and rec["start_cash"] == pytest.approx(100000.0, abs=1e-6)
    assert rec["costs_paid"] == pytest.approx(1.40) and rec["realized_pnl"] == pytest.approx(-1.40)
    days = [(datetime.now().date() + timedelta(days=i)).isoformat() for i in range(3)]
    perf = portfolio_analytics.actual_performance(
        rec, {"MSFT": [{"t": d, "c": 100.0} for d in days]}, {"available": False, "equity": None}, 0.0)
    assert perf["equity_curve"][-1]["value"] == pytest.approx(99998.60) and perf["costs_paid"] == pytest.approx(1.40)


def test_old_portfolio_and_log_load_with_no_cost(monkeypatch, tmp_path):
    _setup_paper(monkeypatch, tmp_path, {"cash": 99000.0, "holdings": {"MSFT": 3}, "avg_price": {"MSFT": 333.33333}})
    trade_log.log_trade("MSFT", "BUY", "paper", "paper", 0, 333.33333, 0, quantity=3, order_value=999.99999, status="FILLED")
    state, _ = portfolio_analytics.read_paper_state()
    rec = portfolio_analytics.reconcile(state, _rows())
    assert rec["status"] == "reconciled" and rec["costs_paid"] == 0


def test_files_keep_the_format_an_older_version_reads(monkeypatch):
    _quotes(monkeypatch)
    _order()
    assert set(json.loads(Path(config.PAPER_PORTFOLIO_PATH).read_text())) == {"cash", "holdings", "avg_price"}
    with open(config.TRADE_LOG_PATH, newline="") as f:
        head, row = list(csv.reader(f))
    assert head == ["timestamp", "ticker", "action", "mode", "broker", "predicted_pct_change", "current_price",
                    "predicted_price", "quantity", "order_value", "status", "broker_order_id", "message"]
    assert row[9] == "500.50"


# --------------------------------------------------------------------------------------------------- price and market
def test_an_order_while_the_market_is_closed_says_so(monkeypatch):
    _quotes(monkeypatch, session="closed", source_ts=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    out = _order()
    assert out["result"]["status"] == "FILLED" and out["price_used"] == 100.0 and out["market"] == "closed"
    for text in (out["result"]["message"], _rows()[-1]["message"]):
        assert "market is closed" in text and "next open" in text


def test_an_order_while_the_market_is_open_says_so(monkeypatch):
    now = datetime(2026, 12, 23, 16, 0, tzinfo=timezone.utc)
    q = market_data.Quote(provider="stub", symbol="MSFT", exchange="US/UNSPECIFIED", price=100.0, session="regular",
                          timezone="America/New_York", source_ts="2026-12-23T15:45:00+00:00")
    state, text = market_data.fill_basis(q, now=now)
    assert state == "open" and "closed" not in text and "23 Dec 2026, 10:45" in text


def test_a_holiday_counts_as_closed_even_if_the_clock_says_open():
    """Exchange holidays are not in the calendar, but the last price is then from an earlier day."""
    q = market_data.Quote(provider="stub", symbol="MSFT", exchange="US/UNSPECIFIED", price=100.0, session="regular",
                          timezone="America/New_York", source_ts="2026-12-24T18:00:00+00:00")
    assert market_data.fill_basis(q, now=datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc))[0] == "closed"


def test_unknown_market_hours_are_not_guessed():
    q = market_data.Quote(provider="stub", symbol="MSFT", exchange="X", price=100.0, session=None,
                          source_ts=datetime.now(timezone.utc).isoformat())
    state, text = market_data.fill_basis(q)
    assert state == "unknown" and "not known" in text


def test_command_line_orders_say_the_same(monkeypatch):
    _quotes(monkeypatch, session="closed")
    out = execute_trade_decision("MSFT", _buy_ensemble(100.0), auto_confirm=True, verbose=False, quantity_override=5)
    assert "market is closed" in out["reason"] and _rows()[-1]["order_value"] == "500.50"
    monkeypatch.setattr("market_session.get_exchange_session", lambda *a, **k: "closed")
    out = execute_trade_decision("MSFT", _sell_ensemble(100.0), auto_confirm=True, verbose=False)
    assert "price saved with the forecast" in out["reason"] and "market is closed" in out["reason"]
    assert _rows()[-1]["order_value"] == "499.50"


def test_command_line_sell_on_holiday_counts_as_closed(monkeypatch, tmp_path):
    """On a weekday exchange holiday during regular hours, a cached earlier-day quote marks the market closed without hitting the network."""
    monkeypatch.setattr("market_session.get_exchange_session", lambda *a, **k: "regular")
    inst = market_data.resolve_instrument("MSFT")
    key = f"q|{inst.key}|"

    class _CacheOnlySvc:
        def __init__(self, cached_q=None):
            self.quote_cache = {key: (cached_q, 0.0, 60.0)} if cached_q is not None else {}

        def get_quote(self, sym, force=False):
            raise AssertionError("paper SELL must not call get_quote() / network")

    # 1. Cached earlier-day quote (>24h old in every timezone) -> closed note appended.
    _setup_paper(monkeypatch, tmp_path, {"cash": 100000.0, "holdings": {"MSFT": 5}, "avg_price": {"MSFT": 100.0}})
    old_q = market_data.Quote(
        provider="stub", symbol="MSFT", exchange="US/UNSPECIFIED", price=100.0, currency="USD", freshness="delayed",
        data_type="delayed", delay_seconds=900.0, session="regular", timezone="America/New_York",
        source_ts=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
    )
    monkeypatch.setattr(market_data, "_service", _CacheOnlySvc(old_q))
    out = execute_trade_decision("MSFT", _sell_ensemble(100.0), auto_confirm=True, verbose=False)
    assert out["executed"] is True
    assert "price saved with the forecast" in out["reason"] and "market is closed" in out["reason"]
    assert "market is closed" in _rows()[-1]["message"]

    # 2. Cached same-day regular-session quote -> no closed note.
    _setup_paper(monkeypatch, tmp_path, {"cash": 100000.0, "holdings": {"MSFT": 5}, "avg_price": {"MSFT": 100.0}})
    fresh_q = market_data.Quote(
        provider="stub", symbol="MSFT", exchange="US/UNSPECIFIED", price=100.0, currency="USD", freshness="delayed",
        data_type="delayed", delay_seconds=900.0, session="regular", timezone="America/New_York",
        source_ts=datetime.now(timezone.utc).isoformat(),
    )
    monkeypatch.setattr(market_data, "_service", _CacheOnlySvc(fresh_q))
    out = execute_trade_decision("MSFT", _sell_ensemble(100.0), auto_confirm=True, verbose=False)
    assert out["executed"] is True
    assert "price saved with the forecast" in out["reason"] and "market is closed" not in out["reason"]

    # 3. Cache miss -> never calls get_quote() and still executes the paper SELL cleanly.
    _setup_paper(monkeypatch, tmp_path, {"cash": 100000.0, "holdings": {"MSFT": 5}, "avg_price": {"MSFT": 100.0}})
    monkeypatch.setattr(market_data, "_service", _CacheOnlySvc(None))
    out = execute_trade_decision("MSFT", _sell_ensemble(100.0), auto_confirm=True, verbose=False)
    assert out["executed"] is True
    assert "price saved with the forecast" in out["reason"] and "market is closed" not in out["reason"]


def test_the_page_shows_the_cost_before_ordering():
    c = webapp_app.app.test_client()
    assert c.get("/api/v2/portfolio").get_json()["cost_pct"] == 0.1
    for p in ("webapp/static/ws.js", "public/static/ws.js"):
        js = (ROOT / p).read_text(encoding="utf-8")
        assert "p.cost_pct" in js and "costs_paid" in js


def test_an_error_in_the_market_note_never_follows_a_fill(monkeypatch):
    """A 500 after the fill would invite the user to order twice."""
    _quotes(monkeypatch)
    monkeypatch.setattr(market_data, "fill_basis", lambda q: 1 / 0)
    _order()
    assert PaperBroker().get_position("MSFT") == 0
