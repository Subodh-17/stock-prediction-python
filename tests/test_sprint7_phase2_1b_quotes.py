"""Sprint 7 Phase 2 Gate 2.1B regression tests for PR-023 quote reliability:
freshness/source_ts preservation, error isolation & classification, retry bounds,
bounded Yahoo 401 cooldown & recovery, Upstox non-EQ isolation, SingleFlight timeout,
and dependent API caller contracts.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]

import config  # noqa: E402
import market_data as md  # noqa: E402
from data_sources.base import DataSourceError  # noqa: E402
from tests.v17_helpers import FakeResp  # noqa: E402


def _intraday_df(price: float = 210.5, ts: datetime | None = None) -> pd.DataFrame:
    ts = ts or datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=20)
    return pd.DataFrame(
        {
            "Open": [price - 1.0],
            "High": [price + 1.0],
            "Low": [price - 2.0],
            "Close": [price],
            "Volume": [125000],
        },
        index=pd.DatetimeIndex([ts]),
    )


def _daily_df(price: float = 209.0, prev: float = 207.0) -> pd.DataFrame:
    today_ny = pd.Timestamp.now(tz="America/New_York").normalize()
    idx = pd.DatetimeIndex([today_ny - pd.Timedelta(days=2), today_ny - pd.Timedelta(days=1)])
    return pd.DataFrame(
        {
            "Open": [prev - 1.0, price - 1.0],
            "High": [prev + 1.0, price + 1.0],
            "Low": [prev - 2.0, price - 2.0],
            "Close": [prev, price],
            "Volume": [1_000_000, 1_100_000],
        },
        index=idx,
    )


# --------------------------------------------------------------------------- Freshness & Timestamp Preservation

def test_freshness_preserves_genuine_timestamps_without_fabricating():
    prov = md.YahooProvider()
    bar_ts = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=25)
    t = MagicMock()
    t.info = {}
    t.history.side_effect = [_intraday_df(price=185.25, ts=bar_ts)]
    t.get_history_metadata.return_value = {
        "currency": "USD",
        "chartPreviousClose": 182.0,
        "exchangeTimezoneName": "America/New_York",
        "exchangeDataDelayedBy": 15,
    }
    t.fast_info = None

    with patch("yfinance.Ticker", return_value=t):
        q = md.MarketDataService([prov]).get_quote("AAPL", force=True)

    assert q.price == 185.25
    assert q.prev_close == 182.0
    assert q.currency == "USD"
    assert q.timezone == "America/New_York"
    assert q.source_ts == bar_ts.isoformat()
    assert q.freshness == "delayed"
    assert q.delay_seconds == 900.0
    assert "no_source_timestamp" not in q.quality_flags

    # When fast_info is reached and lacks last_trade_time/regularMarketTime, source_ts MUST remain None (never fabricated).
    prov2 = md.YahooProvider()
    t2 = MagicMock()
    t2.info = {}
    t2.history.return_value = pd.DataFrame()
    t2.get_history_metadata.return_value = {}
    t2.fast_info = {"last_price": 186.0, "previous_close": 183.0, "currency": "USD", "timezone": "America/New_York"}

    with patch("yfinance.Ticker", return_value=t2):
        q2 = md.MarketDataService([prov2]).get_quote("AAPL", force=True)

    assert q2.price == 186.0
    assert q2.source_ts is None
    assert q2.freshness == "unverified"
    assert "no_source_timestamp" in q2.quality_flags


def test_freshness_handles_bad_and_future_timestamps_and_cache_aging():
    assert md._parse_ts("not-a-date") is None
    assert md._parse_ts(-100) is None
    now = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
    fut = (now + timedelta(minutes=10)).isoformat()
    res_fut = md.classify_freshness(
        price=100.0, source_ts=fut, data_type="realtime", delay_seconds=0, supplies_realtime=True, now=now,
    )
    assert res_fut["freshness"] == "unverified" and "source_timestamp_in_future" in res_fut["flags"]

    # Cache hit re-evaluates age of source_ts via _as_cached -> old delayed quote ages to stale
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=config.DELAYED_STALE_AFTER_SECONDS + 1200)).isoformat()
    q_cached = md.Quote(
        provider="yahoo", symbol="AAPL", exchange="US/UNSPECIFIED", price=100.0,
        source_ts=old_ts, data_type="delayed", delay_seconds=900.0, session="regular",
        freshness="delayed", is_stale=False,
    )
    aged = md._as_cached(q_cached, 5.0)
    assert aged.from_cache is True and aged.freshness == "stale" and aged.is_stale is True


# --------------------------------------------------------------------------- Error Isolation & Classification

@pytest.mark.parametrize(
    "exc,log_msg,expected_kind,expected_retryable",
    [
        (None, "HTTP Error 503: Service Unavailable", "outage", True),
        (None, "Yahoo status_code = 502", "outage", True),
        (TimeoutError("read timed out"), None, "timeout", True),
        (None, "ReadTimeout while requesting chart", "timeout", True),
        (ConnectionError("connection reset by peer"), None, "network_error", True),
        (ValueError("bad json"), None, "malformed", False),
        (None, 'HTTP Error 404: {"chart":{"error":{"description":"Not Found"}}}', "no_data", False),
        (None, "$ZZZ: possibly delisted; no timezone found", "no_data", False),
        # Real 429 evidence is still a rate limit ...
        (None, "HTTP Error 429: Too Many Requests", "rate_limited", True),
        (None, "$AAPL: possibly delisted; no price data found  (period=1d)(Yahoo status_code = 429)", "rate_limited", True),
        # ... but digits inside a SYMBOL are not: yfinance messages embed the ticker.
        (None, "$ABC429.NS: No data found, symbol may be delisted", "no_data", False),
        (None, "$542900.BO: possibly delisted; no timezone found", "no_data", False),
        # yfinance's generic text after it swallowed a transport failure is NOT a verdict on the symbol.
        (None, "$RELIANCE.NS: possibly delisted; no price data found  (period=1d)", "no_data_unconfirmed", False),
    ],
)
def test_yahoo_error_classifier_distinguishes_transient_and_permanent_failures(exc, log_msg, expected_kind, expected_retryable):
    logs = [log_msg] if log_msg else []
    got = md._classify_yahoo_error(exc, logs)
    assert got is not None
    kind, retryable, _ = got
    assert kind == expected_kind and retryable is expected_retryable


def test_yahoo_fallback_does_not_collapse_transient_errors_or_429_into_no_data():
    yf_log = logging.getLogger("yfinance")
    prov = md.YahooProvider()

    # 503 logged inside both history probes must raise retryable outage, NOT no_data
    t_503 = MagicMock()
    t_503.info = {}
    t_503.fast_info = {"last_price": 999.0}  # must NOT invoke fast_info after transient chart failure
    def empty_with_503(*a, **k):
        yf_log.error("HTTP Error 503: Service Unavailable")
        return pd.DataFrame()
    t_503.history.side_effect = empty_with_503

    with patch("yfinance.Ticker", return_value=t_503):
        with pytest.raises(md.ProviderError) as e_outage:
            prov.fetch_raw(md.resolve_instrument("AAPL"))
    assert e_outage.value.kind == "outage" and e_outage.value.retryable is True

    # Crumb fetch timeout warning + real 429 error on chart must STILL raise RateLimited (no masking!)
    t_429 = MagicMock()
    t_429.info = {}
    def empty_with_crumb_and_429(*a, **k):
        yf_log.warning("Cookie/crumb fetch failed (ConnectTimeout), continuing without crumb")
        yf_log.error("HTTP Error 429: Too Many Requests")
        return pd.DataFrame()
    t_429.history.side_effect = empty_with_crumb_and_429

    with patch("yfinance.Ticker", return_value=t_429):
        with pytest.raises(md.RateLimited):
            prov.fetch_raw(md.resolve_instrument("AAPL"))

    # Crumb warning + clean 404 still yields no_data without transient failure
    t_404 = MagicMock()
    t_404.info = {}
    t_404.fast_info = None
    def empty_with_crumb_and_404(*a, **k):
        yf_log.warning("Crumb fetch rate-limited (HTTP 429), continuing without crumb")
        yf_log.error("$ZZZZ: HTTP Error 404: Not Found")
        return pd.DataFrame()
    t_404.history.side_effect = empty_with_crumb_and_404

    with patch("yfinance.Ticker", return_value=t_404):
        with pytest.raises(md.ProviderError) as e_404:
            prov.fetch_raw(md.resolve_instrument("ZZZZ"))
    assert e_404.value.kind == "no_data" and e_404.value.retryable is False


def test_quote_error_redacts_secrets():
    prov = md.YahooProvider()
    t = MagicMock()
    t.info = {}
    t.history.side_effect = RuntimeError("https://query2.finance.yahoo.com/v10?crumb=SECRET_TOKEN_XYZ&apiKey=sk-12345678901234567890")
    t.fast_info = None

    with patch("yfinance.Ticker", return_value=t):
        q = md.MarketDataService([prov]).get_quote("AAPL", force=True)

    assert q.freshness == "unavailable"
    assert "SECRET_TOKEN" not in (q.error or "") and "sk-123456" not in (q.error or "")
    assert "SECRET_TOKEN" not in (prov.health.last_error or "")


# --------------------------------------------------------------------------- Retry Bounds & Recovery

def test_retry_bounds_no_amplification_and_recovery_on_transient_failure(monkeypatch):
    monkeypatch.setattr(md.time, "sleep", lambda s: None)
    calls = {"n": 0}

    class FlakyTimeoutProvider(md.QuoteProvider):
        name = "yahoo"
        def fetch_raw(self, inst):
            calls["n"] += 1
            if calls["n"] < 2:
                raise md.ProviderError("timed out", retryable=True, kind="timeout")
            return {
                "price": 120.0, "currency": "USD",
                "source_ts": datetime.now(timezone.utc).isoformat(),
                "data_type": "delayed", "delay_seconds": 900.0, "session": "regular",
            }

    svc = md.MarketDataService([FlakyTimeoutProvider()])
    q = svc.get_quote("AAPL", force=True)
    assert calls["n"] == 2 and q.price == 120.0 and q.freshness == "delayed"

    # Permanent failure runs only once (retries=2 -> no retry), then circuit still respects backoff exhaustion
    perm_calls = {"n": 0}
    class MalformedProvider(md.QuoteProvider):
        name = "yahoo"
        def fetch_raw(self, inst):
            perm_calls["n"] += 1
            raise md.ProviderError("malformed payload", retryable=False, kind="malformed")

    q_perm = md.MarketDataService([MalformedProvider()]).get_quote("AAPL", force=True)
    assert perm_calls["n"] == 1 and q_perm.freshness == "unavailable"

    # Exhausting transient retries caps at 3 total calls (initial + 2 retries), never nested multiplication
    exhaust_calls = {"n": 0}
    class AlwaysTimeoutProvider(md.QuoteProvider):
        name = "yahoo"
        def fetch_raw(self, inst):
            exhaust_calls["n"] += 1
            raise md.ProviderError("timeout", retryable=True, kind="timeout")

    q_exh = md.MarketDataService([AlwaysTimeoutProvider()]).get_quote("AAPL", force=True)
    assert exhaust_calls["n"] == 3 and q_exh.freshness == "unavailable"


# --------------------------------------------------------------------------- Yahoo 401 Cooldown & Concurrency

def test_yahoo_401_cooldown_skips_info_until_expiry_and_recovers(monkeypatch):
    yf_log = logging.getLogger("yfinance")
    now = [1000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: now[0])

    prov = md.YahooProvider(summary_cooldown_seconds=60.0)
    upstox = md.UpstoxQuoteProvider()
    svc = md.MarketDataService([prov, upstox])

    info_calls = []
    history_calls = []

    class FakeTicker:
        def __init__(self, sym):
            self.sym = sym
            self.fast_info = None
        @property
        def info(self):
            info_calls.append(self.sym)
            if now[0] < 1060.0:
                yf_log.error('HTTP Error 401: {"finance":{"error":{"code":"Unauthorized","description":"Invalid Crumb"}}}')
                return {}
            return {
                "regularMarketPrice": 250.0,
                "regularMarketTime": int(datetime.now(timezone.utc).timestamp()),
                "exchangeDataDelayedBy": 15,
                "currency": "USD",
            }
        def history(self, period=None, interval=None):
            history_calls.append((self.sym, period, interval))
            if interval == "1m":
                return pd.DataFrame()
            return _daily_df(249.0, 247.0)
        def get_history_metadata(self):
            return {"currency": "USD", "exchangeTimezoneName": "America/New_York"}

    with patch("yfinance.Ticker", FakeTicker):
        # 1st call sees 401 -> activates summary cooldown cleanly and still serves EOD chart quote
        q1 = svc.get_quote("AAPL", force=True)
        assert q1.price == 249.0 and q1.freshness == "end_of_day"
        assert prov.is_summary_in_cooldown() is True
        assert info_calls == ["AAPL"]
        assert history_calls == [("AAPL", "1d", "1m"), ("AAPL", "5d", "1d")]
        # 401 summary refusal must NOT open Yahoo's circuit or poison Upstox
        assert prov.health.failures == 0 and prov.health.available is True
        assert upstox.health.failures == 0 and upstox.health.available is True

        # 2nd call within cooldown for another symbol skips t.info completely (0 info calls!)
        q2 = svc.get_quote("MSFT", force=True)
        assert q2.price == 249.0 and info_calls == ["AAPL"]

        # Advance monotonic clock past cooldown -> t.info recovers and clears cooldown
        now[0] = 1065.0
        assert prov.is_summary_in_cooldown() is False
        q3 = svc.get_quote("NVDA", force=True)
        assert q3.price == 250.0 and q3.freshness == "delayed"
        assert info_calls == ["AAPL", "NVDA"]
        assert prov.is_summary_in_cooldown() is False


def test_non_401_errors_do_not_trigger_summary_cooldown():
    yf_log = logging.getLogger("yfinance")
    prov = md.YahooProvider(summary_cooldown_seconds=60.0)
    t = MagicMock()
    t.fast_info = None

    def empty_404(*a, **k):
        yf_log.error("HTTP Error 404: Not Found")
        return pd.DataFrame()
    t.info = {}
    t.history.side_effect = empty_404

    with patch("yfinance.Ticker", return_value=t):
        with pytest.raises(md.ProviderError):
            prov.fetch_raw(md.resolve_instrument("ZZZZ"))
    assert prov.is_summary_in_cooldown() is False


def test_thread_local_yf_log_capture_does_not_bleed_across_threads():
    yf_log = logging.getLogger("yfinance")
    seen = {}
    gate = threading.Barrier(2)

    def worker(name: str, emit_429: bool):
        with md._capture_yf_logs() as buf:
            gate.wait(timeout=5)
            if emit_429:
                yf_log.error("HTTP Error 429: Too Many Requests")
            else:
                yf_log.error("HTTP Error 404: Not Found")
            gate.wait(timeout=5)
            seen[name] = list(buf)

    t1 = threading.Thread(target=worker, args=("t_429", True))
    t2 = threading.Thread(target=worker, args=("t_404", False))
    t1.start(); t2.start(); t1.join(5); t2.join(5)
    assert len(seen["t_429"]) == 1 and "429" in seen["t_429"][0]
    assert len(seen["t_404"]) == 1 and "404" in seen["t_404"][0]


# --------------------------------------------------------------------------- Upstox Non-EQ vs Outage

def test_upstox_non_eq_symbol_does_not_trip_circuit_and_falls_back_to_yahoo(monkeypatch):
    from data_sources import upstox_source
    monkeypatch.setattr(config, "UPSTOX_CLIENT_ID", "cid")
    monkeypatch.setattr(upstox_source, "_load_cached_token", lambda: "tok-ok")
    monkeypatch.setattr(config, "is_broker_market_data_allowed", lambda env=None: True)

    def fake_resolve(sym, exchange="NSE"):
        if sym == "RELIANCE":
            return "NSE_EQ|INE002A01018"
        raise DataSourceError(f"'{sym}' not found in the Upstox {exchange} instrument list.")

    monkeypatch.setattr(upstox_source, "_resolve_instrument_key", fake_resolve)

    now_iso = datetime.now(timezone.utc).isoformat()
    class FakeYahoo(md.QuoteProvider):
        name = "yahoo"
        def fetch_raw(self, inst):
            return {
                "price": 24000.0, "currency": "INR", "source_ts": now_iso,
                "data_type": "delayed", "delay_seconds": 900.0, "session": "regular",
            }

    upx = md.UpstoxQuoteProvider()
    svc = md.MarketDataService([upx, FakeYahoo()])

    for _ in range(5):
        q = svc.get_quote("^NSEI", force=True)
        assert q.provider == "yahoo" and q.price == 24000.0
        assert q.selection_trail[0] == {"provider": "upstox", "outcome": "no_data",
                                        "reason": f"'^NSEI' not found in the Upstox NSE instrument list."}

    assert upx.health.failures == 0
    assert upx.health.no_data_queries == 5
    assert upx.health.available is True

    # Supported EQ equity still succeeds via Upstox
    ts_ms = str(int(datetime.now(timezone.utc).timestamp() * 1000))
    ok_body = {"data": {"NSE_EQ:RELIANCE": {"last_price": 2800.0, "last_trade_time": ts_ms, "ohlc": {}}}}
    with patch.object(requests, "get", return_value=FakeResp(200, ok_body)):
        q_rel = svc.get_quote("NSE:RELIANCE", force=True)
    assert q_rel.provider == "upstox" and q_rel.freshness == "live"


def test_upstox_real_failures_open_circuit(monkeypatch):
    from data_sources import upstox_source
    monkeypatch.setattr(config, "UPSTOX_CLIENT_ID", "cid")
    monkeypatch.setattr(upstox_source, "_load_cached_token", lambda: "tok-ok")
    monkeypatch.setattr(config, "is_broker_market_data_allowed", lambda env=None: True)
    monkeypatch.setattr(upstox_source, "_resolve_instrument_key", lambda sym, exchange="NSE": "NSE_EQ|X")
    monkeypatch.setattr(md.time, "sleep", lambda s: None)

    upx = md.UpstoxQuoteProvider()
    svc = md.MarketDataService([upx])
    with patch.object(requests, "get", side_effect=requests.Timeout("timed out")):
        for _ in range(3):
            q = svc.get_quote("NSE:RELIANCE", force=True)
            assert q.freshness == "unavailable" and q.selection_trail[0]["outcome"] == "timeout"

    assert upx.health.failures == 3 and upx.health.available is False

    # Malformed JSON from Upstox maps cleanly to malformed ProviderError (not retryable crash)
    upx2 = md.UpstoxQuoteProvider()
    bad_resp = FakeResp(200, {})
    bad_resp.json = MagicMock(side_effect=ValueError("bad json"))
    with patch.object(requests, "get", return_value=bad_resp):
        with pytest.raises(md.ProviderError) as e_mal:
            upx2.fetch_raw(md.resolve_instrument("NSE:RELIANCE"))
    assert e_mal.value.kind == "malformed" and e_mal.value.retryable is False


def test_yahoo_cooldown_concurrent_access_is_safe():
    yf_log = logging.getLogger("yfinance")
    prov = md.YahooProvider(summary_cooldown_seconds=60.0)
    svc = md.MarketDataService([prov])

    def fake_ticker(sym):
        t = MagicMock()
        t.fast_info = None
        type(t).info = property(lambda self: (yf_log.error("HTTP Error 401: Unauthorized"), {})[1])
        t.history.side_effect = [pd.DataFrame(), _daily_df(150.0, 148.0)]
        t.get_history_metadata.return_value = {"currency": "USD"}
        return t

    results = []
    with patch("yfinance.Ticker", fake_ticker):
        threads = [threading.Thread(target=lambda i=i: results.append(svc.get_quote(f"SYM{i}", force=True)))
                   for i in range(6)]
        [th.start() for th in threads]
        [th.join(5) for th in threads]

    assert len(results) == 6 and all(q.price == 150.0 and q.freshness == "end_of_day" for q in results)
    assert prov.is_summary_in_cooldown() is True and prov.health.failures == 0


# --------------------------------------------------------------------------- SingleFlight Contract

def test_singleflight_coalescing_exception_and_timeout():
    sf = md.SingleFlight()

    # Coalesces concurrent callers
    gate = threading.Event()
    calls = {"n": 0}
    def leader():
        calls["n"] += 1
        gate.wait(2)
        return {"ok": 1}

    out = []
    threads = [threading.Thread(target=lambda: out.append(sf.do("k1", leader))) for _ in range(4)]
    [t.start() for t in threads]
    time.sleep(0.03)
    gate.set()
    [t.join(5) for t in threads]
    assert calls["n"] == 1 and out == [{"ok": 1}] * 4

    # Shared exception reaches waiters
    errs = []
    gate2 = threading.Event()
    def boom():
        gate2.wait(2)
        raise RuntimeError("boom")
    def run_err():
        try:
            sf.do("k2", boom)
        except RuntimeError as e:
            errs.append(str(e))
    ts2 = [threading.Thread(target=run_err) for _ in range(2)]
    [t.start() for t in ts2]
    time.sleep(0.03)
    gate2.set()
    [t.join(5) for t in ts2]
    assert errs == ["boom", "boom"]

    # Wait timeout MUST raise ProviderError(kind='timeout'), NEVER return None
    release = threading.Event()
    waiter_exc = []
    t_lead = threading.Thread(target=lambda: sf.do("k_slow", lambda: (release.wait(5), "done")[1]))
    t_lead.start()
    time.sleep(0.02)
    try:
        sf.do("k_slow", lambda: "never", wait_timeout=0.04)
    except md.ProviderError as e:
        waiter_exc.append(e)
    finally:
        release.set()
        t_lead.join(5)
    assert len(waiter_exc) == 1 and waiter_exc[0].kind == "timeout" and waiter_exc[0].retryable is True


def test_market_data_service_get_quote_survives_singleflight_timeout(monkeypatch):
    prov = md.YahooProvider()
    svc = md.MarketDataService([prov])
    monkeypatch.setattr(svc.flight, "do", lambda *a, **k: (_ for _ in ()).throw(
        md.ProviderError("Timed out waiting for concurrent market-data request.", retryable=True, kind="timeout")))
    q = svc.get_quote("AAPL", force=True)
    assert isinstance(q, md.Quote) and q.freshness == "unavailable"
    assert q.selection_trail[0]["outcome"] == "timeout"


# --------------------------------------------------------------------------- Dependent Callers

def test_dependent_api_callers_quote_and_paper_order(monkeypatch, tmp_path):
    from webapp import api_v2, app as webapp_app

    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "false")
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    api_v2._hits.clear()

    yf_log = logging.getLogger("yfinance")
    now_bar = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
    t = MagicMock()
    t.fast_info = None

    @property
    def info_401(self):
        yf_log.error('HTTP Error 401: Unauthorized')
        return {}

    t_cls = type("T401", (), {"info": info_401, "history": MagicMock(return_value=_intraday_df(199.5, now_bar)),
                              "get_history_metadata": MagicMock(return_value={"currency": "USD", "exchangeDataDelayedBy": 15})})
    prov = md.YahooProvider(summary_cooldown_seconds=60.0)
    svc = md.MarketDataService([prov])
    monkeypatch.setattr(md, "get_service", lambda: svc)

    c = webapp_app.app.test_client()
    with patch("yfinance.Ticker", return_value=t_cls()):
        r = c.get("/api/v2/quote?symbol=AAPL&force=1")
        assert r.status_code == 200
        body = r.get_json()
        assert body["price"] == 199.5 and body["freshness"] == "delayed" and body["source_ts"] == now_bar.isoformat()

        r_multi = c.get("/api/v2/quotes?symbols=AAPL,INVALID!!")
        assert r_multi.status_code == 200 and len(r_multi.get_json()["quotes"]) == 2

        # Paper order pricing succeeds with fresh delayed quote, rejects unavailable timeout quote cleanly (409)
        tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
        r_order = c.post(
            "/api/v2/paper/order",
            json={"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True},
            headers={"X-CSRF-Token": tok},
        )
        assert r_order.status_code == 200 and r_order.get_json()["price_used"] == 199.5

    # If timeout happens on force=1, paper order stays fail-closed (409 no_fresh_quote, NOT cached fallback!)
    monkeypatch.setattr(svc.flight, "do", lambda *a, **k: (_ for _ in ()).throw(
        md.ProviderError("timeout", retryable=True, kind="timeout")))
    r_fail_order = c.post(
        "/api/v2/paper/order",
        json={"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True},
        headers={"X-CSRF-Token": tok},
    )
    assert r_fail_order.status_code == 409 and r_fail_order.get_json()["error"] == "no_fresh_quote"


# --------------------------------------------------------------------------- Review remediation (independent review P1-1, P2-1)

def test_unknown_symbol_containing_429_does_not_open_the_yahoo_circuit():
    """P1-1: '$ABC429.NS: No data found' once classified as a RATE LIMIT (bare '429' substring), which opened
    Yahoo's circuit breaker and made every other symbol unavailable for 30 s."""
    yf_log = logging.getLogger("yfinance")
    prov = md.YahooProvider(summary_cooldown_seconds=60.0)
    prov.record_summary_unauthorized()            # Render steady state: summary skipped, chart only
    svc = md.MarketDataService([prov])
    good_bar = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)

    class FakeTicker:
        def __init__(self, sym):
            self.sym, self.fast_info, self.info = sym, None, {}
        def history(self, period=None, interval=None):
            if "429" in self.sym:
                yf_log.error(f"${self.sym}: No data found, symbol may be delisted")
                return pd.DataFrame()
            return _intraday_df(3500.0, good_bar)
        def get_history_metadata(self):
            return {} if "429" in self.sym else {"currency": "INR", "exchangeTimezoneName": "Asia/Kolkata"}

    with patch("yfinance.Ticker", FakeTicker):
        for _ in range(4):                          # repeated refreshes of a watchlist holding the bad symbol
            bad = svc.get_quote("NSE:ABC429", force=True)
            assert bad.freshness == "unavailable" and bad.selection_trail[0]["outcome"] == "no_data"
        assert prov.health.available is True and prov.health.failures == 0
        assert prov.health.no_data_queries == 4
        good = svc.get_quote("NSE:TCS", force=True)
    assert good.price == 3500.0 and good.selection_trail[0]["outcome"] == "ok"


