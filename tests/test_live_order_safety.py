"""Live-order safety: idempotent admission, confirmation lifecycle, ambiguous broker outcomes, recovery.

Every test runs offline against MOCK brokers and temp state:
  * ``no_network`` fails the test on any outbound connection attempt;
  * ``trading.trade_executor._get_broker`` is replaced, so no real broker class is ever constructed (no token
    fetch, no order endpoint). The Upstox/Groww classification tests build the broker without ``__init__``
    and replace ``requests.post`` in that module;
  * the trade log, paper portfolio and live-order ledger all live in ``tmp_path``.

New-API imports are inside the tests on purpose: run against the pre-sprint code, the behavioural tests
(web confirmation flow, executor retries) still execute and show the original defects.
"""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import config  # noqa: E402
from tests.offline_market import no_network  # noqa: E402,F401  (fixture used by name)
from trading import trade_log  # noqa: E402
from trading.brokers.base_broker import BaseBroker  # noqa: E402

PHRASE = "CONFIRM LIVE TRADE"
SECRET = "s" * 40
TIMEOUT_MSG = ("Upstox order request failed (network error, order may or may not have gone through -- "
               "check your Upstox account): ReadTimeout")


def _ensemble(price=100.0, predicted=110.0):
    return {"final_predicted_price": predicted, "current_price": price,
            "predicted_pct_change": (predicted - price) / price * 100.0,
            "component_predictions": {"linear_regression": predicted, "lstm": predicted},
            "weights_used": {"linear_regression": 0.5, "lstm": 0.5, "llm_panel": 0.0}}


OPEN = {"status": "OPEN", "broker_order_id": "B-1", "message": "[LIVE - MOCK] submitted.", "submission": "accepted"}


class MockBroker(BaseBroker):
    """Scripted live broker. ``script`` items: a result dict, an Exception instance, or a callable(call_no)."""
    broker_name = "upstox"

    def __init__(self, script=None, capital=1_000_000.0, position=0.0, hold_first_call=False):
        self.script = list(script or [])
        self.capital, self.position = capital, position
        self.calls = []
        self._lock = threading.Lock()
        self.entered, self.release = threading.Event(), threading.Event()
        self.hold_first_call = hold_first_call

    def get_available_capital(self):
        return self.capital

    def get_position(self, ticker):
        return self.position

    def place_order(self, ticker, action, quantity, price=None):
        with self._lock:
            n = len(self.calls)
            self.calls.append((ticker, action, int(quantity)))
            item = self.script[n] if n < len(self.script) else dict(OPEN, broker_order_id=f"B-{n + 1}")
        if n == 0 and self.hold_first_call:
            self.entered.set()
            assert self.release.wait(20), "test never released the broker"
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(n)
        return dict(item)


@pytest.fixture
def live(tmp_path, monkeypatch, no_network):
    """Live mode enabled against a mock broker; every state file in tmp_path."""
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "portfolio.json"))
    monkeypatch.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", True)
    monkeypatch.setattr(config, "WEBAPP_LIVE_TRADING_TOKEN", SECRET)
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 50)
    monkeypatch.setattr(config, "DUPLICATE_ORDER_WINDOW_SECONDS", 60)
    monkeypatch.setattr(config, "MAX_ORDER_VALUE", 1e9)
    monkeypatch.setattr(config, "MAX_POSITION_PCT", 1.0)
    import market_data

    class _LiveFixtureQuoteSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(
                provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=100.0,
                currency="USD", freshness="delayed", data_type="delayed", delay_seconds=900.0,
                source_ts=datetime.now(timezone.utc).isoformat(),
            )

    monkeypatch.setattr(market_data, "_service", _LiveFixtureQuoteSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _LiveFixtureQuoteSvc())
    from trading import trade_executor
    from trading.brokers.paper_broker import PaperBroker
    box = {"broker": MockBroker()}
    monkeypatch.setattr(trade_executor, "_get_broker",
                        lambda mode, name: box["broker"] if mode == "live" else PaperBroker())

    class Env:
        path = tmp_path
        ledger_path = str(tmp_path / "ledger.json")

        @staticmethod
        def use(broker):
            box["broker"] = broker
            return broker

        @staticmethod
        def run(ticker="AAA", key=None, qty=5, price=100.0, predicted=110.0, **kw):
            args = dict(ticker=ticker, final_ensemble=_ensemble(price, predicted), mode="live", broker_name="upstox",
                        quantity_override=qty, auto_confirm=True, verbose=False)
            if key is not None:
                args["idempotency_key"] = key
            args.update(kw)
            return trade_executor.execute_trade_decision(**args)

        @staticmethod
        def rows():
            return trade_log.read_all_trades()

    return Env


def _key(n=0):
    return f"test-key-{n:04d}-abcdefghijkl"


