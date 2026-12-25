"""Final P2 Remediation regression tests:
- F-01 / Section 2: Unified stale-quote, missing/invalid timestamp, threshold, and unknown-freshness enforcement
  on Paper API (/api/v2/paper/order), classic /trade, and CLI (trade.main / execute_trade_decision).
- F-09 / Section 3: London / Yahoo omitted-currency fail-closed enforcement (no currency_hint guessing on orders).
- F-12 / Section 1: Test isolation guarantees repo-root Upstox cache is never mutated by tests.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import config
import market_data
import portfolio_analytics
import trade as trade_cli
import webapp.api_v2 as api_v2
import webapp.app as webapp_app
from trading.brokers.paper_broker import PaperBroker
from trading.trade_executor import execute_trade_decision


def _iso(seconds_ago: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _setup_paper(monkeypatch, tmp_path, state=None):
    p_path = tmp_path / "paper.json"
    p_path.write_text(json.dumps(state or {"cash": 100000.0, "holdings": {}, "avg_price": {}}), encoding="utf-8")
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(p_path))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    api_v2._hits.clear()


def _buy_ensemble(price=150.0, pct=8.0):
    return {
        "final_predicted_price": price * (1.0 + pct / 100.0),
        "current_price": price,
        "predicted_pct_change": pct,
    }


def _sell_ensemble(price=150.0, pct=-8.0):
    return {
        "final_predicted_price": price * (1.0 + pct / 100.0),
        "current_price": price,
        "predicted_pct_change": pct,
    }


def _run_all_three_buy_paths(monkeypatch, sym="MSFT", price=150.0):
    """Execute a BUY across API (/api/v2/paper/order), classic POST /trade, and CLI trade.main().
    Returns (api_tuple, classic_ok, cli_ok)."""
    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    r_api = c.post(
        "/api/v2/paper/order",
        json={"symbol": sym, "side": "BUY", "quantity": 1, "confirm": True},
        headers={"X-CSRF-Token": tok},
    )

    rid = f"p2-classic-{sym}"
    with webapp_app._RESULTS_LOCK:
        webapp_app._RESULTS_CACHE[rid] = {"ticker": sym, "final_ensemble": _buy_ensemble(price)}
    with c.session_transaction() as sess:
        sess["result_id"] = rid
        sess["csrf_token"] = tok
    r_classic = c.post("/trade", data={"mode": "paper", "csrf_token": tok})
    assert r_classic.status_code == 200
    classic_executed = b"EXECUTED" in r_classic.data and b"NOT EXECUTED" not in r_classic.data

    monkeypatch.setattr(sys, "argv", ["trade.py", "--ticker", sym, "--skip-llm"])
    with patch("trade.pipeline.run_pipeline", return_value={"final_ensemble": _buy_ensemble(price)}):
        cli_outcome = trade_cli.main()

    return (r_api.status_code, (r_api.get_json() or {}).get("error")), classic_executed, cli_outcome["executed"]


@pytest.mark.parametrize("case, quote_kwargs", [
    ("explicit_stale", {
        "price": 150.0, "currency": "USD", "freshness": "stale", "is_stale": True,
        "data_type": "delayed", "delay_seconds": 900.0, "source_ts": _iso(100),
    }),
    ("outage_cached", {
        "price": 150.0, "currency": "USD", "freshness": "delayed",
        "data_type": "delayed", "delay_seconds": 900.0, "source_ts": _iso(100),
        "quality_flags": ["served_cached_during_outage"],
    }),
    ("missing_timestamp", {
        "price": 150.0, "currency": "USD", "freshness": "delayed",
        "data_type": "delayed", "delay_seconds": 900.0, "source_ts": None,
    }),
    ("blank_timestamp", {
        "price": 150.0, "currency": "USD", "freshness": "delayed",
        "data_type": "delayed", "delay_seconds": 900.0, "source_ts": "   ",
    }),
    ("invalid_timestamp", {
        "price": 150.0, "currency": "USD", "freshness": "delayed",
        "data_type": "delayed", "delay_seconds": 900.0, "source_ts": "not-a-timestamp",
    }),
    ("future_timestamp", {
        "price": 150.0, "currency": "USD", "freshness": "delayed",
        "data_type": "delayed", "delay_seconds": 900.0,
        "source_ts": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    }),
    ("delayed_beyond_threshold_even_if_marked_delayed", {
        "price": 150.0, "currency": "USD", "freshness": "delayed", "is_stale": False,
        "data_type": "delayed", "delay_seconds": 900.0, "session": "regular",
        "source_ts": _iso(900 + config.DELAYED_STALE_AFTER_SECONDS + 120),
    }),
    ("live_beyond_threshold_even_if_marked_live", {
        "price": 150.0, "currency": "USD", "freshness": "live", "is_stale": False,
        "data_type": "realtime", "provider_entitled_realtime": True,
        "source_ts": _iso(config.LIVE_MAX_AGE_SECONDS + 60),
    }),
    # A recent quote with an unknown delay fills (tests/test_v26_honest_core.py); an old one gets no delay allowance.
    ("unverified_delay_and_too_old", {
        "price": 150.0, "currency": "USD", "freshness": "unverified",
        "data_type": "unknown", "source_ts": _iso(config.DELAYED_STALE_AFTER_SECONDS + 120),
    }),
    ("unknown_freshness", {
        "price": 150.0, "currency": "USD", "freshness": "anything-else",
        "data_type": "unknown", "source_ts": _iso(30),
    }),
    ("unavailable_quote", {
        "price": None, "currency": "USD", "freshness": "unavailable", "source_ts": None,
    }),
])
def test_all_buy_paths_reject_stale_missing_invalid_expired_and_unknown_quotes(monkeypatch, tmp_path, case, quote_kwargs):
    _setup_paper(monkeypatch, tmp_path)

    class _BadSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(provider="stub", symbol=sym, exchange="US/UNSPECIFIED", **quote_kwargs)

    monkeypatch.setattr(market_data, "_service", _BadSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _BadSvc())

    api_res, classic_ok, cli_ok = _run_all_three_buy_paths(monkeypatch, sym="MSFT", price=150.0)
    assert api_res == (409, "no_fresh_quote"), f"{case}: API should reject -> got {api_res}"
    assert classic_ok is False, f"{case}: classic /trade should reject"
    assert cli_ok is False, f"{case}: CLI trade.main() should reject"
    assert PaperBroker.read_only().state["holdings"] == {}


def test_all_buy_paths_accept_fresh_valid_live_and_delayed_quotes_and_preserve_sell_unwinds(monkeypatch, tmp_path):
    # 1. Valid fresh live quote works across API, classic /trade, and CLI trade.main()
    _setup_paper(monkeypatch, tmp_path)

    class _FreshLiveSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(
                provider="rt", symbol=sym, exchange="US/UNSPECIFIED", price=150.0, currency="USD",
                freshness="live", data_type="realtime", provider_entitled_realtime=True,
                source_ts=_iso(3),
            )

    monkeypatch.setattr(market_data, "_service", _FreshLiveSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _FreshLiveSvc())
    api_res, classic_ok, cli_ok = _run_all_three_buy_paths(monkeypatch, sym="MSFT", price=150.0)
    assert api_res == (200, None)
    assert classic_ok is True
    assert cli_ok is True
    assert PaperBroker.read_only().state["holdings"]["MSFT"] > 1

    # 2. Classic & CLI BUY uses the fresh quote price (exec_price) when saved forecast price is older
    _setup_paper(monkeypatch, tmp_path)

    class _UpdatedPriceSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(
                provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=250.0, currency="USD",
                freshness="delayed", data_type="delayed", delay_seconds=900.0, source_ts=_iso(950),
            )

    monkeypatch.setattr(market_data, "_service", _UpdatedPriceSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _UpdatedPriceSvc())
    res_q = execute_trade_decision("MSFT", _buy_ensemble(price=200.0), mode="paper", quantity_override=2, auto_confirm=True, verbose=False)
    assert res_q["executed"] is True
    assert res_q["order_value"] == pytest.approx(500.0)

    # 3. Legitimate SELL unwind still succeeds even when holdings exist in mixed portfolio or quote is delayed
    _setup_paper(monkeypatch, tmp_path, {
        "cash": 5000.0,
        "holdings": {"MSFT": 5, "TCS.NS": 3},
        "avg_price": {"MSFT": 200.0, "TCS.NS": 4000.0},
    })
    res_sell = execute_trade_decision("MSFT", _sell_ensemble(price=250.0), mode="paper", quantity_override=2, auto_confirm=True, verbose=False)
    assert res_sell["executed"] is True
    assert PaperBroker.read_only().state["holdings"]["MSFT"] == 3


def test_f09_yahoo_omitted_currency_never_falls_back_to_gbp_or_usd_hint_for_orders(monkeypatch, tmp_path):
    """F-09 adversarial tests: if Yahoo omits currency (info, 1m, 5d, fast_info) for VOD.L or any symbol,
    MarketDataService does not guess 'GBP', and all BUY paths fail closed."""
    inst_lse = market_data.resolve_instrument("VOD.L")
    yp = market_data.YahooProvider()

    # 1. All four YahooProvider extractors must preserve currency=None when omitted
    raw_info = yp._quote_from_info(inst_lse, {"regularMarketPrice": 75.0, "regularMarketTime": _iso(60)})
    assert raw_info is not None and raw_info["currency"] is None

    mock_t = MagicMock()
    mock_t.info = {}
    mock_t.get_history_metadata.return_value = {"exchangeDataDelayedBy": 15}
    mock_t.history.return_value = pd.DataFrame(
        {"Open": [74.0], "High": [76.0], "Low": [73.5], "Close": [75.0], "Volume": [1000]},
        index=pd.date_range("2026-12-24 10:00", periods=1, tz="Europe/London"),
    )
    with patch("yfinance.Ticker", return_value=mock_t):
        raw_1m = yp.fetch_raw(inst_lse)
    assert raw_1m["currency"] is None

    mock_t2 = MagicMock()
    mock_t2.info = {}
    mock_t2.get_history_metadata.return_value = {}
    mock_t2.history.side_effect = [
        pd.DataFrame(),
        pd.DataFrame(
            {"Open": [74.0], "High": [76.0], "Low": [73.5], "Close": [75.0], "Volume": [1000]},
            index=pd.date_range("2026-12-24", periods=1, tz="Europe/London"),
        ),
    ]
    with patch("yfinance.Ticker", return_value=mock_t2):
        raw_5d = yp.fetch_raw(inst_lse)
    assert raw_5d["currency"] is None

    # 2. MarketDataService._query_one must NOT backfill inst.currency_hint ('GBP') on LSE when omitted
    class _OmittedCurProvider(market_data.QuoteProvider):
        name = "yahoo"
        supplies_realtime = False

        def fetch_raw(self, inst):
            return {
                "price": 75.0, "currency": None, "source_ts": _iso(60),
                "data_type": "delayed", "delay_seconds": 900.0, "session": "regular",
            }

    svc = market_data.MarketDataService([_OmittedCurProvider()])
    q_vod = svc.get_quote("VOD.L", force=True)
    assert q_vod.currency is None
    assert "currency_omitted_by_provider" in q_vod.quality_flags
    assert portfolio_analytics.verified_quote_currency(q_vod) is None

    # 3. Empty portfolio BUY of VOD.L fails closed on ALL 3 entry points when Yahoo omits currency
    _setup_paper(monkeypatch, tmp_path, {"cash": 50000.0, "holdings": {}, "avg_price": {}})
    monkeypatch.setattr(market_data, "_service", svc)
    monkeypatch.setattr(market_data, "get_service", lambda: svc)

    api_res, classic_ok, cli_ok = _run_all_three_buy_paths(monkeypatch, sym="VOD.L", price=75.0)
    assert api_res == (409, "unknown_currency")
    assert classic_ok is False
    assert cli_ok is False
    assert PaperBroker.read_only().state["holdings"] == {}

    # 4. Malformed lowercase currency ("usd") fails closed on ALL 3 entry points too
    class _BadCurSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(
                provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=200.0,
                currency="usd", freshness="delayed", data_type="delayed", delay_seconds=900.0,
                source_ts=_iso(60),
            )

    monkeypatch.setattr(market_data, "_service", _BadCurSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _BadCurSvc())
    api_bad, classic_bad, cli_bad = _run_all_three_buy_paths(monkeypatch, sym="AAPL", price=200.0)
    assert api_bad == (409, "unknown_currency")
    assert classic_bad is False
    assert cli_bad is False

    # 5. Verified GBP / GBp LSE quotes remain preserved and never mix GBp with GBP
    class _VerifiedLseSvc:
        def get_quote(self, sym, force=False):
            y = market_data.resolve_instrument(sym).yahoo_symbol
            ccy = "GBp" if y in ("VOD.L", "BP.L") else "GBP"
            return market_data.Quote(
                provider="stub", symbol=y, exchange="LSE", price=80.0, currency=ccy,
                freshness="delayed", data_type="delayed", delay_seconds=900.0, source_ts=_iso(60),
            )

    monkeypatch.setattr(market_data, "_service", _VerifiedLseSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _VerifiedLseSvc())
    api_ok, classic_v_ok, cli_v_ok = _run_all_three_buy_paths(monkeypatch, sym="VOD.L", price=80.0)
    assert api_ok == (200, None) and classic_v_ok is True and cli_v_ok is True
    # Mixing GBP ETF while holding GBp VOD.L must still refuse
    api_mix, classic_mix, cli_mix = _run_all_three_buy_paths(monkeypatch, sym="ISF.L", price=80.0)
    assert api_mix == (409, "mixed_currency")
    assert classic_mix is False and cli_mix is False


def test_upstox_cache_path_is_isolated_during_pytest():
    from data_sources import upstox_source
    root_cache = (Path(__file__).resolve().parent.parent / ".upstox_instruments_cache_NSE.json").resolve()
    assert Path(upstox_source.INSTRUMENT_CACHE_PATH).resolve() != root_cache