class _YfFakeResp:
    def __init__(self, status: int, body):
        self.status_code = status
        self.text = body if isinstance(body, str) else __import__("json").dumps(body)
        self.url = "https://query2.finance.yahoo.com/v8/finance/chart/X"
    def json(self):
        return __import__("json").loads(self.text)


def _real_yf_chart_only(monkeypatch, responder):
    """Drive the REAL yfinance Ticker/history code with only its transport replaced (no network possible).
    The ticker timezone is served from a stub, as when yfinance's on-disk tz cache is warm."""
    from yfinance import base as yf_base, data as yf_data
    calls = []
    def fake_get(self, url, params=None, timeout=30):
        calls.append((url, dict(params or {})))
        return responder(url, params or {})
    for name in ("get", "cache_get"):
        monkeypatch.setattr(yf_data.YfData, name, fake_get)
    monkeypatch.setattr(yf_data.YfData, "get_raw_json",
                        lambda self, *a, **k: (_ for _ in ()).throw(AssertionError("summary must be skipped")))
    monkeypatch.setattr(yf_base.TickerBase, "_get_ticker_tz", lambda self, timeout=10: "Asia/Kolkata")
    prov = md.YahooProvider(summary_cooldown_seconds=60.0)
    prov.record_summary_unauthorized()
    return prov, calls


