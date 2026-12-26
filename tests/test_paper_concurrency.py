"""PaperBroker / trade-log concurrency and persistence-integrity tests (P1 reliability sprint).

Design scope: risk ids C1-C11 (concurrent PaperBroker updates, daily caps, atomic persistence, CSV lock).

Methodology
* Every test uses temp files (never the real .paper_portfolio.json / outputs/trade_log.csv) and the offline
  market-data fixtures (no network; any outbound attempt fails the test).
* Races are forced deterministically where possible: two broker instances that both loaded the same state
  reproduce the stale-snapshot interleaving with no threads at all; the daily-cap race is forced with a Barrier
  placed inside the check (threads that are serialised by a lock cannot both reach it, so the barrier times out
  and the second thread runs after the first -- the outcome, not the timing, is asserted).
* Thread tests start together on a Barrier and are joined with a bound, so a deadlock fails instead of hanging.
* Tests marked "defect reproduction" fail on the pre-sprint code (see the test report for that evidence).
"""
import csv
import json
import os
import threading

import pytest

import config
from tests.offline_market import no_network, offline_market  # noqa: F401  (fixtures used by name)
from trading import risk_manager, trade_log
from trading.brokers import paper_broker
from trading.brokers.paper_broker import PaperBroker

JOIN_TIMEOUT = 60          # seconds; generous bound, a deadlock fails the test instead of hanging the suite
CSRF = "paper-concurrency-csrf-token"


# ----------------------------------------------------------------------------------------------- fixtures
@pytest.fixture
def paths(tmp_path, monkeypatch):
    portfolio, log = tmp_path / "paper.json", tmp_path / "trade_log.csv"
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(portfolio))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(log))
    monkeypatch.setattr(config, "PAPER_STARTING_CASH", 100_000.0)
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 10_000)
    monkeypatch.setattr(config, "MAX_POSITION_PCT", 1.0)
    monkeypatch.setattr(config, "MAX_ORDER_VALUE", 1e12)
    # These tests count shares x price to find lost updates; test_v27_paper_costs.py covers the cost, also with two orders at once.
    monkeypatch.setattr(config, "PAPER_TRANSACTION_COST_PCT", 0.0)
    return portfolio, log


def disk_state(path):
    with open(path, "rb") as f:
        return json.loads(f.read())