def _run_threads(n, fn, timeout=30):
    barrier = threading.Barrier(n)
    out, errs = [None] * n, []

    def work(i):
        try:
            barrier.wait(10)
            out[i] = fn(i)
        except BaseException as e:  # noqa: BLE001  (reported below)
            errs.append(e)
    ts = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout)
    assert not any(t.is_alive() for t in ts), "threads did not finish (deadlock?)"
    assert not errs, errs
    return out


# =====================================================================================================
# 1. Idempotency (executor level)
# =====================================================================================================
def test_identical_retry_with_the_same_key_replays_the_first_result_without_a_second_submission(live):
    b = live.use(MockBroker())
    first = live.run(key=_key(1))
    second = live.run(key=_key(1))
    assert len(b.calls) == 1
    assert first["executed"] is True and first["order_state"] == "ACKNOWLEDGED"
    assert second["executed"] is True and second["replayed"] is True
    assert second["broker_result"]["broker_order_id"] == first["broker_result"]["broker_order_id"] == "B-1"


def test_concurrent_requests_with_the_same_key_submit_once(live):
    b = live.use(MockBroker(hold_first_call=True))
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("a", live.run(key=_key(2))), daemon=True)
    t.start()
    assert b.entered.wait(10)
    second = live.run(key=_key(2))                         # arrives while the first is at the broker
    b.release.set()
    t.join(20)
    assert len(b.calls) == 1
    assert second["executed"] is False and second["order_state"] == "PENDING"
    assert "in progress" in second["reason"].lower()
    assert res["a"]["executed"] is True


def test_many_threads_with_the_same_key_submit_exactly_once(live):
    b = live.use(MockBroker())
    outs = _run_threads(8, lambda i: live.run(key=_key(3)))
    assert len(b.calls) == 1
    assert sum(1 for o in outs if o["executed"] and not o.get("replayed")) == 1
    assert all(o["order_state"] in ("ACKNOWLEDGED", "PENDING") for o in outs)


def test_reusing_a_key_for_a_different_order_is_refused(live):
    b = live.use(MockBroker())
    assert live.run(key=_key(4), qty=5)["executed"] is True
    other = live.run(key=_key(4), qty=6)
    assert other["executed"] is False
    assert "different order" in other["reason"].lower()
    assert len(b.calls) == 1
    other_ticker = live.run(key=_key(4), ticker="BBB", qty=5)
    assert other_ticker["executed"] is False and len(b.calls) == 1


def test_an_expired_key_is_refused_not_replayed_or_resubmitted(live, monkeypatch):
    from trading import order_ledger
    b = live.use(MockBroker())
    now = [1_000_000.0]
    monkeypatch.setattr(order_ledger, "_clock", lambda: now[0])
    assert live.run(key=_key(5))["executed"] is True
    now[0] += config.LIVE_IDEMPOTENCY_KEY_TTL_SECONDS + 1
    late = live.run(key=_key(5))
    assert late["executed"] is False and "expired" in late["reason"].lower()
    assert len(b.calls) == 1


@pytest.mark.parametrize("bad", ["short", "has space in it 123456", "x" * 129, "semi;colon-0123456789", "ünïcode-0123456789"])
def test_an_invalid_key_is_refused_before_any_broker_contact(live, bad):
    b = live.use(MockBroker())
    out = live.run(key=bad)
    assert out["executed"] is False and "idempotency key" in out["reason"].lower()
    assert b.calls == []
    assert not os.path.exists(live.ledger_path)


def test_completed_rejected_order_retry_replays_the_rejection_and_a_new_key_may_retry(live):
    b = live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": "insufficient margin",
                              "submission": "rejected"}]))
    first = live.run(key=_key(6))
    assert first["executed"] is False and first["order_state"] == "REJECTED"
    again = live.run(key=_key(6))
    assert again["replayed"] is True and again["order_state"] == "REJECTED" and len(b.calls) == 1
    fresh = live.run(key=_key(7))                          # a definite rejection is safe to retry deliberately
    assert fresh["executed"] is True and len(b.calls) == 2


def test_pending_order_retry_reports_in_progress_then_unknown_once_stale(live, monkeypatch):
    from trading import order_ledger
    now = [2_000_000.0]
    monkeypatch.setattr(order_ledger, "_clock", lambda: now[0])
    intent = dict(mode="live", broker="upstox", ticker="AAA", action="BUY", quantity=5, reference_price=100.0)
    assert order_ledger.admit(_key(8), intent).admitted          # reserved; the process "dies" before the outcome
    b = live.use(MockBroker())
    out = live.run(key=_key(8))
    assert out["executed"] is False and out["order_state"] == "PENDING"
    now[0] += config.LIVE_PENDING_STALE_SECONDS + 1
    out = live.run(key=_key(8))
    assert out["executed"] is False and out["order_state"] == "UNKNOWN" and out["outcome_unknown"] is True
    assert b.calls == []