@pytest.mark.parametrize("failure", [
    TimeoutError("Operation timed out after 10001 milliseconds"),
    ConnectionResetError("Connection reset by peer"),
    _YfFakeResp(503, "<html>Will be right back</html>"),
    _YfFakeResp(502, "<html>Bad gateway</html>"),
])
def test_real_yfinance_chart_transport_failure_is_transient_not_no_data(monkeypatch, failure):
    """P2-1: yfinance 1.7 swallows chart transport failures and logs only '... possibly delisted; no price data
    found'. That must surface as a retryable outage, never as a permanent 'no data for this symbol'."""
    def responder(url, params):
        if isinstance(failure, BaseException):
            raise failure
        return failure
    prov, calls = _real_yf_chart_only(monkeypatch, responder)
    with pytest.raises(md.ProviderError) as e:
        prov.fetch_raw(md.resolve_instrument("NSE:RELIANCE"))
    assert e.value.kind == "outage" and e.value.retryable is True, (e.value.kind, str(e.value))
    # P2-2: one chart probe only -- the 5d probe hits the same failing endpoint, and fast_info is never tried.
    assert [p.get("interval") for _, p in calls] == ["1m"]


def test_real_yfinance_explicit_404_and_empty_answer_stay_no_data(monkeypatch):
    """Yahoo's explicit chart error, and a valid answer with metadata but no bars, are definitive no_data."""
    not_found = _YfFakeResp(404, {"chart": {"result": None, "error": {
        "code": "Not Found", "description": "No data found, symbol may be delisted"}}})
    prov, _ = _real_yf_chart_only(monkeypatch, lambda url, params: not_found)
    with pytest.raises(md.ProviderError) as e404:
        prov.fetch_raw(md.resolve_instrument("NSE:NOSUCHCO"))
    assert e404.value.kind == "no_data" and e404.value.retryable is False

    empty = _YfFakeResp(200, {"chart": {"result": [{
        "meta": {"currency": "INR", "symbol": "ILLIQ.NS", "exchangeTimezoneName": "Asia/Kolkata",
                 "regularMarketTime": 1764300000, "validRanges": ["1d", "5d"]},
        "timestamp": [], "indicators": {"quote": [{}]}}], "error": None}})
    prov2, _ = _real_yf_chart_only(monkeypatch, lambda url, params: empty)
    with pytest.raises(md.ProviderError) as e_empty:
        prov2.fetch_raw(md.resolve_instrument("NSE:ILLIQ"))
    assert e_empty.value.kind == "no_data" and e_empty.value.retryable is False