def log_rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def run_threads(n, target):
    """Start n threads together (Barrier) and join them with a bound; re-raise the first worker error."""
    gate, errors = threading.Barrier(n), []

    def wrap(i):
        try:
            gate.wait(timeout=JOIN_TIMEOUT)
            target(i)
        except BaseException as e:            # noqa: BLE001 - surfaced below
            errors.append(e)
    threads = [threading.Thread(target=wrap, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(JOIN_TIMEOUT)
    assert not [t for t in threads if t.is_alive()], "threads did not finish: possible deadlock"
    if errors:
        raise errors[0]


@pytest.fixture
def api(paths, offline_market):
    """Flask client factory (one client per thread) + the fixture quote price used for every paper order."""
    from webapp.app import app

    def client():
        c = app.test_client()
        with c.session_transaction() as s:
            s["csrf_token"] = CSRF
        return c
    price = float(offline_market.quote_provider._raw["price"])
    return client, price


def post(c, path, body):
    return c.post(path, json=body, headers={"X-CSRF-Token": CSRF})


# ================================================================== A. portfolio updates: no lost updates
def test_two_stale_instances_do_not_lose_each_others_fills(paths):
    """Defect reproduction C1: two requests that each loaded the same state used to erase each other's fill."""
    portfolio, _ = paths
    a, b = PaperBroker(), PaperBroker()                       # both loaded cash=100000, no holdings
    assert a.place_order("AAA", "BUY", 10, price=100.0)["status"] == "FILLED"
    assert b.place_order("BBB", "BUY", 5, price=200.0)["status"] == "FILLED"
    s = disk_state(portfolio)
    assert s["holdings"] == {"AAA": 10, "BBB": 5}
    assert s["cash"] == pytest.approx(100_000 - 1_000 - 1_000)
    assert PaperBroker().get_available_capital() == pytest.approx(98_000)


def test_concurrent_buys_on_fresh_instances_conserve_cash_and_shares(paths):
    """C1 under real threads: 8 threads x 25 orders, each on a fresh instance (what every request does)."""
    portfolio, _ = paths
    PaperBroker()

    def worker(i):
        for _ in range(25):
            assert PaperBroker().place_order("AAA", "BUY", 1, price=10.0)["status"] == "FILLED"
    run_threads(8, worker)
    s = disk_state(portfolio)
    assert s["holdings"]["AAA"] == 200
    assert s["cash"] == pytest.approx(100_000 - 200 * 10.0)
    assert s["avg_price"]["AAA"] == pytest.approx(10.0)


def test_concurrent_buy_and_sell_mix_conserves_value(paths):
    """Cash + shares x price is invariant when every fill uses the same price; holdings never go negative."""
    portfolio, _ = paths
    PaperBroker().place_order("AAA", "BUY", 100, price=50.0)
    outcomes = []

    def worker(i):
        side = "BUY" if i % 2 else "SELL"
        for _ in range(20):
            outcomes.append((side, PaperBroker().place_order("AAA", side, 3, price=50.0)["status"]))
    run_threads(8, worker)
    s = disk_state(portfolio)
    held = s["holdings"].get("AAA", 0)
    assert held >= 0 and {st for _, st in outcomes} <= {"FILLED", "REJECTED"}
    assert s["cash"] + held * 50.0 == pytest.approx(100_000.0)
    fills = {side: sum(1 for sd, st in outcomes if sd == side and st == "FILLED") for side in ("BUY", "SELL")}
    assert held == 100 + 3 * fills["BUY"] - 3 * fills["SELL"]     # every reported fill is in the portfolio exactly once


def test_day_start_value_does_not_overwrite_a_concurrent_fill(paths):
    """Defect reproduction C6: recording today's start value used to rewrite a stale copy of the whole state."""
    portfolio, _ = paths
    a = PaperBroker()
    PaperBroker().place_order("AAA", "BUY", 10, price=100.0)  # another request fills
    a.get_day_start_value(current_total_value=100_000.0)
    s = disk_state(portfolio)
    assert s["holdings"] == {"AAA": 10} and s["cash"] == pytest.approx(99_000.0)
    assert s["day_start"]["value"] == 100_000.0


# ================================================================== B. order handling on one account
def test_stale_instance_cannot_overspend(paths):
    """Defect reproduction C2: both requests validated against $1,000 and both $600 buys were FILLED."""
    portfolio, _ = paths
    PaperBroker(starting_cash=1_000.0)
    a, b = PaperBroker(), PaperBroker()
    assert a.place_order("AAA", "BUY", 6, price=100.0)["status"] == "FILLED"
    r = b.place_order("AAA", "BUY", 6, price=100.0)
    assert r["status"] == "REJECTED" and "Insufficient paper cash" in r["message"]
    s = disk_state(portfolio)
    assert s["cash"] == pytest.approx(400.0) and s["holdings"] == {"AAA": 6}


def test_stale_instance_cannot_oversell(paths):
    PaperBroker().place_order("AAA", "BUY", 5, price=100.0)
    a, b = PaperBroker(), PaperBroker()
    assert a.place_order("AAA", "SELL", 5, price=100.0)["status"] == "FILLED"
    assert b.place_order("AAA", "SELL", 5, price=100.0)["status"] == "REJECTED"
    assert disk_state(paths[0])["holdings"] == {}


def _gate_daily_cap(monkeypatch, parties):
    """Make every caller of check_daily_trade_limit wait for `parties` callers. If the callers are serialised by a
    lock they cannot meet, the barrier times out and each proceeds in turn: the race is forced only where it exists."""
    real, barrier = risk_manager.check_daily_trade_limit, threading.Barrier(parties)

    def gated(*a, **k):
        try:
            barrier.wait(timeout=1.5)
        except threading.BrokenBarrierError:
            pass
        return real(*a, **k)
    monkeypatch.setattr(risk_manager, "check_daily_trade_limit", gated)


def test_api_daily_trade_cap_is_exact_under_concurrent_orders(api, paths, monkeypatch):
    """Defect reproduction C5: two concurrent orders at cap-1 both passed the daily-cap check."""
    client, price = api
    portfolio, log = paths
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 1)
    _gate_daily_cap(monkeypatch, 2)
    codes = []
    run_threads(2, lambda i: codes.append(post(client(), "/api/v2/paper/order",
                                               {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True}).status_code))
    assert sorted(codes) == [200, 422], codes
    assert disk_state(portfolio)["holdings"] == {"AAPL": 1}
    statuses = [r["status"] for r in log_rows(log)]
    assert statuses.count("FILLED") == 1 and statuses.count("BLOCKED") == 1


def test_executor_paper_daily_trade_cap_is_exact_under_concurrency(paths, offline_market, monkeypatch):
    """C5 through trade_executor (classic /trade route and CLI paper path)."""
    offline_market.quote_provider._raw["price"] = 100.0
    from trading.trade_executor import execute_trade_decision
    portfolio, log = paths
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 1)
    _gate_daily_cap(monkeypatch, 2)
    signal = {"final_predicted_price": 110.0, "current_price": 100.0, "predicted_pct_change": 10.0,
              "component_predictions": {"linear_regression": 110.0, "lstm": 110.0},
              "weights_used": {"linear_regression": 0.5, "lstm": 0.5, "llm_panel": 0.0}}
    outs = []
    run_threads(2, lambda i: outs.append(execute_trade_decision("AAA", signal, mode="paper", broker_name="paper",
                                                                quantity_override=2, auto_confirm=True, verbose=False)))
    assert sorted(o["executed"] for o in outs) == [False, True]
    assert any("Daily trade limit" in o["reason"] for o in outs if not o["executed"])
    assert disk_state(portfolio)["holdings"] == {"AAA": 2}
    assert [r["status"] for r in log_rows(log) if r["action"] == "BUY"].count("FILLED") == 1