def test_no_key_still_blocks_an_identical_order_while_one_is_unresolved(live):
    b = live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG}]))
    first = live.run()
    assert first["order_state"] == "UNKNOWN"
    assert len(first["idempotency_key"]) >= 16                 # a key is generated when none is supplied
    retry = live.run()
    assert retry["executed"] is False and "unresolved" in retry["reason"].lower()
    assert len(b.calls) == 1


# =====================================================================================================
# 2. Broker ambiguity
# =====================================================================================================
def test_timeout_after_possible_acceptance_is_unknown_never_rejected_and_is_not_resubmitted(live):
    b = live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG}]))
    out = live.run(key=_key(10))
    assert out["executed"] is False
    assert out["order_state"] == "UNKNOWN" and out["outcome_unknown"] is True
    assert "may have been executed" in out["reason"].lower()
    rows = live.rows()
    assert rows[-1]["status"] == "UNKNOWN"
    assert trade_log.count_trades_today() == 1                 # counts against the daily cap
    retry = live.run(key=_key(11))
    assert retry["executed"] is False and len(b.calls) == 1


def test_exception_from_a_live_broker_is_treated_as_unknown(live):
    b = live.use(MockBroker([ConnectionResetError("Connection reset by peer")]))
    out = live.run(key=_key(12))
    assert out["order_state"] == "UNKNOWN" and out["executed"] is False
    assert live.rows()[-1]["status"] == "UNKNOWN"
    assert live.run(key=_key(13))["executed"] is False and len(b.calls) == 1


def test_definitely_not_sent_failure_is_not_submitted_and_may_be_retried(live):
    b = live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": "could not resolve instrument",
                              "submission": "not_sent"}]))
    out = live.run(key=_key(14))
    assert out["order_state"] == "NOT_SUBMITTED" and out["executed"] is False
    assert trade_log.count_trades_today() == 0
    assert live.run(key=_key(15))["executed"] is True and len(b.calls) == 2


def test_broker_outage_before_submission_leaves_no_reservation(live):
    class Down(MockBroker):
        def get_available_capital(self):
            raise RuntimeError("Upstox funds request failed (network error)")
    b = live.use(Down())
    out = live.run(key=_key(16))
    assert out["executed"] is False and b.calls == []
    from trading import order_ledger
    assert order_ledger.get(_key(16)) is None
    assert live.rows()[-1]["status"] == "BLOCKED"


def test_successful_acknowledgement_records_the_broker_order_id(live):
    live.use(MockBroker([dict(OPEN, broker_order_id="UPX-778")]))
    out = live.run(key=_key(17))
    from trading import order_ledger
    rec = order_ledger.get(_key(17))
    assert out["executed"] is True and rec["state"] == "ACKNOWLEDGED" and rec["broker_order_id"] == "UPX-778"
    assert live.rows()[-1]["broker_order_id"] == "UPX-778" and live.rows()[-1]["status"] == "OPEN"


def test_inconsistent_broker_is_never_asked_twice_until_the_operator_resolves(live):
    from trading import order_ledger
    b = live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG},
                             dict(OPEN, broker_order_id="LATE-OK")]))
    first = live.run(key=_key(18))
    assert first["order_state"] == "UNKNOWN"
    assert live.run(key=_key(19))["executed"] is False and len(b.calls) == 1
    order_ledger.resolve(_key(18), "REJECTED", note="checked broker order book: not present")
    third = live.run(key=_key(20))
    assert third["executed"] is True and len(b.calls) == 2


def test_duplicate_broker_acknowledgement_cannot_rewrite_a_final_state(live):
    from trading import order_ledger
    intent = dict(mode="live", broker="upstox", ticker="AAA", action="BUY", quantity=5, reference_price=100.0)
    assert order_ledger.admit(_key(21), intent).admitted
    order_ledger.record_outcome(_key(21), "ACKNOWLEDGED", broker_status="OPEN", broker_order_id="X1")
    with pytest.raises(order_ledger.InvalidTransition):
        order_ledger.record_outcome(_key(21), "REJECTED", broker_status="REJECTED")
    with pytest.raises(order_ledger.InvalidTransition):
        order_ledger.record_outcome(_key(21), "ACKNOWLEDGED", broker_status="OPEN", broker_order_id="X2")
    rec = order_ledger.get(_key(21))
    assert rec["state"] == "ACKNOWLEDGED" and rec["broker_order_id"] == "X1"