def test_real_yfinance_sustained_chart_outage_opens_circuit(monkeypatch):
    """With outages classified as failures (not no_data), the breaker can now open during a real outage."""
    monkeypatch.setattr(md.time, "sleep", lambda s: None)
    prov, _ = _real_yf_chart_only(monkeypatch, lambda url, params: _YfFakeResp(502, "<html>Bad gateway</html>"))
    svc = md.MarketDataService([prov])
    for sym in ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY"):
        q = svc.get_quote(sym, force=True)
        assert q.freshness == "unavailable" and q.selection_trail[0]["outcome"] == "outage"
    assert prov.health.failures == 3 and prov.health.no_data_queries == 0
    assert prov.health.available is False


# --------------------------------------------------------------------------- Review remediation (P2-2 retry amplification)

def _real_yf(monkeypatch, chart_responder, summary_exc=None):
    """Real yfinance Ticker with a fake transport. `summary_exc` is raised by the summary (quoteSummary) request.
    Returns (provider, calls) where calls lists ('summary'|'chart', interval) for every upstream request."""
    from yfinance import base as yf_base, data as yf_data
    calls = []
    def fake_get(self, url, params=None, timeout=30):
        is_summary = "quoteSummary" in url or "v7/finance/quote" in url
        calls.append(("summary" if is_summary else "chart", (params or {}).get("interval")))
        if is_summary:
            raise summary_exc
        return chart_responder(url, params or {})
    def fake_raw_json(self, url, params=None, timeout=30):
        return fake_get(self, url, params, timeout).json()
    for name in ("get", "cache_get"):
        monkeypatch.setattr(yf_data.YfData, name, fake_get)
    monkeypatch.setattr(yf_data.YfData, "get_raw_json", fake_raw_json)
    monkeypatch.setattr(yf_base.TickerBase, "_get_ticker_tz", lambda self, timeout=10: "Asia/Kolkata")
    return md.YahooProvider(summary_cooldown_seconds=300.0, summary_transient_cooldown_seconds=60.0), calls