def test_api_concurrent_orders_each_fill_exactly_once(api, paths):
    """12 threads x 3 API orders: every 200 response is one fill, recorded once in the portfolio and once in the log."""
    client, price = api
    portfolio, log = paths
    results = []

    def worker(i):
        c = client()
        for _ in range(3):
            r = post(c, "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True})
            results.append((r.status_code, r.get_json()["result"]["status"]))
    run_threads(12, worker)
    assert results == [(200, "FILLED")] * 36
    s = disk_state(portfolio)
    assert s["holdings"] == {"AAPL": 36}
    assert s["cash"] == pytest.approx(100_000 - 36 * price)
    rows = log_rows(log)
    assert len(rows) == 36 and {r["status"] for r in rows} == {"FILLED"}


# ================================================================== C. persistence integrity
def test_failed_serialisation_never_leaves_a_partial_portfolio_file(paths):
    """Defect reproduction C3: json.dump streamed into a truncated file, so an error mid-write left invalid JSON."""
    portfolio, _ = paths
    b = PaperBroker()
    b.place_order("AAA", "BUY", 1, price=10.0)
    before = portfolio.read_bytes()
    b.state["avg_price"]["ZZZ"] = object()                 # not JSON-serialisable: fails half-way through encoding
    r = b.place_order("AAA", "BUY", 1, price=10.0)
    assert r["status"] == "ERROR" and "NOT executed" in r["message"]
    assert portfolio.read_bytes() == before                # target untouched, still valid JSON
    assert PaperBroker().get_position("AAA") == 1          # the failed order was not applied
    assert not [p for p in portfolio.parent.iterdir() if p.name not in (portfolio.name,)], "temp file left behind"


def test_readers_never_observe_partial_json_while_orders_are_written(paths):
    """C3 under concurrency: a reader hammering the file (outside any lock) only ever sees complete documents."""
    portfolio, _ = paths
    PaperBroker()
    stop, seen, bad = threading.Event(), [0], []

    def reader():
        while not stop.is_set():
            try:
                data = portfolio.read_bytes()
            except (PermissionError, FileNotFoundError):
                continue                                   # Windows: file momentarily being replaced
            try:
                json.loads(data)
                seen[0] += 1
            except ValueError:
                bad.append(data[:80])
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    results = []
    try:
        b = PaperBroker()
        for i in range(150):
            results.append(b.place_order("AAA", "BUY", 1, price=10.0))
    finally:
        stop.set()
        t.join(JOIN_TIMEOUT)
    assert seen[0] > 0 and bad == [], f"reader saw {len(bad)} invalid documents, e.g. {bad[:1]}"
    # On Windows a reader that holds the file open (this one never pauses and takes no lock) can make the atomic
    # replace fail even after the retries. That must surface as a not-executed ERROR with nothing applied --
    # never as a fill that is missing from the file, and never as a corrupt file.
    statuses = [r["status"] for r in results]
    assert set(statuses) <= {"FILLED", "ERROR"} and statuses.count("FILLED") > 0
    assert all("NOT executed" in r["message"] for r in results if r["status"] == "ERROR")
    s = disk_state(portfolio)
    assert s["holdings"].get("AAA", 0) == statuses.count("FILLED")
    assert s["cash"] == pytest.approx(100_000 - 10.0 * statuses.count("FILLED"))


def test_file_format_is_unchanged(paths):
    portfolio, _ = paths
    PaperBroker().place_order("AAA", "BUY", 2, price=10.0)
    raw = portfolio.read_text()
    assert raw == json.dumps(json.loads(raw), indent=2)      # same indent=2 document as before the sprint
    assert set(json.loads(raw)) == {"cash", "holdings", "avg_price"}


def test_log_bytes_are_unchanged(paths):
    """Same header, column order, number formatting, quoting and CRLF row endings as the pre-sprint writer
    (golden bytes captured from it; the timestamp is normalised)."""
    import re
    _, log = paths
    trade_log.log_trade("NSE:TCS", "BUY", "paper", "paper", 1.23456, 100.0, None, quantity=3, order_value=300.0,
                        status="FILLED", broker_order_id="PAPER-X", message='a "quoted", comma')
    trade_log.log_trade("AAA", "HOLD", "paper", "paper", float("nan"), 1.0, 1.0)
    got = re.sub(rb"\d{4}-\d\d-\d\dT[\d:.]+", b"TS", log.read_bytes())
    assert got == (b"timestamp,ticker,action,mode,broker,predicted_pct_change,current_price,predicted_price,quantity,"
                   b"order_value,status,broker_order_id,message\r\n"
                   b'TS,NSE:TCS,BUY,paper,paper,1.2346,100.0000,,3,300.00,FILLED,PAPER-X,"a ""quoted"", comma"\r\n'
                   b"TS,AAA,HOLD,paper,paper,nan,1.0000,1.0000,0,0.00,N/A,,\r\n")


def test_concurrent_log_appends_stay_well_formed(paths):
    """C8: 8 threads x 40 rows -> one header, 320 complete 13-field rows, none lost or interleaved."""
    _, log = paths

    def worker(i):
        for j in range(40):
            trade_log.log_trade(f"T{i}", "BUY", "paper", "paper", 1.0, 100.0, 101.0, quantity=j, order_value=100.0 * j,
                                status="FILLED", message=f"thread {i} row {j} " + "x" * 200)
    run_threads(8, worker)
    with open(log, newline="") as f:
        raw_rows = list(csv.reader(f))
    assert raw_rows[0] == trade_log.FIELDNAMES and raw_rows.count(trade_log.FIELDNAMES) == 1
    assert len(raw_rows) == 321 and all(len(r) == len(trade_log.FIELDNAMES) for r in raw_rows)
    msgs = {r["message"].split(" x")[0] for r in log_rows(log)}
    assert msgs == {f"thread {i} row {j}" for i in range(8) for j in range(40)}


def test_first_writers_racing_to_create_the_log_write_one_header(paths):
    """C7: 16 threads append to a not-yet-existing log at once; no row is truncated away by a late header."""
    _, log = paths
    assert not log.exists()
    run_threads(16, lambda i: trade_log.log_trade(f"T{i}", "BUY", "paper", "paper", 0.0, 1.0, 1.0,
                                                  quantity=1, order_value=1.0, status="FILLED", message=str(i)))
    with open(log, newline="") as f:
        raw_rows = list(csv.reader(f))
    assert raw_rows[0] == trade_log.FIELDNAMES and raw_rows.count(trade_log.FIELDNAMES) == 1
    assert sorted(r["message"] for r in log_rows(log)) == sorted(str(i) for i in range(16))


def test_torn_last_log_line_is_kept_separate_from_the_next_record(paths):
    """Defect reproduction C9: a row cut off by a crash used to be merged with the next appended record."""
    _, log = paths
    trade_log.log_trade("AAA", "BUY", "paper", "paper", 0.0, 1.0, 1.0, quantity=1, order_value=1.0, status="FILLED")
    with open(log, "a", newline="") as f:
        f.write("2026-11-26T10:00:00,TORN,BUY,pap")           # simulated crash mid-row: no newline
    trade_log.log_trade("BBB", "SELL", "paper", "paper", 0.0, 2.0, 2.0, quantity=2, order_value=4.0, status="FILLED")
    rows = log_rows(log)
    assert rows[0]["ticker"] == "AAA"
    assert rows[1]["ticker"] == "TORN"                         # the damaged record is preserved, not discarded
    assert rows[2]["ticker"] == "BBB" and rows[2]["status"] == "FILLED" and rows[2]["quantity"] == "2"
    assert trade_log.count_trades_today() == 2                 # the torn row does not count as an executed trade


# ================================================================== D. failure handling
def test_replace_failure_reports_error_and_changes_nothing(paths, monkeypatch):
    portfolio, _ = paths
    b = PaperBroker()
    before = portfolio.read_bytes()

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "replace", boom)
    r = b.place_order("AAA", "BUY", 1, price=10.0)
    assert r["status"] == "ERROR" and "NOT executed" in r["message"] and r["broker_order_id"] == ""
    assert portfolio.read_bytes() == before
    assert b.get_position("AAA") == 0 and b.get_available_capital() == 100_000.0   # in-memory state rolled back
    assert [p.name for p in portfolio.parent.iterdir()] == [portfolio.name]       # temp file cleaned up
    monkeypatch.undo()
    assert b.place_order("AAA", "BUY", 1, price=10.0)["status"] == "FILLED"       # lock released, works again