def test_reconciliation_of_an_unresolved_order(live):
    from trading import order_ledger
    live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG}]))
    live.run(key=_key(22))
    assert [r["key"] for r in order_ledger.unresolved()] == [_key(22)]
    with pytest.raises(ValueError):
        order_ledger.resolve(_key(22), "PENDING")
    rec = order_ledger.resolve(_key(22), "ACKNOWLEDGED", broker_order_id="FOUND-1", note="seen in order book")
    assert rec["state"] == "ACKNOWLEDGED" and rec["history"][-1]["by"] == "operator"
    assert order_ledger.unresolved() == []
    with pytest.raises(order_ledger.InvalidTransition):
        order_ledger.resolve(_key(22), "REJECTED")
    dup = live.run(key=_key(23))                               # it executed: an identical order is a duplicate now
    assert dup["executed"] is False and "duplicate" in dup["reason"].lower()


def _upstox(monkeypatch):
    from trading.brokers import upstox_broker
    b = object.__new__(upstox_broker.UpstoxBroker)
    b.access_token = "test-token-not-real"
    monkeypatch.setattr(upstox_broker, "_resolve_instrument_key", lambda t, e: "NSE_EQ|TEST")
    return upstox_broker, b


class _Resp:
    def __init__(self, code, body=None, text=None):
        self.status_code, self._body = code, body
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


@pytest.mark.parametrize("exc_name,expected", [("ReadTimeout", "unknown"), ("ConnectionError", "unknown"),
                                               ("ChunkedEncodingError", "unknown"), ("ConnectTimeout", "not_sent")])
def test_upstox_network_failures_are_classified(no_network, monkeypatch, exc_name, expected):
    mod, b = _upstox(monkeypatch)
    import requests
    exc = getattr(requests.exceptions, exc_name)("boom")
    monkeypatch.setattr(mod.requests, "post", lambda *a, **k: (_ for _ in ()).throw(exc))
    r = b.place_order("RELIANCE", "BUY", 1, price=100.0)
    assert r["status"] == "ERROR" and r["submission"] == expected


@pytest.mark.parametrize("code,body,expected", [
    (400, {"status": "error", "errors": [{"message": "bad qty"}]}, "rejected"),
    (401, {"status": "error"}, "rejected"),
    (429, {"status": "error"}, "rejected"),
    (408, None, "unknown"),
    (500, None, "unknown"),
    (503, None, "unknown"),
    (200, None, "unknown"),                                  # 200 but unparseable: lost acknowledgement
    (200, {"status": "success", "data": {"order_ids": ["U-9"]}}, "accepted"),
])
def test_upstox_http_outcomes_are_classified(no_network, monkeypatch, code, body, expected):
    mod, b = _upstox(monkeypatch)
    monkeypatch.setattr(mod.requests, "post", lambda *a, **k: _Resp(code, body, text="<html>" if body is None else None))
    r = b.place_order("RELIANCE", "BUY", 1, price=100.0)
    assert r["submission"] == expected
    if expected == "accepted":
        assert r["status"] == "OPEN" and r["broker_order_id"] == "U-9"
    else:
        assert r["status"] == "ERROR"


def test_upstox_unknown_action_is_not_sent(no_network, monkeypatch):
    mod, b = _upstox(monkeypatch)
    monkeypatch.setattr(mod.requests, "post", lambda *a, **k: pytest.fail("must not reach the network"))
    r = b.place_order("RELIANCE", "SIDEWAYS", 1)
    assert r["status"] == "REJECTED" and r["submission"] == "not_sent"


@pytest.mark.parametrize("order_status,status", [("ACKED", "OPEN"), ("NEW", "OPEN"), ("OPEN", "OPEN"),
                                                 ("EXECUTED", "FILLED"), ("COMPLETED", "FILLED"),
                                                 ("REJECTED", "REJECTED"), ("FAILED", "REJECTED"),
                                                 ("CANCELLED", "REJECTED")])
def test_groww_order_statuses_are_normalised_to_the_broker_contract(no_network, monkeypatch, order_status, status):
    from trading.brokers import groww_broker
    b = object.__new__(groww_broker.GrowwBroker)
    b.access_token = "test-token-not-real"
    body = {"status": "SUCCESS", "payload": {"groww_order_id": "G-1", "order_status": order_status}}
    monkeypatch.setattr(groww_broker.requests, "post", lambda *a, **k: _Resp(200, body))
    r = b.place_order("RELIANCE", "BUY", 1, price=100.0)
    assert r["status"] == status
    assert r["submission"] == ("rejected" if status == "REJECTED" else "accepted")
    assert order_status in r["message"]


def test_groww_explicit_failure_body_is_a_rejection(no_network, monkeypatch):
    from trading.brokers import groww_broker
    b = object.__new__(groww_broker.GrowwBroker)
    b.access_token = "test-token-not-real"
    monkeypatch.setattr(groww_broker.requests, "post",
                        lambda *a, **k: _Resp(200, {"status": "FAILURE", "error": {"code": "GA001"}}))
    r = b.place_order("RELIANCE", "BUY", 1, price=100.0)
    assert r["status"] == "ERROR" and r["submission"] == "rejected"