def test_sustained_outage_upstream_calls_are_bounded_per_quote(monkeypatch):
    """P2-2: summary AND chart time out. Before the fix one quote cost 12 upstream requests (3 attempts x
    summary + 1m + 5d + ...). Now: the summary once (then its short cooldown), and one 1m probe per attempt."""
    monkeypatch.setattr(md.time, "sleep", lambda s: None)
    prov, calls = _real_yf(monkeypatch, lambda url, params: (_ for _ in ()).throw(TimeoutError("timed out")),
                           summary_exc=TimeoutError("Operation timed out after 30001 ms"))
    q = md.MarketDataService([prov]).get_quote("NSE:RELIANCE", force=True)
    assert q.freshness == "unavailable" and q.selection_trail[0]["outcome"] in ("timeout", "outage")
    assert calls == [("summary", None), ("chart", "1m"), ("chart", "1m"), ("chart", "1m")], calls
    assert prov.is_summary_in_cooldown() is True


def test_summary_timeout_does_not_mask_definitive_unknown_symbol(monkeypatch):
    """P2-2: a summary timeout must not turn Yahoo's definitive chart 404 into a retried 'timeout'."""
    monkeypatch.setattr(md.time, "sleep", lambda s: None)
    not_found = _YfFakeResp(404, {"chart": {"result": None, "error": {
        "code": "Not Found", "description": "No data found, symbol may be delisted"}}})
    prov, calls = _real_yf(monkeypatch, lambda url, params: not_found, summary_exc=TimeoutError("timed out"))
    svc = md.MarketDataService([prov])
    q = svc.get_quote("NSE:NOSUCHCO", force=True)
    assert q.freshness == "unavailable" and q.selection_trail[0]["outcome"] == "no_data"
    assert calls == [("summary", None), ("chart", "1m"), ("chart", "1d")], calls     # one attempt, no retries
    assert prov.health.failures == 0 and prov.health.no_data_queries == 1