def test_transient_replace_error_is_retried_without_double_applying_the_order(paths, monkeypatch):
    """Windows sharing violations are retried; the retry re-writes the same state, so cash is debited once."""
    portfolio, _ = paths
    PaperBroker()
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) <= 2:
            raise PermissionError(13, "The process cannot access the file")
        return real(src, dst)
    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(paper_broker, "_REPLACE_RETRY_DELAYS", (0.0, 0.0, 0.0))
    assert PaperBroker().place_order("AAA", "BUY", 1, price=10.0)["status"] == "FILLED"
    assert len(calls) == 3
    s = disk_state(portfolio)
    assert s["cash"] == pytest.approx(99_990.0) and s["holdings"] == {"AAA": 1}


@pytest.mark.parametrize("content", [b"", b"{not json", b"[]", b'{"holdings": {}}'], ids=["empty", "garbage", "list", "no-cash"])
def test_invalid_existing_portfolio_is_refused_and_never_overwritten(paths, content):
    """C11: an unreadable portfolio fails loudly (RuntimeError -> HTTP 500) and is left as-is for the owner."""
    portfolio, _ = paths
    portfolio.write_bytes(content)
    with pytest.raises(paper_broker.PaperStateError, match="refusing to overwrite"):
        PaperBroker()
    assert portfolio.read_bytes() == content