@pytest.mark.parametrize("body,expected_sub", [
    ({"status": "error", "errors": [{"message": "Insufficient funds"}]}, "rejected"),
    ({"status": "success", "data": {}}, "unknown"),
    ({"status": "success", "data": {"order_ids": []}}, "unknown"),
    ({}, "unknown"),
])
def test_upstox_ambiguous_or_error_200_responses_are_never_accepted(no_network, monkeypatch, body, expected_sub):
    mod, b = _upstox(monkeypatch)
    monkeypatch.setattr(mod.requests, "post", lambda *a, **k: _Resp(200, body))
    r = b.place_order("RELIANCE", "BUY", 1, price=100.0)
    assert r["status"] == "ERROR" and r["submission"] == expected_sub


@pytest.mark.parametrize("body", [{}, {"status": "PENDING_GW"}, {"status": "SUCCESS", "payload": ["bad"]}])
def test_groww_ambiguous_200_responses_classify_as_unknown_not_rejected(no_network, monkeypatch, body):
    from trading.brokers import groww_broker
    b = object.__new__(groww_broker.GrowwBroker)
    b.access_token = "test-token-not-real"
    monkeypatch.setattr(groww_broker.requests, "post", lambda *a, **k: _Resp(200, body))
    r = b.place_order("RELIANCE", "BUY", 1, price=100.0)
    assert r["status"] == "ERROR" and r["submission"] == "unknown"


# =====================================================================================================
# 3. Execution concurrency
# =====================================================================================================
def test_concurrent_identical_orders_without_keys_reach_the_broker_once(live):
    b = live.use(MockBroker(hold_first_call=True))
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("a", live.run()), daemon=True)
    t.start()
    assert b.entered.wait(10)
    second = live.run()
    b.release.set()
    t.join(20)
    assert len(b.calls) == 1, b.calls
    assert second["executed"] is False
    assert res["a"]["executed"] is True


def test_many_concurrent_identical_orders_reach_the_broker_once(live):
    b = live.use(MockBroker())
    outs = _run_threads(8, lambda i: live.run(key=_key(100 + i)))
    assert len(b.calls) == 1
    assert sum(o["executed"] for o in outs) == 1


def test_different_orders_submitted_concurrently_all_go_through(live):
    b = live.use(MockBroker())
    outs = _run_threads(8, lambda i: live.run(ticker=f"T{i}", key=_key(200 + i)))
    assert all(o["executed"] for o in outs)
    assert sorted(c[0] for c in b.calls) == [f"T{i}" for i in range(8)]
    from trading import order_ledger
    assert all(order_ledger.get(_key(200 + i))["state"] == "ACKNOWLEDGED" for i in range(8))


def test_live_daily_cap_holds_under_concurrent_admission(live, monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 1)
    b = live.use(MockBroker(hold_first_call=True))
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("a", live.run(ticker="AAA", key=_key(300))), daemon=True)
    t.start()
    assert b.entered.wait(10)
    second = live.run(ticker="BBB", key=_key(301))           # a different order, but the cap is 1
    b.release.set()
    t.join(20)
    assert len(b.calls) == 1
    assert second["executed"] is False and "daily trade limit" in second["reason"].lower()


def test_concurrent_outcome_recording_has_exactly_one_winner(live):
    from trading import order_ledger
    intent = dict(mode="live", broker="upstox", ticker="AAA", action="BUY", quantity=5, reference_price=100.0)
    assert order_ledger.admit(_key(400), intent).admitted
    states = ["ACKNOWLEDGED", "REJECTED", "UNKNOWN", "NOT_SUBMITTED"] * 2

    def rec(i):
        try:
            order_ledger.record_outcome(_key(400), states[i], broker_status="X")
            return states[i]
        except order_ledger.InvalidTransition:
            return None
    outs = _run_threads(8, rec)
    winners = [o for o in outs if o]
    assert len(winners) == 1
    assert order_ledger.get(_key(400))["state"] == winners[0]


def test_recovery_after_interrupted_processing_never_resubmits(live, monkeypatch):
    from trading import order_ledger
    now = [3_000_000.0]
    monkeypatch.setattr(order_ledger, "_clock", lambda: now[0])
    intent = dict(mode="live", broker="upstox", ticker="AAA", action="BUY", quantity=5, reference_price=100.0)
    assert order_ledger.admit(_key(500), intent).admitted      # crash: no outcome was ever recorded
    raw_before = open(live.ledger_path, "rb").read()
    b = live.use(MockBroker())
    assert live.run(key=_key(501))["executed"] is False          # fresh PENDING: in progress
    now[0] += config.LIVE_PENDING_STALE_SECONDS + 1
    out = live.run(key=_key(502))                                  # stale PENDING: unresolved, still blocked
    assert out["executed"] is False and "unresolved" in out["reason"].lower()
    assert b.calls == []
    assert [r["key"] for r in order_ledger.unresolved()] == [_key(500)]
    assert order_ledger.get(_key(500))["effective_state"] == "UNKNOWN"
    assert json.loads(raw_before)["orders"][_key(500)]["state"] == "PENDING"