def test_summary_transient_cooldown_is_short_and_never_shortens_401_cooldown(monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: now[0])
    prov = md.YahooProvider(summary_cooldown_seconds=300.0, summary_transient_cooldown_seconds=60.0)

    prov.record_summary_transient_failure()
    now[0] = 5059.0
    assert prov.is_summary_in_cooldown() is True
    now[0] = 5061.0
    assert prov.is_summary_in_cooldown() is False            # transient cooldown is short and recovers

    prov.record_summary_unauthorized()                        # 401: blocked until 5361
    now[0] = 5100.0
    prov.record_summary_transient_failure()                   # would end at 5160 -- must not shorten
    now[0] = 5300.0
    assert prov.is_summary_in_cooldown() is True
    now[0] = 5362.0
    assert prov.is_summary_in_cooldown() is False

    off = md.YahooProvider(summary_cooldown_seconds=0.0)      # 0 still disables every cooldown
    off.record_summary_transient_failure()
    off.record_summary_unauthorized()
    assert off.is_summary_in_cooldown() is False


def test_chart_recovers_while_summary_cools_down(monkeypatch):
    """After a summary timeout the next quote goes straight to the chart (1 request) and succeeds."""
    bar_ts = int(time.time()) - 120
    ok = _YfFakeResp(200, {"chart": {"result": [{
        "meta": {"currency": "INR", "symbol": "RELIANCE.NS", "exchangeTimezoneName": "Asia/Kolkata",
                 "instrumentType": "EQUITY", "exchangeName": "NSI", "timezone": "IST", "gmtoffset": 19800,
                 "regularMarketTime": bar_ts, "validRanges": ["1d", "5d"], "dataGranularity": "1m", "range": "1d",
                 "tradingPeriods": [[{"timezone": "IST", "start": bar_ts - 21600, "end": bar_ts + 3600,
                                      "gmtoffset": 19800}]]},
        "timestamp": [bar_ts],
        "indicators": {"quote": [{"open": [1400.0], "high": [1405.0], "low": [1398.0], "close": [1402.5],
                                  "volume": [1000]}]}}], "error": None}})
    prov, calls = _real_yf(monkeypatch, lambda url, params: ok, summary_exc=TimeoutError("timed out"))
    first = prov.fetch_raw(md.resolve_instrument("NSE:RELIANCE"))
    assert first["price"] == 1402.5 and calls == [("summary", None), ("chart", "1m")]
    calls.clear()
    second = prov.fetch_raw(md.resolve_instrument("NSE:RELIANCE"))
    assert second["price"] == 1402.5 and calls == [("chart", "1m")]
    assert _parse_iso(second["source_ts"]) == datetime.fromtimestamp(bar_ts, tz=timezone.utc)