def test_api_reports_an_unreadable_portfolio_as_a_server_error(api, paths):
    client, _ = api
    portfolio, _ = paths
    portfolio.write_bytes(b"{not json")
    r = client().get("/api/v2/portfolio")
    assert r.status_code == 500 and r.get_json()["error"] == "internal_error"   # was a misleading 400 invalid_input
    assert portfolio.read_bytes() == b"{not json"


def test_api_order_with_failed_persistence_is_not_reported_as_filled(api, paths, monkeypatch):
    client, _ = api
    portfolio, log = paths
    PaperBroker()
    before = portfolio.read_bytes()
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "I/O error")))
    r = post(client(), "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True})
    assert r.status_code == 200 and r.get_json()["result"]["status"] == "ERROR"
    assert portfolio.read_bytes() == before
    assert [row["status"] for row in log_rows(log)] == ["ERROR"]


def test_api_fill_with_failed_audit_log_is_reported_filled_with_a_warning(api, paths, monkeypatch):
    """C10: the fill happened, so it must not be reported as a failure (that would invite a double-executing retry)."""
    client, price = api
    portfolio, _ = paths
    real = trade_log.log_trade

    def failing_log(*a, **k):
        if k.get("status") == "FILLED":
            raise OSError(28, "No space left on device")
        return real(*a, **k)
    monkeypatch.setattr(trade_log, "log_trade", failing_log)
    r = post(client(), "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 2, "confirm": True})
    j = r.get_json()
    assert r.status_code == 200 and j["result"]["status"] == "FILLED"
    assert "audit log" in j["audit_log_warning"].lower()
    assert disk_state(portfolio)["holdings"] == {"AAPL": 2}     # applied exactly once


def test_successful_api_order_response_shape(api, paths):
    client, price = api
    j = post(client(), "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True}).get_json()
    assert set(j) == {"simulated", "currency", "result", "price_used", "market", "quote_freshness", "quote_source_ts", "quote_provider"}
    assert j["currency"] == "USD"
    assert set(j["result"]) == {"status", "broker_order_id", "message", "fee", "cash_moved"} and j["price_used"] == price


def test_executor_paper_fill_with_failed_audit_log_reports_executed(paths, offline_market, monkeypatch):
    offline_market.quote_provider._raw["price"] = 100.0
    from trading.trade_executor import execute_trade_decision
    real = trade_log.log_trade
    monkeypatch.setattr(trade_log, "log_trade",
                        lambda *a, **k: (_ for _ in ()).throw(OSError(28, "disk full")) if k.get("status") == "FILLED" else real(*a, **k))
    signal = {"final_predicted_price": 110.0, "current_price": 100.0, "predicted_pct_change": 10.0,
              "component_predictions": {"linear_regression": 110.0, "lstm": 110.0},
              "weights_used": {"linear_regression": 0.5, "lstm": 0.5, "llm_panel": 0.0}}
    out = execute_trade_decision("AAA", signal, mode="paper", broker_name="paper", quantity_override=3,
                                 auto_confirm=True, verbose=False)
    assert out["executed"] is True and "disk full" in out["audit_log_error"]
    assert disk_state(paths[0])["holdings"] == {"AAA": 3}


def test_stale_instance_cannot_undo_a_reset(api, paths):
    """Defect reproduction C4: an instance loaded before /paper/reset used to write the old portfolio back."""
    client, _ = api
    portfolio, _ = paths
    PaperBroker().place_order("AAA", "BUY", 10, price=100.0)
    stale = PaperBroker()                                        # a request that loaded before the reset
    assert post(client(), "/api/v2/paper/reset", {"starting_cash": 5_000, "confirm": True}).status_code == 200
    assert stale.place_order("BBB", "BUY", 1, price=100.0)["status"] == "FILLED"
    s = disk_state(portfolio)
    assert s["holdings"] == {"BBB": 1} and s["cash"] == pytest.approx(4_900.0)


def test_reset_is_atomic_and_applies_the_requested_cash(paths):
    portfolio, _ = paths
    PaperBroker().place_order("AAA", "BUY", 1, price=10.0)
    PaperBroker.reset(starting_cash=2_500.0)
    assert disk_state(portfolio) == {"cash": 2_500.0, "holdings": {}, "avg_price": {}}


# ================================================================== E. lock behaviour
def _other_thread_can_take_the_lock():
    """Acquire AND release the state lock from a different thread (an RLock held by this thread would not show)."""
    got = []

    def probe():
        ok = paper_broker._STATE_LOCK.acquire(timeout=5)
        got.append(ok)
        if ok:
            paper_broker._STATE_LOCK.release()
    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t.join(10)
    return got == [True]


def test_lock_is_released_when_a_transaction_raises(paths):
    b = PaperBroker()
    with pytest.raises(RuntimeError, match="boom"):
        with b.transaction():
            raise RuntimeError("boom")
    assert _other_thread_can_take_the_lock()


def test_lock_is_released_when_persistence_fails(paths, monkeypatch):
    b = PaperBroker()
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "I/O error")))
    assert b.place_order("AAA", "BUY", 1, price=1.0)["status"] == "ERROR"
    assert _other_thread_can_take_the_lock()