_CHILD = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
import config
config.LIVE_ORDER_LEDGER_PATH = sys.argv[2]
from trading import order_ledger
go = sys.argv[3]
deadline = time.time() + 20
while not os.path.exists(go) and time.time() < deadline:
    time.sleep(0.005)
intent = dict(mode="live", broker="upstox", ticker="AAA", action="BUY", quantity=5, reference_price=100.0)
adm = order_ledger.admit(sys.argv[4], intent)
print("RESULT", adm.admitted, adm.code)
"""


def test_admission_is_atomic_across_processes(live, tmp_path):
    script = tmp_path / "child.py"
    script.write_text(_CHILD)
    go = tmp_path / "go"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    procs = [subprocess.Popen([sys.executable, "-I", str(script), ROOT, live.ledger_path, str(go), _key(600 + i)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
             for i in range(4)]
    time.sleep(0)  # all children are started before the go signal
    go.write_text("go")
    results = []
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        results.append([ln for ln in out.splitlines() if ln.startswith("RESULT")][0])
    assert sum("RESULT True" in r for r in results) == 1, results
    assert all(("in_progress" in r) for r in results if "RESULT False" in r), results


# =====================================================================================================
# 4. Persistence
# =====================================================================================================
def test_ledger_write_failure_at_admission_blocks_the_order_before_the_broker(live, monkeypatch):
    from trading import order_ledger
    b = live.use(MockBroker())

    def boom(path, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(order_ledger, "_atomic_write", boom)
    out = live.run(key=_key(700))
    assert out["executed"] is False and b.calls == []
    assert "not submitted" in out["reason"].lower()
    assert live.rows()[-1]["status"] == "BLOCKED"
    assert not os.path.exists(live.ledger_path)


def test_ledger_write_failure_after_the_broker_reports_the_truth_and_stays_blocking(live, monkeypatch):
    from trading import order_ledger
    b = live.use(MockBroker())
    real = order_ledger._atomic_write
    n = {"writes": 0}

    def second_write_fails(path, data):
        n["writes"] += 1
        if n["writes"] == 2:
            raise OSError(5, "I/O error")
        return real(path, data)
    monkeypatch.setattr(order_ledger, "_atomic_write", second_write_fails)
    out = live.run(key=_key(701))
    assert out["executed"] is True and out["order_state"] == "ACKNOWLEDGED"      # no false failure
    assert "ledger" in out["ledger_warning"].lower()
    assert live.rows()[-1]["status"] == "OPEN"
    monkeypatch.setattr(order_ledger, "_atomic_write", real)
    assert order_ledger.get(_key(701))["state"] == "PENDING"                   # disk still says PENDING
    assert live.run(key=_key(702))["executed"] is False and len(b.calls) == 1   # so the intent stays blocked


@pytest.mark.parametrize("content", [b"", b"{not json", b"[]", b'{"version": 1}',
                                     b'{"version": 1, "orders": {"k": {"state": "WEIRD"}}}',
                                     b'{"version": 1, "orders": {"test-key-0000-abcdefghijkl": {"state": "PENDING"}}}'])
def test_corrupt_or_incomplete_ledger_fails_closed_and_is_never_overwritten(live, content):
    with open(live.ledger_path, "wb") as f:
        f.write(content)
    b = live.use(MockBroker())
    out = live.run(key=_key(703))
    assert out["executed"] is False and b.calls == []
    assert "ledger" in out["reason"].lower()
    assert open(live.ledger_path, "rb").read() == content


def test_ledger_and_audit_log_agree_after_mixed_outcomes(live):
    from trading import order_ledger
    script = [dict(OPEN, broker_order_id="A1"),
              {"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG},
              {"status": "ERROR", "broker_order_id": "", "message": "bad", "submission": "rejected"},
              {"status": "ERROR", "broker_order_id": "", "message": "no instrument", "submission": "not_sent"},
              {"status": "FILLED", "broker_order_id": "A5", "message": "filled", "submission": "accepted"}]
    live.use(MockBroker(script))
    for i in range(5):
        live.run(ticker=f"M{i}", key=_key(800 + i))
    expected_log = {"ACKNOWLEDGED": ("OPEN", "FILLED"), "UNKNOWN": ("UNKNOWN",), "REJECTED": ("REJECTED",),
                    "NOT_SUBMITTED": ("ERROR",)}
    rows = {r["ticker"]: r for r in live.rows()}
    states = []
    for i in range(5):
        rec = order_ledger.get(_key(800 + i))
        states.append(rec["state"])
        assert rows[f"M{i}"]["status"] in expected_log[rec["state"]], (rec, rows[f"M{i}"])
    assert states == ["ACKNOWLEDGED", "UNKNOWN", "REJECTED", "NOT_SUBMITTED", "ACKNOWLEDGED"]


def test_ledger_file_is_valid_json_with_explicit_history(live):
    live.use(MockBroker())
    live.run(key=_key(900))
    doc = json.load(open(live.ledger_path))
    rec = doc["orders"][_key(900)]
    assert doc["version"] == 1
    assert [h["state"] for h in rec["history"]] == ["PENDING", "ACKNOWLEDGED"]
    assert rec["intent"] == {"mode": "live", "broker": "upstox", "ticker": "AAA", "action": "BUY", "quantity": 5,
                             "reference_price": 100.0}
    assert "token" not in json.dumps(doc).lower()                 # no credentials or confirmation tokens on disk


def test_paper_mode_outcome_and_files_are_unchanged(live):
    from trading import trade_executor
    out = trade_executor.execute_trade_decision("AAA", _ensemble(), mode="paper", broker_name="paper",
                                                quantity_override=5, auto_confirm=True, verbose=False)
    assert set(out) == {"executed", "reason", "signal", "quantity", "order_value", "broker_result"}
    assert out["executed"] is True
    assert not os.path.exists(live.ledger_path)


# =====================================================================================================
# 5. Confirmation lifecycle (classic web flow /trade -> /trade/confirm -> /trade/execute)
# =====================================================================================================
@pytest.fixture
def web(live, monkeypatch):
    import app as webapp
    from trading.signal_generator import generate_signal
    # Own, empty result cache and confirmation store: earlier tests may leave future-dated cache entries,
    # which would make this test's results the "oldest" and evict them on insert.
    monkeypatch.setattr(webapp, "_RESULTS_CACHE", {})
    monkeypatch.setattr(webapp, "_LIVE_CONFIRMATIONS", {}, raising=False)
    client = webapp.app.test_client()

    class W:
        app = webapp

        @staticmethod
        def seed(c=None, ticker="AAA", price=100.0, predicted=110.0):
            c = c or client
            fe = _ensemble(price, predicted)
            rid = webapp._store_result({"created_at": time.time(), "ticker": ticker, "final_ensemble": fe,
                                        "final_signal": generate_signal(fe)})
            with c.session_transaction() as s:
                s["result_id"] = rid
                s.setdefault("csrf_token", "c" * 64)
            return rid

        @staticmethod
        def csrf(c=None):
            with (c or client).session_transaction() as s:
                return s["csrf_token"]

        @staticmethod
        def start(c=None, broker="upstox"):
            c = c or client
            r = c.post("/trade", data={"mode": "live", "broker": broker, "operator_secret": SECRET,
                                       "csrf_token": W.csrf(c)})
            assert r.status_code == 302, r.data[:300]
            with c.session_transaction() as s:
                return s["live_trade_token"]

        @staticmethod
        def execute(token, c=None, phrase=PHRASE):
            c = c or client
            return c.post("/trade/execute", data={"token": token, "confirmation_phrase": phrase,
                                                  "csrf_token": W.csrf(c)})

    W.client = client
    return W


def test_valid_confirmation_executes_the_confirmed_order_once(web, live):
    b = live.use(MockBroker())
    web.seed()
    token = web.start()
    page = web.client.get("/trade/confirm")
    assert page.status_code == 200 and b"AAA" in page.data
    r = web.execute(token)
    assert r.status_code == 200 and b"EXECUTED" in r.data
    assert b.calls == [("AAA", "BUY", b.calls[0][2])]


def test_replayed_confirmation_cookie_cannot_submit_a_second_order(web, live):
    """The cookie session still holds the token after it is 'consumed' -- a resubmission with the old cookie."""
    b = live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG}]))
    live_monkey_window = config.DUPLICATE_ORDER_WINDOW_SECONDS
    assert live_monkey_window > 0
    web.seed()
    token = web.start()
    saved = web.client.get_cookie("session").value
    first = web.execute(token)
    assert first.status_code == 200
    web.client.set_cookie("session", saved)                     # browser resubmits with the pre-response cookie
    second = web.execute(token)
    assert len(b.calls) == 1, b.calls
    assert second.status_code in (403, 409)


def test_concurrent_consumption_of_one_confirmation_submits_once(web, live):
    b = live.use(MockBroker(hold_first_call=True))
    web.seed()
    token = web.start()
    cookie = web.client.get_cookie("session").value
    twin = web.app.app.test_client()
    twin.set_cookie("session", cookie)                          # a second tab / double-click: same cookie
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("a", web.execute(token)), daemon=True)
    t.start()
    assert b.entered.wait(10)
    second = web.execute(token, c=twin)
    b.release.set()
    t.join(20)
    assert len(b.calls) == 1, b.calls
    assert second.status_code in (403, 409)
    assert res["a"].status_code == 200


def test_confirmation_is_bound_to_the_order_it_showed(web, live):
    b = live.use(MockBroker())
    web.seed(ticker="AAA")
    token = web.start()
    web.seed(ticker="BBB", price=50.0, predicted=40.0)            # a new prediction in another tab
    r = web.execute(token)
    assert r.status_code == 200
    assert [c[0] for c in b.calls] == ["AAA"], b.calls           # what was confirmed, not the newest result
    assert b.calls[0][1] == "BUY"


def test_expired_confirmation_is_refused(web, live, monkeypatch):
    b = live.use(MockBroker())
    now = [5_000_000.0]
    monkeypatch.setattr(web.app, "_live_clock", lambda: now[0], raising=False)
    web.seed()
    token = web.start()
    now[0] += getattr(config, "LIVE_CONFIRMATION_TTL_SECONDS", 300) + 1
    r = web.execute(token)
    assert r.status_code == 403 and b"expired" in r.data.lower()
    assert b.calls == []


def test_confirmation_page_refuses_an_expired_confirmation(web, live, monkeypatch):
    live.use(MockBroker())
    now = [5_000_000.0]
    monkeypatch.setattr(web.app, "_live_clock", lambda: now[0], raising=False)
    web.seed()
    web.start()
    now[0] += getattr(config, "LIVE_CONFIRMATION_TTL_SECONDS", 300) + 1
    page = web.client.get("/trade/confirm")
    assert b"Confirm Live Trade" not in page.data


def test_invalid_confirmation_is_refused(web, live):
    b = live.use(MockBroker())
    web.seed()
    web.start()
    r = web.execute("not-a-token-that-was-ever-issued")
    assert r.status_code == 403 and b.calls == []


def test_confirmation_from_another_session_is_refused(web, live):
    b = live.use(MockBroker())
    web.seed()
    token = web.start()
    other = web.app.app.test_client()
    web.seed(c=other)
    web.start(c=other)                                           # authenticated, with its own confirmation
    r = web.execute(token, c=other)                              # ...but submits the first session's token
    assert r.status_code == 403 and b.calls == []


def test_a_newer_confirmation_supersedes_the_older_one(web, live):
    b = live.use(MockBroker())
    web.seed(ticker="AAA")
    old = web.start()
    web.seed(ticker="BBB")
    new = web.start()
    assert old != new
    assert web.execute(old).status_code in (403, 409) and b.calls == []
    assert web.execute(new).status_code == 200 and [c[0] for c in b.calls] == ["BBB"]


def test_wrong_phrase_cancels_and_the_confirmation_cannot_be_used_afterwards(web, live):
    b = live.use(MockBroker())
    web.seed()
    token = web.start()
    saved = web.client.get_cookie("session").value
    r = web.execute(token, phrase="nope")
    assert r.status_code == 200 and b"did not match" in r.data.lower()
    web.client.set_cookie("session", saved)
    assert web.execute(token).status_code in (403, 409)
    assert b.calls == []


def test_unknown_outcome_page_never_says_not_executed(web, live):
    live.use(MockBroker([{"status": "ERROR", "broker_order_id": "", "message": TIMEOUT_MSG}]))
    web.seed()
    r = web.execute(web.start())
    assert r.status_code == 200
    assert b"OUTCOME UNKNOWN" in r.data and b"NOT EXECUTED" not in r.data
    assert b"may have been executed" in r.data.lower()


def test_replay_page_reports_the_recorded_outcome(web, live):
    live.use(MockBroker([dict(OPEN, broker_order_id="UPX-42")]))
    web.seed()
    token = web.start()
    saved = web.client.get_cookie("session").value
    assert web.execute(token).status_code == 200
    web.client.set_cookie("session", saved)
    r = web.execute(token)
    assert r.status_code == 409
    assert b"already used" in r.data.lower() and b"ACKNOWLEDGED" in r.data and b"UPX-42" in r.data


def test_confirmations_are_not_stored_in_the_cookie_alone(web, live):
    live.use(MockBroker())
    web.seed()
    token = web.start()
    with web.app._LIVE_CONFIRM_LOCK:
        rec = web.app._LIVE_CONFIRMATIONS[token]
    assert rec["intent"]["ticker"] == "AAA" and rec["intent"]["broker"] == "upstox"
    assert rec["state"] == "issued"