def _parse_iso(s):
    return datetime.fromisoformat(s)


# --------------------------------------------------------------------------- Second review (F1): yfinance degrade warnings

@pytest.mark.parametrize("warning", [
    "Cookie fetch from fc.yahoo.com failed (TimeoutError), continuing without it",
    "Cookie fetch from fc.yahoo.com failed (ConnectionError), continuing without it",
    "Cookie/crumb fetch failed (ConnectTimeout), continuing without crumb",
    "Crumb fetch rate-limited (HTTP 429), continuing without crumb",
])
def test_classifier_ignores_yfinance_cookie_degrade_warnings(warning):
    got = md._classify_yahoo_error(None, [warning, "$NOSUCH.NS: No data found, symbol may be delisted"])
    assert got[:2] == ("no_data", False), got


def test_unreachable_fc_yahoo_does_not_turn_unknown_symbols_into_timeouts(monkeypatch, caplog):
    """F1 (second review): with fc.yahoo.com unreachable, yfinance logs 'Cookie fetch from fc.yahoo.com failed
    (TimeoutError), continuing without it' before every request. That warning made three unknown-symbol lookups
    'timeouts', which opened Yahoo's breaker for every symbol. Faked at the HTTP-session level, so yfinance's real
    cookie/crumb code runs and emits the real warning."""
    import json as _json
    from yfinance import base as yf_base, data as yf_data

    class Resp:
        def __init__(self, status, body):
            self.status_code, self.text = status, body if isinstance(body, str) else _json.dumps(body)
            self.content = self.text.encode()
            self.ok, self.url, self.headers, self.cookies = status < 400, "", {}, {}
            self.reason = "Not Found" if status == 404 else "OK"
        def json(self):
            return _json.loads(self.text)

    bar = int(time.time()) - 120
    def chart(sym):
        if sym.startswith("NOSUCH"):
            return Resp(404, {"chart": {"result": None, "error": {
                "code": "Not Found", "description": "No data found, symbol may be delisted"}}})
        return Resp(200, {"chart": {"result": [{
            "meta": {"currency": "INR", "symbol": sym, "exchangeTimezoneName": "Asia/Kolkata", "instrumentType": "EQUITY",
                     "exchangeName": "NSI", "timezone": "IST", "gmtoffset": 19800, "regularMarketTime": bar,
                     "validRanges": ["1d", "5d"], "dataGranularity": "1m", "range": "1d",
                     "tradingPeriods": [[{"timezone": "IST", "start": bar - 21600, "end": bar + 3600, "gmtoffset": 19800}]]},
            "timestamp": [bar], "indicators": {"quote": [{"open": [3500.0], "high": [3510.0], "low": [3490.0],
                                                         "close": [3505.0], "volume": [100]}]}}], "error": None}})

    requests_seen = []
    class Session:
        cookies, headers = {}, {}
        def _do(self, url=None, **kw):
            requests_seen.append(url)
            if "fc.yahoo.com" in url:
                raise TimeoutError("Operation timed out after 30001 ms")      # fc.yahoo.com unreachable
            if "v8/finance/chart/" in url:
                return chart(url.rsplit("/", 1)[-1])
            return Resp(404, "")                                              # consent pages: no cookie either
        get = post = _do

    yfd = yf_data.YfData()
    for attr, val in (("_session", Session()), ("_crumb", None), ("_cookie", None), ("_cookie_strategy", "basic")):
        monkeypatch.setattr(yfd, attr, val)
    monkeypatch.setattr(yf_data.YfData, "_load_cookie_curlCffi", lambda self: False)
    monkeypatch.setattr(yf_data.YfData, "_save_cookie_curlCffi", lambda self: False)
    monkeypatch.setattr(yf_base.TickerBase, "_get_ticker_tz", lambda self, timeout=10: "Asia/Kolkata")
    monkeypatch.setattr(md.time, "sleep", lambda s: None)

    prov = md.YahooProvider()
    prov.record_summary_unauthorized()                 # Render steady state: chart only
    svc = md.MarketDataService([prov])
    with caplog.at_level(logging.WARNING, logger="yfinance"):
        for sym in ("NSE:NOSUCH1", "NSE:NOSUCH2", "NSE:NOSUCH3"):
            q = svc.get_quote(sym, force=True)
            assert q.freshness == "unavailable" and q.selection_trail[0]["outcome"] == "no_data", q.selection_trail
        good = svc.get_quote("NSE:TCS", force=True)

    assert any("fc.yahoo.com failed" in r.getMessage() for r in caplog.records), "warning not emitted: test is vacuous"
    assert any("fc.yahoo.com" in u for u in requests_seen)
    assert prov.health.failures == 0 and prov.health.no_data_queries == 3 and prov.health.available is True
    assert good.price == 3505.0 and good.selection_trail[0]["outcome"] == "ok"