def test_lock_is_reentrant_inside_a_transaction(paths):
    """place_order / get_day_start_value inside a caller's transaction must not self-deadlock."""
    b, done = PaperBroker(), []

    def body():
        with b.transaction():
            done.append(b.place_order("A", "BUY", 1, price=1.0)["status"])
            b.get_day_start_value(1.0)
            done.append("day")
    t = threading.Thread(target=body, daemon=True)
    t.start()
    t.join(10)
    assert done == ["FILLED", "day"], "re-entrant call inside a transaction blocked"
    assert _other_thread_can_take_the_lock()


def test_mixed_concurrent_api_traffic_completes_within_bounds(api, paths):
    """16 threads of orders, portfolio reads, risk reads and resets: no deadlock, no 5xx, file always valid JSON."""
    client, _ = api
    portfolio, log = paths
    PaperBroker()
    bad = []

    def worker(i):
        c = client()
        for j in range(6):
            kind = (i + j) % 4
            if kind == 0:
                r = post(c, "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True})
            elif kind == 1:
                r = post(c, "/api/v2/paper/order", {"symbol": "AAPL", "side": "SELL", "quantity": 1, "confirm": True})
            elif kind == 2:
                r = c.get("/api/v2/portfolio")
            else:
                r = post(c, "/api/v2/paper/reset", {"starting_cash": 50_000, "confirm": True}) if i == 0 else c.get("/api/v2/risk")
            if r.status_code >= 500:
                bad.append((r.status_code, r.get_json()))
    run_threads(16, worker)
    assert bad == []
    s = disk_state(portfolio)
    assert s["cash"] >= 0 and all(q > 0 for q in s["holdings"].values())
    with open(log, newline="") as f:
        assert all(len(r) == len(trade_log.FIELDNAMES) for r in csv.reader(f))


def test_concurrent_log_readers_and_writers_see_consistent_rows(paths):
    """Concurrent readers (count_trades_today / read_all_trades) never see half-written rows under _LOG_LOCK."""
    _, log = paths
    n_writers, rows_per_writer, n_readers = 6, 40, 4
    stop = threading.Event()
    writer_barrier = threading.Barrier(n_writers)
    reader_barrier = threading.Barrier(n_readers)
    bad = []

    def writer(tid):
        writer_barrier.wait(timeout=JOIN_TIMEOUT)
        for j in range(rows_per_writer):
            trade_log.log_trade(
                f"S{tid}", "BUY", "paper", "paper", 1.0, 100.0, 101.0,
                quantity=1, order_value=100.0, status="FILLED", message=f"w{tid}-{j}",
            )

    def reader():
        reader_barrier.wait(timeout=JOIN_TIMEOUT)
        prev_len = 0
        while not stop.is_set():
            rows = trade_log.read_all_trades()
            cnt = trade_log.count_trades_today()
            if len(rows) < prev_len or cnt < 0 or any(len(r) != len(trade_log.FIELDNAMES) for r in rows):
                bad.append((prev_len, len(rows), cnt))
                return
            prev_len = len(rows)

    readers = [threading.Thread(target=reader, daemon=True) for _ in range(n_readers)]
    writers = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(n_writers)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join(JOIN_TIMEOUT)
    stop.set()
    for t in readers:
        t.join(JOIN_TIMEOUT)
    assert not [t for t in readers + writers if t.is_alive()], "threads did not finish: possible deadlock"
    assert bad == [], f"reader observed inconsistent CSV state: {bad}"
    assert trade_log.count_trades_today() == n_writers * rows_per_writer


def test_corrupt_portfolio_blocks_api_order_and_recovers_via_reset(api, paths):
    """A corrupt portfolio refuses /paper/order with 500 without touching bytes, and recovers via reset()."""
    client, _ = api
    portfolio, _ = paths
    corrupt = b"{corrupt json"
    portfolio.write_bytes(corrupt)
    c = client()
    r_ord = post(c, "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True})
    assert r_ord.status_code == 500 and r_ord.get_json()["error"] == "internal_error"
    assert portfolio.read_bytes() == corrupt
    r_rst = post(c, "/api/v2/paper/reset", {"starting_cash": 7_500.0, "confirm": True})
    assert r_rst.status_code == 200
    assert disk_state(portfolio) == {"cash": 7_500.0, "holdings": {}, "avg_price": {}}
    assert post(c, "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True}).status_code == 200


def test_get_portfolio_risk_and_risk_size_do_not_create_missing_portfolio_file(api, paths):
    """F-BE-05: repeated GET /portfolio, /risk, /risk/size never create .paper_portfolio.json on disk."""
    client, _ = api
    portfolio, log = paths
    assert not portfolio.exists() and not log.exists()
    c = client()
    for _ in range(3):
        rp = c.get("/api/v2/portfolio")
        rr = c.get("/api/v2/risk")
        rs = c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5")
        assert rp.status_code == 200 and rr.status_code == 200 and rs.status_code == 200
        pj = rp.get_json()
        rj = rr.get_json()
        sj = rs.get_json()
        assert pj["cash"] == pytest.approx(100_000.0) and pj["positions"] == [] and pj["trades_today"] == 0
        assert rj["cash"] == pytest.approx(100_000.0) and rj["equity_estimate"] == pytest.approx(100_000.0)
        assert sj["equity"] == pytest.approx(100_000.0) and sj["suggested_quantity"] >= 0
        assert not portfolio.exists(), "GET snapshot unexpectedly created missing portfolio file on disk"
        assert not log.exists()

    ra = c.get("/api/v2/portfolio/analytics")
    assert ra.status_code == 200
    assert ra.get_json()["available"] is False
    assert ra.get_json()["reason"] == "No paper portfolio has been created yet."
    assert not portfolio.exists()


def test_get_portfolio_routes_preserve_existing_state_bytes_and_concurrent_safety(api, paths):
    """F-BE-05: repeated/concurrent GET snapshots never alter committed portfolio bytes on disk."""
    client, _ = api
    portfolio, _ = paths
    r_ord = post(client(), "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 2, "confirm": True})
    assert r_ord.status_code == 200 and r_ord.get_json()["result"]["status"] == "FILLED"
    before_bytes = portfolio.read_bytes()

    bad = []
    def worker(_i):
        c = client()
        for _ in range(5):
            for path in ("/api/v2/portfolio", "/api/v2/risk", "/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5"):
                resp = c.get(path)
                if resp.status_code != 200:
                    bad.append((path, resp.status_code, resp.get_data(as_text=True)))
    run_threads(8, worker)
    assert bad == []
    assert portfolio.read_bytes() == before_bytes


def test_paper_broker_read_only_never_creates_or_overwrites_disk_state(paths):
    """F-BE-05: PaperBroker.read_only() reads missing/valid/corrupt state cleanly with zero disk writes."""
    portfolio, _ = paths
    b_missing = PaperBroker.read_only()
    assert b_missing.get_available_capital() == pytest.approx(100_000.0)
    assert b_missing.state["holdings"] == {}
    assert not portfolio.exists()

    PaperBroker().place_order("AAA", "BUY", 3, price=50.0)
    before = portfolio.read_bytes()
    b_valid = PaperBroker.read_only()
    assert b_valid.get_position("AAA") == 3
    assert portfolio.read_bytes() == before

    portfolio.write_bytes(b"{corrupt json")
    with pytest.raises(paper_broker.PaperStateError, match="refusing to overwrite"):
        PaperBroker.read_only()
    assert portfolio.read_bytes() == b"{corrupt json"