# --------------------------------------------------------------------------- Finalization pass (N2, N4)

def test_yahoo_provider_default_transient_cooldown_is_60_seconds(monkeypatch):
    """N2: verify production default transient cooldown on YahooProvider() is 60 s."""
    now = [2000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: now[0])
    prov = md.YahooProvider()
    assert prov.summary_transient_cooldown_seconds == 60.0
    assert prov.summary_cooldown_seconds == 300.0

    prov.record_summary_transient_failure()
    now[0] = 2059.0
    assert prov.is_summary_in_cooldown() is True
    now[0] = 2061.0
    assert prov.is_summary_in_cooldown() is False


def test_summary_transient_with_silent_empty_chart_does_not_invoke_fast_info():
    """N4: when summary raises a transient failure and chart probes return empty without logs,
    fast_info must not be invoked and the summary transient failure must surface."""
    prov = md.YahooProvider()
    fast_info_accesses = {"n": 0}
    history_calls = []

    class SilentChartTicker:
        @property
        def info(self):
            raise TimeoutError("summary timed out")

        def history(self, period=None, interval=None):
            history_calls.append((period, interval))
            return pd.DataFrame()

        def get_history_metadata(self):
            return {}

        @property
        def fast_info(self):
            fast_info_accesses["n"] += 1
            return {"last_price": 999.0}

    with patch("yfinance.Ticker", return_value=SilentChartTicker()):
        with pytest.raises(md.ProviderError) as exc_info:
            prov.fetch_raw(md.resolve_instrument("AAPL"))

    assert fast_info_accesses["n"] == 0, "fast_info must not be consulted after a summary transient failure"
    assert history_calls == [("1d", "1m"), ("5d", "1d")]
    assert exc_info.value.kind == "timeout" and exc_info.value.retryable is True
