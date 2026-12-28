"""Sprint 6: research workspace -- fundamentals normalisation, notes, theses, history, snapshots, watchlist research
status, comparison and the /api/v2/research routes.

Offline and isolated: fundamentals come from fake yfinance tickers (fundamentals._Ticker.factory), daily bars from a fake
yfinance download, every store lives in tmp_path (tests/conftest.py). No broker, portfolio, AI-spend or live-order state
is read or written.
"""
import json
import os
import re
import sys
import threading
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import config                                # noqa: E402
import fundamentals as fu                    # noqa: E402
import json_store                            # noqa: E402
import market_data as md                     # noqa: E402
import research_store as rs                  # noqa: E402
import research_workspace as rw              # noqa: E402
import screener as sc                        # noqa: E402
import workstation_backup as wb              # noqa: E402
from tests.v17_helpers import fixture_bars   # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


# ================================================================================================= fakes
def stmt(cols):
    """{period: {row: value}} -> a yfinance-shaped statement frame (rows x period columns)."""
    rows = sorted({r for c in cols.values() for r in c})
    return pd.DataFrame({pd.Timestamp(p): [cols[p].get(r, np.nan) for r in rows] for p in cols}, index=rows)


def actions(last="2026-11-20", close=50.0, dividends=None, splits=None, days=300):
    idx = pd.bdate_range(end=last, periods=days)
    df = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1000.0,
                       "Dividends": 0.0, "Stock Splits": 0.0}, index=idx)
    for d, v in (dividends or {}).items():
        df.loc[pd.Timestamp(d), "Dividends"] = v
    for d, v in (splits or {}).items():
        df.loc[pd.Timestamp(d), "Stock Splits"] = v
    return df.sort_index()


def equity_spec(**over):
    spec = {
        "info": {"quoteType": "EQUITY", "longName": "Example Corp", "fullExchangeName": "NasdaqGS", "sector": "Technology",
                 "industry": "Software", "country": "United States", "currency": "USD", "financialCurrency": "USD",
                 "marketCap": 2000.0, "sharesOutstanding": 100.0, "forwardPE": 18.0, "dividendYield": 1.9,
                 "payoutRatio": 0.2, "trailingEps": 1.0, "lastSplitDate": 1598832000, "lastSplitFactor": "4:1",
                 "earningsTimestamp": 1793653200, "earningsTimestampStart": 1801170000,
                 "longBusinessSummary": "Makes software. <script>alert(1)</script>"},
        "income_ttm": stmt({"2026-09-30": {"TotalRevenue": 1000.0, "GrossProfit": 400.0, "OperatingIncome": 250.0,
                                           "NetIncomeCommonStockholders": 100.0, "DilutedEPS": 1.0, "EBITDA": 200.0}}),
        "income_annual": stmt({"2026-09-30": {"TotalRevenue": 950.0, "DilutedEPS": 2.0},
                               "2025-09-30": {"TotalRevenue": 800.0, "DilutedEPS": 1.6},
                               "2024-09-30": {"TotalRevenue": 700.0, "DilutedEPS": 1.2}}),
        "income_quarterly": stmt({"2026-09-30": {"TotalRevenue": 260.0}, "2026-06-30": {"TotalRevenue": 250.0},
                                  "2026-03-31": {"TotalRevenue": 240.0}, "2025-12-31": {"TotalRevenue": 250.0},
                                  "2025-09-30": {"TotalRevenue": 200.0}}),
        "balance_annual": stmt({"2025-09-30": {"TotalAssets": 900.0}}),
        "balance_quarterly": stmt({"2026-09-30": {"TotalAssets": 1000.0, "TotalLiabilitiesNetMinorityInterest": 600.0,
                                                  "CashAndCashEquivalents": 80.0,
                                                  "CashCashEquivalentsAndShortTermInvestments": 100.0,
                                                  "TotalDebt": 300.0, "StockholdersEquity": 400.0}}),
        "cashflow_ttm": stmt({"2026-09-30": {"OperatingCashFlow": 150.0, "CapitalExpenditure": -30.0}}),
        "cashflow_annual": stmt({"2026-09-30": {"OperatingCashFlow": 140.0}}),
        "actions": actions(dividends={"2026-02-10": 0.5, "2026-08-10": 0.5, "2025-08-11": 0.4},
                           splits={"2025-06-10": 2.0}, days=400),
    }
    spec.update(over)
    return spec


class FakeTicker:
    def __init__(self, sym, spec, calls):
        self.sym, self.spec, self.calls = sym, spec, calls

    def _get(self, part):
        self.calls.append((self.sym, part))
        v = self.spec.get(part)
        if isinstance(v, BaseException):
            raise v
        if callable(v):
            return v()
        return v

    @property
    def info(self):
        return self._get("info") or {}

    def history(self, period=None, interval=None, actions=None, auto_adjust=None):
        assert period == "5y" and interval == "1d" and actions is True and auto_adjust is False
        return self._get("actions")

    def get_income_stmt(self, freq):
        return self._get({"trailing": "income_ttm", "yearly": "income_annual", "quarterly": "income_quarterly"}[freq])

    def get_balance_sheet(self, freq):
        return self._get({"yearly": "balance_annual", "quarterly": "balance_quarterly"}[freq])

    def get_cashflow(self, freq):
        return self._get({"trailing": "cashflow_ttm", "yearly": "cashflow_annual"}[freq])

    def get_history_metadata(self):
        class Meta:                                    # yfinance's HistoryMetadata is dict-like, not a dict
            def __init__(self, d):
                self._d = d

            def get(self, k, default=None):
                return self._d.get(k, default)
        return Meta(self.spec.get("meta") or {})

    def get_valuation_measures(self, freq="quarterly", periods=5):
        assert freq == "trailing"
        return self._get("valuation")

    def reporting_currency(self):
        return self._get("currency_probe")


def refused(code=401, desc="Invalid Crumb"):
    """Simulates yfinance swallowing an HTTP error from the summary service: it logs the error and returns {}."""
    def f():
        import logging as _lg
        _lg.getLogger("yfinance").error(
            f'HTTP Error {code}: {{"finance":{{"result":null,"error":{{"code":"Unauthorized","description":"{desc}"}}}}}}'
            if code in (401, 403) else
            f'HTTP Error {code}: {{"quoteSummary":{{"result":null,"error":{{"code":"Not Found","description":"{desc}"}}}}}}')
        return {"trailingPegRatio": None}
    return f


def valuation(mcap=2000.0, fpe=18.0, date="11/23/2026"):
    return pd.DataFrame({"Current": [mcap, fpe], date: [mcap, fpe]}, index=["Market Cap", "Forward P/E"])


def degraded(spec, code=401, meta=None, probe="USD", val=None):
    """The same instrument as seen from a host whose summary request is refused (the Render failure)."""
    out = {k: v for k, v in spec.items() if k != "info"}
    out["info"] = refused(code)
    out["meta"] = meta or {"instrumentType": "EQUITY", "currency": spec["info"].get("currency"),
                           "longName": spec["info"].get("longName"), "fullExchangeName": "NasdaqGS"}
    out["valuation"] = val if val is not None else valuation()
    out["currency_probe"] = probe
    return out


class YFRateLimitError(Exception):
    pass


@pytest.fixture
def prov(monkeypatch):
    state = {"specs": {}, "calls": []}
    fu.clear_cache()

    def factory(sym):
        if sym not in state["specs"]:
            return FakeTicker(sym, {"info": {"trailingPegRatio": None}}, state["calls"])
        return FakeTicker(sym, state["specs"][sym], state["calls"])
    monkeypatch.setattr(fu._Ticker, "factory", staticmethod(factory))
    yield state
    fu.clear_cache()


def frame(closes, end="2026-11-20"):
    idx = pd.bdate_range(end=end, periods=len(closes))
    c = np.asarray(closes, float)
    return pd.DataFrame({"Open": c, "High": c * 1.001, "Low": c * 0.999, "Close": c, "Volume": 1_000_000.0}, index=idx)


@pytest.fixture
def svc(monkeypatch, tmp_path):
    import data_sources.yfinance_source as ys
    from data_sources.base import DataSourceError
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    state = {"calls": [], "frames": {}, "errors": {}, "default": frame(list(fixture_bars(260, seed=1)["Close"]))}

    def fake_fetch(ticker, period, interval, max_retries=None, timeout=None, keep_tz=False):
        state["calls"].append(ticker)
        if ticker in state["errors"]:
            raise DataSourceError(state["errors"][ticker])
        return state["frames"].get(ticker, state["default"]).copy()
    monkeypatch.setattr(ys, "fetch", fake_fetch)
    service = md.MarketDataService([])
    monkeypatch.setattr(md, "_service", service)
    state["svc"] = service
    return state


@pytest.fixture
def client(svc, prov):
    import app as webapp
    from webapp import api_v2
    api_v2._hits.clear()
    c = webapp.app.test_client()
    c.environ_base["HTTP_X_CSRF_TOKEN"] = c.get("/api/v2/meta").get_json()["csrf_token"]
    return c


def build(sym, spec, prov):
    prov["specs"][md.resolve_instrument(sym).yahoo_symbol] = spec
    inst = md.resolve_instrument(sym)
    return fu.build(inst, fu.fetch_raw(inst), now=NOW)


def M(payload, mid):
    m = fu.metric(payload, mid)
    assert m is not None, mid
    return m


# ================================================================================================= fundamentals
def test_equity_metrics_units_periods_and_formulas(prov):
    f = build("EXM", equity_spec(), prov)
    assert f["status"] == "ok" and f["asset_type"] == "EQUITY" and f["currency"]["consistent"] is True
    rev = M(f, "revenue")
    assert rev["value"] == 1000.0 and rev["unit"] == "money" and rev["currency"] == "USD" and rev["basis"] == "ttm"
    assert rev["period_end"] == "2026-09-30" and "TotalRevenue" in rev["source"] and rev["kind"] == "reported"
    assert M(f, "gross_margin")["value"] == pytest.approx(40.0) and M(f, "gross_margin")["kind"] == "computed"
    assert M(f, "operating_margin")["value"] == pytest.approx(25.0)
    assert M(f, "net_margin")["value"] == pytest.approx(10.0)
    pe = M(f, "pe_ttm")
    assert pe["value"] == pytest.approx(20.0) and pe["unit"] == "ratio" and "market capitalisation" in pe["formula"]
    assert M(f, "ps_ttm")["value"] == pytest.approx(2.0)
    assert M(f, "pb")["value"] == pytest.approx(5.0) and M(f, "pb")["basis"] == "point_in_time"
    ev = M(f, "enterprise_value")
    assert ev["value"] == pytest.approx(2000 + 300 - 100) and ev["kind"] == "computed"
    assert M(f, "ev_ebitda")["value"] == pytest.approx(2200 / 200)
    fwd = M(f, "pe_forward")
    assert fwd["value"] == 18.0 and fwd["basis"] == "forward" and fwd["kind"] == "provider_estimate"
    # balance sheet: newest of quarterly (2026-09-30) and annual (2025-09-30)
    assert M(f, "total_debt")["period_end"] == "2026-09-30" and "quarterly" in M(f, "total_debt")["source"]
    # free cash flow is computed (no provider row) and says so
    fcf = M(f, "free_cash_flow")
    assert fcf["value"] == 120.0 and fcf["kind"] == "computed" and "capital expenditure" in fcf["formula"]
    assert f["periods"]["income_basis"] == "ttm" and f["periods"]["balance"] == "2026-09-30"
    assert "not as they were known on past dates" in f["disclaimer"]


def test_growth_uses_same_frequency_and_consecutive_periods(prov):
    f = build("EXM", equity_spec(), prov)
    g = M(f, "revenue_growth_annual")
    assert g["value"] == pytest.approx((950 / 800 - 1) * 100) and g["basis"] == "annual"
    assert "2026-09-30" in g["formula"] and "2025-09-30" in g["formula"]
    assert M(f, "revenue_growth_quarter_yoy")["value"] == pytest.approx(30.0)
    assert M(f, "eps_growth_annual")["value"] == pytest.approx(25.0)


def test_period_mismatch_is_never_bridged(prov):
    spec = equity_spec(income_annual=stmt({"2026-09-30": {"TotalRevenue": 950.0}, "2024-09-30": {"TotalRevenue": 700.0}}),
                       income_quarterly=stmt({"2026-09-30": {"TotalRevenue": 260.0}, "2026-06-30": {"TotalRevenue": 250.0}}))
    f = build("EXM", spec, prov)
    for mid in ("revenue_growth_annual", "revenue_growth_quarter_yoy"):
        m = M(f, mid)
        assert m["status"] == "unavailable" and m["value"] is None and "never bridged" in m["reason"]


def test_negative_earnings_and_equity_are_not_meaningful(prov):
    spec = equity_spec(
        income_ttm=stmt({"2026-09-30": {"TotalRevenue": 1000.0, "NetIncomeCommonStockholders": -50.0, "EBITDA": -10.0,
                                        "DilutedEPS": -0.5}}),
        income_annual=stmt({"2026-09-30": {"TotalRevenue": 950.0, "DilutedEPS": -0.4},
                            "2025-09-30": {"TotalRevenue": 800.0, "DilutedEPS": -0.6}}),
        balance_quarterly=stmt({"2026-09-30": {"StockholdersEquity": -20.0, "TotalDebt": 10.0,
                                               "CashAndCashEquivalents": 5.0}}))
    spec["info"] = dict(spec["info"], forwardPE=-7.0)
    f = build("EXM", spec, prov)
    for mid in ("pe_ttm", "ev_ebitda", "pb", "pe_forward", "eps_growth_annual"):
        m = M(f, mid)
        assert m["status"] == "not_meaningful" and m["value"] is None and m["reason"], mid
    assert M(f, "net_margin")["value"] == pytest.approx(-5.0)          # a negative margin is a real value


def test_zero_revenue_and_zero_dividends(prov):
    spec = equity_spec(income_ttm=stmt({"2026-09-30": {"TotalRevenue": 0.0, "GrossProfit": 0.0,
                                                       "NetIncomeCommonStockholders": 10.0}}),
                       actions=actions(dividends={}))
    f = build("EXM", spec, prov)
    assert M(f, "revenue")["value"] == 0.0 and M(f, "revenue")["status"] == "ok"     # a reported zero stays zero
    assert M(f, "gross_margin")["status"] == "not_meaningful"
    assert M(f, "ps_ttm")["status"] == "not_meaningful"
    d = M(f, "dividends_ttm")
    assert d["value"] == 0 and d["status"] == "ok" and "No dividend events" in d["note"]
    assert M(f, "last_dividend")["status"] == "unavailable"


def test_missing_rows_are_unavailable_not_zero_bank_case(prov):
    spec = equity_spec(income_ttm=stmt({"2026-03-31": {"TotalRevenue": 500.0, "NetIncomeCommonStockholders": 100.0}}))
    spec["info"] = dict(spec["info"], grossMargins=0.0, sector="Financial Services")
    f = build("BANK", spec, prov)
    gp, gm = M(f, "gross_profit"), M(f, "gross_margin")
    assert gp["value"] is None and gp["status"] == "unavailable" and "banks" in gp["reason"]
    assert gm["value"] is None and gm["status"] == "unavailable"
    assert M(f, "net_margin")["value"] == pytest.approx(20.0)


def test_missing_fundamentals_equity_without_statements(prov):
    spec = {"info": equity_spec()["info"], "actions": actions()}
    f = build("EXM", spec, prov)
    assert f["status"] == "partial"
    assert any("no financial statements" in w for w in f["warnings"])
    assert M(f, "revenue")["status"] == "unavailable" and M(f, "revenue")["reason"]
    assert M(f, "pe_ttm")["status"] == "unavailable" and M(f, "market_cap")["value"] == 2000.0


def test_stale_periods_are_flagged(prov):
    spec = equity_spec()
    inst = md.resolve_instrument("EXM")
    prov["specs"]["EXM"] = spec
    f = fu.build(inst, fu.fetch_raw(inst), now=datetime(2027, 9, 1, tzinfo=UTC))
    text = " ".join(f["warnings"])
    assert "trailing-twelve-month income period ends 2026-09-30" in text and "days ago" in text
    assert "balance sheet period ends 2026-09-30" in text
    fresh = build("EXM", spec, prov)
    assert not any("days ago" in w for w in fresh["warnings"])


def test_currency_mismatch_withholds_ratios_and_normalises_minor_units(prov):
    spec = equity_spec()
    spec["info"] = dict(spec["info"], currency="GBp", financialCurrency="EUR")
    f = build("VODX.L", spec, prov)
    assert f["currency"] == {"trading": "GBp", "reporting": "EUR", "consistent": False, "note": f["currency"]["note"]}
    for mid in ("pe_ttm", "pb", "ps_ttm", "ev_ebitda", "enterprise_value", "pe_forward", "dividend_yield_forward"):
        m = M(f, mid)
        assert m["status"] == "withheld" and m["value"] is None and "GBp" in m["reason"] and "EUR" in m["reason"], mid
    assert M(f, "market_cap")["currency"] == "GBP"                    # pence -> pounds, as the provider reports it
    assert M(f, "revenue")["currency"] == "EUR" and M(f, "revenue")["value"] == 1000.0
    assert any("1/100 of GBP" in w for w in f["warnings"])
    # the trailing dividend yield uses ONE series (dividends and close in the same units), so it stays available
    assert M(f, "dividend_yield_ttm")["status"] == "ok"


def test_unknown_reporting_currency_withholds_ratios(prov):
    spec = equity_spec()
    spec["info"] = {k: v for k, v in spec["info"].items() if k != "financialCurrency"}
    f = build("EXM", spec, prov)
    assert M(f, "pe_ttm")["status"] == "withheld" and "does not state" in M(f, "pe_ttm")["reason"]


def test_corporate_actions_and_trailing_dividends(prov):
    spec = equity_spec(actions=actions(last="2026-11-20", close=50.0,
                                       dividends={"2026-02-10": 0.5, "2026-08-10": 0.5, "2025-08-11": 0.4},
                                       splits={"2025-06-10": 2.0, "2023-03-01": 0.25}, days=1000))
    f = build("EXM", spec, prov)
    d, y = M(f, "dividends_ttm"), M(f, "dividend_yield_ttm")
    assert d["value"] == pytest.approx(1.0) and d["period_end"] == "2026-11-20"   # 2025-08-11 is outside 12 months
    assert y["value"] == pytest.approx(2.0) and "same series" in y["formula"]
    assert M(f, "last_dividend")["value"] == 0.5 and M(f, "last_dividend")["period_end"] == "2026-08-10"
    ca = f["corporate_actions"]
    assert {"date": "2025-06-10", "ratio": "2:1"} in ca["splits"] and {"date": "2023-03-01", "ratio": "1:4"} in ca["splits"]
    assert ca["last_split"] == {"date": "2020-08-31", "ratio": "4:1"} and ca["dividend_events_5y"] == 3
    assert "adjusted" in ca["note"]


def test_eps_falls_back_to_provider_trailing_eps_with_label(prov):
    spec = equity_spec(income_ttm=stmt({"2026-09-30": {"TotalRevenue": 1000.0, "NetIncomeCommonStockholders": 100.0}}))
    eps = M(build("EXM", spec, prov), "eps_diluted")
    assert eps["value"] == 1.0 and eps["kind"] == "provider_computed" and "provider" in eps["source"]


def test_invalid_and_unknown_symbols(prov):
    with pytest.raises(md.InvalidSymbol):
        fu.get("bad symbol!")
    f = fu.get("ZZZZQX")
    assert f["status"] == "no_data" and "has no data for ZZZZQX" in f["message"]
    # an empty summary is not taken as proof: the chart service is asked once; statements are never requested
    assert prov["calls"] == [("ZZZZQX", "info"), ("ZZZZQX", "actions")]
    assert f["diagnostics"]["summary_service"] == "empty"


def test_funds_and_indices_request_only_what_they_need(prov):
    prov["specs"]["SPYX"] = {"info": {"quoteType": "ETF", "longName": "Example ETF", "currency": "USD",
                                      "netExpenseRatio": 0.0945, "totalAssets": 796865200128.0},
                             "actions": actions(dividends={"2026-06-20": 1.5})}
    prov["specs"]["^NSEI"] = {"info": {"quoteType": "INDEX", "longName": "NIFTY 50", "currency": "INR"}}
    etf = fu.get("SPYX")
    assert [s["id"] for s in etf["sections"]] == ["profile", "fund", "dividends"]
    er, ta = M(etf, "expense_ratio"), M(etf, "total_assets_fund")
    assert er["value"] == 0.0945 and er["unit"] == "percent" and "as-of date" in er["note"]
    assert ta["value"] == 796865200128.0 and ta["currency"] == "USD"
    assert sorted(p for _, p in prov["calls"]) == ["actions", "info"]
    assert any("not reported for funds" in w for w in etf["warnings"])
    prov["calls"].clear()
    idx = fu.get("^NSEI")
    assert [s["id"] for s in idx["sections"]] == ["profile"] and prov["calls"] == [("^NSEI", "info")]


def test_provider_errors_are_isolated_per_part(prov):
    spec = equity_spec(balance_quarterly=RuntimeError("upstream 500 at C:\\Users\\someone\\x.py token=abc123"))
    f = build("EXM", spec, prov)
    assert f["parts"]["balance_quarterly"] == "error" and f["parts"]["income_ttm"] == "ok"
    assert any("balance quarterly" in w for w in f["warnings"])
    assert M(f, "total_debt")["period_end"] == "2025-09-30" or M(f, "total_assets")["period_end"] == "2025-09-30"
    blob = json.dumps(f)
    assert "someone" not in blob and "abc123" not in blob


def all_limited():
    rl = YFRateLimitError("Too Many Requests. Rate limited.")
    return {k: rl for k in ("info", "actions", "income_ttm", "income_annual", "income_quarterly", "balance_annual",
                            "balance_quarterly", "cashflow_ttm", "cashflow_annual", "valuation", "currency_probe")}


def test_partial_rate_limit_degrades_with_a_warning(prov):
    prov["specs"]["EXM"] = equity_spec(income_ttm=YFRateLimitError("Too Many Requests. Rate limited."))
    f = fu.get("EXM")
    assert f["status"] == "ok" and f["parts"]["income_ttm"] == "error"
    assert any("income ttm" in w for w in f["warnings"]) and M(f, "revenue")["basis"] == "annual"


def test_rate_limit_raises_and_is_negatively_cached(prov):
    prov["specs"]["EXM"] = all_limited()
    with pytest.raises(md.RateLimited):
        fu.get("EXM")
    n = len(prov["calls"])
    with pytest.raises(md.RateLimited, match="not retried"):
        fu.get("EXM")
    assert len(prov["calls"]) == n                                     # no new upstream request


def test_cache_and_single_flight(prov):
    prov["specs"]["EXM"] = equity_spec()
    gate = threading.Event()
    spec = prov["specs"]["EXM"]
    orig = spec["info"]
    spec["info"] = lambda: (gate.wait(5), orig)[1]
    out = []
    ts = [threading.Thread(target=lambda: out.append(fu.get("EXM"))) for _ in range(4)]
    for t in ts:
        t.start()
    gate.set()
    for t in ts:
        t.join(10)
    assert len(out) == 4 and sum(1 for _, p in prov["calls"] if p == "info") == 1
    again = fu.get("EXM")
    assert again["from_cache"] is True and sum(1 for _, p in prov["calls"] if p == "info") == 1
    assert fu.cached("EXM")["from_cache"] is True and fu.cached("OTHER") is None


def test_business_summary_is_bounded_plain_text(prov):
    spec = equity_spec()
    spec["info"] = dict(spec["info"], longBusinessSummary="x" * 5000)
    s = M(build("EXM", spec, prov), "summary")["value"]
    assert len(s) <= fu.SUMMARY_MAX_CHARS


# ================================================================================================= summary failures
@pytest.mark.parametrize("msg,exc,state,status", [
    ('HTTP Error 401: {"finance":{"result":null,"error":{"code":"Unauthorized","description":"Invalid Crumb"}}}', None,
     "unauthorized", 401),
    ('HTTP Error 404: {"quoteSummary":{"result":null,"error":{"code":"Not Found","description":"Quote not found"}}}',
     None, "not_found", 404),
    ("HTTP Error 429: Too Many Requests", None, "rate_limited", 429),
    ("HTTP Error 503: Service Unavailable", None, "server_error", 503),
    ("HTTP Error 418: teapot", None, "http_error", 418),
    (None, ConnectionError("connection reset"), "network_error", None),
    (None, ValueError("Expecting value: line 1"), "parse_error", None),
    (None, None, "empty", None),
])
def test_summary_failures_are_classified(msg, exc, state, status):
    c = fu.classify_summary({"trailingPegRatio": None}, [msg] if msg else [], exc)
    assert c["state"] == state and c["http_status"] == status
    text = fu.describe_summary(c)
    assert "http" not in text.lower().replace("http ", "") and "crumb=" not in text
    assert fu.classify_summary({"quoteType": "EQUITY", "longName": "X"}, [msg or ""], None)["state"] == "ok"


def test_summary_text_never_keeps_urls_or_crumbs():
    c = fu.classify_summary({}, ['HTTP Error 401: {"finance":{"error":{"code":"Unauthorized","description":'
                                 '"Invalid Crumb https://query2.finance.yahoo.com/v10/x?crumb=abc123secret"}}}'], None)
    assert "abc123secret" not in json.dumps(c) and "query2" not in json.dumps(c) and c["state"] == "unauthorized"


def test_refused_summary_uses_other_services_not_no_data(prov):
    """The Render failure: the summary is refused (HTTP 401) while chart and statement services work."""
    prov["specs"]["EXM"] = degraded(equity_spec())
    f = fu.get("EXM")
    assert f["status"] == "ok" and f["name"] == "Example Corp" and f["asset_type"] == "EQUITY"
    d = f["diagnostics"]
    assert d["fallback"] is True and d["summary_service"] == "unauthorized" and d["http_status"] == 401
    assert "refused the request" in f["warnings"][0] and "HTTP 401" in f["warnings"][0]
    mc = M(f, "market_cap")
    assert mc["value"] == 2000.0 and mc["period_end"] == "2026-11-23" and "valuation measures" in mc["source"]
    assert M(f, "revenue")["value"] == 1000.0 and M(f, "pe_ttm")["value"] == pytest.approx(20.0)
    assert M(f, "financial_currency")["value"] == "USD" and "statement values" in M(f, "financial_currency")["source"]
    for mid in ("sector", "industry", "summary", "shares_outstanding", "payout_ratio", "next_earnings", "pe_forward"):
        m = M(f, mid)
        assert m["status"] == "unavailable" and "company-summary service refused" in m["reason"], mid
    assert M(f, "dividend_yield_ttm")["status"] == "ok" and M(f, "dividends_ttm")["currency"] == "USD"
    assert fu._cache.get(fu._key(md.resolve_instrument("EXM")))[0]["diagnostics"]["fallback"] is True


def test_refused_summary_with_mismatched_or_unknown_reporting_currency_withholds_ratios(prov):
    spec = equity_spec()
    spec["info"] = dict(spec["info"], currency="GBp")
    prov["specs"]["VX.L"] = degraded(spec, meta={"instrumentType": "EQUITY", "currency": "GBp", "longName": "VX plc"},
                                     probe="EUR")
    f = fu.get("VX.L")
    assert M(f, "pe_ttm")["status"] == "withheld" and "EUR" in M(f, "pe_ttm")["reason"]
    assert M(f, "market_cap")["currency"] == "GBP"
    prov["specs"]["UNK"] = degraded(equity_spec(), probe=None)
    g = fu.get("UNK")
    assert M(g, "pe_ttm")["status"] == "withheld" and "does not state" in M(g, "pe_ttm")["reason"]


def test_refused_summary_for_a_fund_uses_chart_metadata(prov):
    prov["specs"]["SPYX"] = {"info": refused(401), "meta": {"instrumentType": "ETF", "currency": "USD", "longName": "Ex ETF"},
                             "actions": actions(dividends={"2026-06-20": 1.5})}
    f = fu.get("SPYX")
    assert [s["id"] for s in f["sections"]] == ["profile", "fund", "dividends"]
    assert M(f, "expense_ratio")["status"] == "unavailable" and "refused" in M(f, "expense_ratio")["reason"]
    assert M(f, "dividends_ttm")["status"] == "ok"
    assert sorted(p for _, p in prov["calls"]) == ["actions", "info"]


def test_not_found_summary_but_known_to_the_chart_service_is_not_unknown(prov):
    prov["specs"]["EXM"] = degraded(equity_spec(), code=404)
    f = fu.get("EXM")
    assert f["status"] == "ok" and f["diagnostics"]["summary_service"] == "not_found"


def test_all_services_failing_is_an_error_not_no_data(prov, client):
    prov["specs"]["DOWN"] = {"info": refused(401), "actions": ConnectionError("connection reset by peer")}
    with pytest.raises(md.ProviderError) as e:
        fu.get("DOWN")
    assert e.value.kind == "provider_unavailable" and "no data" not in str(e.value).lower()
    fu.clear_cache()
    r = client.get("/api/v2/research/fundamentals?symbol=DOWN")
    assert r.status_code == 502 and r.get_json()["error"] == "data_unavailable" and "refused" in r.get_json()["message"]


def test_fund_fact_units_and_bounds(prov):
    prov["specs"]["ODD"] = {"info": {"quoteType": "ETF", "longName": "Odd", "currency": "GBp", "netExpenseRatio": 12.0,
                                     "totalAssets": 5e9}, "actions": actions()}
    f = fu.get("ODD")
    assert M(f, "expense_ratio")["status"] == "unavailable" and "outside 0-5%" in M(f, "expense_ratio")["reason"]
    assert M(f, "total_assets_fund")["status"] == "unavailable" and "minor currency" in M(f, "total_assets_fund")["reason"]


def test_fetch_log_line_is_sanitised(prov):
    import logging
    prov["specs"]["EXM"] = degraded(equity_spec())
    captured: list[str] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record):
            if record.name == "stockpred.fundamentals":
                captured.append(record.getMessage())

    lg = logging.getLogger("stockpred.fundamentals")
    handler = _CaptureHandler()
    lg.addHandler(handler)
    try:
        fu.get("EXM")
    finally:
        lg.removeHandler(handler)
    assert len(captured) == 1 and "summary=unauthorized" in captured[0] and "http=401" in captured[0] and "fallback=True" in captured[0]
    assert "crumb" not in captured[0].lower() and "yahoo.com" not in captured[0]


# ================================================================================================= notes
def test_note_lifecycle_timestamps_revisions_versions():
    n = rs.create_note("nse:tcs", "  Q3 review ", "Margins held.\r\nWatch attrition.", ["q3", "Margins"])
    assert n["symbol"] == "NSE:TCS" and n["title"] == "Q3 review" and n["body"] == "Margins held.\nWatch attrition."
    assert n["tags"] == ["q3", "margins"] and n["revision"] == 1 and n["created_at"] == n["updated_at"]
    for i in range(5):
        n = rs.update_note(n["id"], {"body": f"v{i}"}, n["revision"])
    assert n["revision"] == 6 and n["edits"] == 5 and n["previous_versions"] == rs.NOTE_VERSIONS_KEPT
    full = rs.get_note(n["id"], versions=True)
    assert [v["body"] for v in full["versions"]] == ["v3", "v2", "v1"]
    unchanged = rs.update_note(n["id"], {"body": "v4"}, n["revision"])
    assert unchanged["revision"] == 6                                 # no-op edit writes nothing new
    assert rs.delete_note(n["id"], 6) == {"deleted": n["id"]}
    with pytest.raises(json_store.NotFound):
        rs.get_note(n["id"])


def test_note_concurrent_edit_conflicts_and_nothing_is_overwritten():
    n = rs.create_note("AAPL", None, "first")
    a = rs.update_note(n["id"], {"body": "tab A"}, 1)
    with pytest.raises(json_store.Conflict):
        rs.update_note(n["id"], {"body": "tab B"}, 1)
    with pytest.raises(json_store.StoreError) as e:
        rs.update_note(n["id"], {"body": "no revision"}, None)
    assert e.value.code == "revision_required"
    with pytest.raises(json_store.Conflict):
        rs.delete_note(n["id"], 1)
    assert rs.get_note(n["id"])["body"] == "tab A" and a["revision"] == 2


def test_parallel_creates_are_all_kept():
    errs = []

    def work(i):
        try:
            rs.create_note("AAPL", f"t{i}", f"body {i}")
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert not errs and rs.list_notes("AAPL")["total"] == 12


@pytest.mark.parametrize("kw,code", [
    ({"body": ""}, "invalid_input"), ({"body": "x" * (rs.NOTE_MAX + 1)}, "too_long"),
    ({"body": "ok", "title": "t" * 121}, "too_long"), ({"body": "bad\x00char"}, "invalid_input"),
    ({"body": "ok", "tags": ["Has Space"]}, "invalid_input"), ({"body": "ok", "tags": ["a"] * 9}, "invalid_input"),
    ({"body": 42}, "invalid_input"), ({"body": "zero\u200bwidth"}, "invalid_input"),
])
def test_note_input_validation(kw, code):
    with pytest.raises(json_store.StoreError) as e:
        rs.create_note("AAPL", kw.get("title"), kw.get("body"), kw.get("tags"))
    assert e.value.code == code
    assert rs.list_notes()["total"] == 0


def test_note_invalid_symbol():
    with pytest.raises(json_store.StoreError):
        rs.create_note("not a symbol!", None, "x")


def test_note_search_and_filters():
    rs.create_note("AAPL", "Services", "Recurring revenue growth", ["services"])
    rs.create_note("MSFT", "Cloud", "Azure growth", [])
    rs.create_note("AAPL", None, "Hardware cycle", ["hw"])
    assert rs.list_notes("AAPL")["total"] == 2
    assert [n["title"] for n in rs.list_notes(q="GROWTH")["notes"]] in (["Cloud", "Services"], ["Services", "Cloud"])
    assert rs.list_notes(q="hw")["total"] == 1 and rs.list_notes(q="msft")["total"] == 1
    assert rs.list_notes(limit=1)["truncated"] is True


def test_storage_limit_refuses_and_keeps_the_file(monkeypatch):
    rs.create_note("AAPL", None, "keep me")
    before = open(config.RESEARCH_PATH, "rb").read()
    monkeypatch.setattr(config, "RESEARCH_MAX_BYTES", len(before) + 50)
    with pytest.raises(rs.StorageFull) as e:
        rs.create_note("AAPL", None, "y" * 500)
    assert e.value.status == 413 and "Nothing was saved" in str(e.value)
    assert open(config.RESEARCH_PATH, "rb").read() == before


def test_count_limits(monkeypatch):
    monkeypatch.setattr(config, "RESEARCH_MAX_NOTES_PER_SYMBOL", 2)
    rs.create_note("AAPL", None, "1"); rs.create_note("AAPL", None, "2")
    with pytest.raises(json_store.StoreError, match="per symbol"):
        rs.create_note("AAPL", None, "3")
    rs.create_note("MSFT", None, "other symbols still work")


def test_xss_payload_is_stored_verbatim_as_data():
    payload = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    n = rs.create_note("AAPL", payload[:100], payload)
    assert rs.get_note(n["id"])["body"] == payload                     # stored as text; rendered with textContent only


def test_corrupt_document_is_never_overwritten_and_recovers_from_backup():
    rs.create_note("AAPL", None, "good one")
    rs.create_note("AAPL", None, "good two")                            # leaves a .bak holding "good one"
    with open(config.RESEARCH_PATH, "wb") as fh:
        fh.write(b"{not json")
    with pytest.raises(json_store.StateUnreadable) as e:
        rs.list_notes()
    assert config.RESEARCH_PATH not in str(e.value) and "tmp" not in str(e.value).lower()
    with pytest.raises(json_store.StateUnreadable):
        rs.create_note("AAPL", None, "would overwrite")
    assert open(config.RESEARCH_PATH, "rb").read() == b"{not json"
    r = rs.recover()
    assert r["recovered_from"] == "backup" and r["preserved_as"].startswith(os.path.basename(config.RESEARCH_PATH))
    assert [n["body"] for n in rs.list_notes()["notes"]] == ["good one"]
    assert os.path.exists(os.path.join(os.path.dirname(config.RESEARCH_PATH), r["preserved_as"]))


def test_backup_includes_research_and_restore_validates_first(monkeypatch):
    rs.create_note("AAPL", None, "backed up")
    t = rs.create_thesis("AAPL", {"title": "Services mix", "stance": "bullish"})
    dump = wb.export()
    assert "research" in dump["stores"] and len(dump["stores"]["research"]["notes"]) == 1
    rs.create_note("AAPL", None, "after backup")
    bad = json.loads(json.dumps(dump))
    bad["stores"]["research"]["theses"][0]["stance"] = "buy"
    with pytest.raises(json_store.StoreError, match="research"):
        wb.restore(bad, True)
    assert rs.list_notes()["total"] == 2                               # nothing changed
    big = json.loads(json.dumps(dump))
    monkeypatch.setattr(config, "RESEARCH_MAX_BYTES", 200)
    with pytest.raises(json_store.StoreError, match="limit"):
        wb.restore(big, True)
    monkeypatch.setattr(config, "RESEARCH_MAX_BYTES", 1_000_000)
    out = wb.restore(dump, True)
    assert out["restored"]["research"] == 2 and [n["body"] for n in rs.list_notes()["notes"]] == ["backed up"]
    assert rs.get_thesis(t["id"])["title"] == "Services mix"
    assert "research" in wb.storage_status()["stores"]


# ================================================================================================= theses
FULL = {"title": "Services re-rating", "stance": "bullish", "status": "open", "summary": "Mix shift.\nMargin up.",
        "evidence": [{"text": "Services 25% of revenue", "source": "10-K FY2026"}, "My channel checks"],
        "risks": ["Regulation"], "catalysts": ["Q1 results"], "assumptions": ["Attach rate holds"],
        "invalidation": ["Services growth < 5% for two quarters"], "sources": ["https://example.com/10k"],
        "time_horizon": "12-18 months", "confidence": 3}


def test_thesis_create_with_all_fields_and_sourced_vs_unsourced_evidence():
    t = rs.create_thesis("AAPL", FULL)
    assert t["stance"] == "bullish" and t["status"] == "open" and t["confidence"] == 3 and t["revision"] == 1
    assert t["evidence"] == [{"text": "Services 25% of revenue", "source": "10-K FY2026"},
                             {"text": "My channel checks", "source": None}]
    assert t["history"][0]["changes"] == {"created": {"from": None, "to": "open"}}
    assert not {"correct", "score", "probability", "verdict", "outcome"} & set(t)
    d = rs.create_thesis("AAPL", {"title": "Defaults"})
    assert d["stance"] == "neutral" and d["status"] == "open" and d["confidence"] is None and d["evidence"] == []


def test_thesis_edit_status_changes_and_history_preserved():
    t = rs.create_thesis("AAPL", FULL)
    t2 = rs.update_thesis(t["id"], {"status": "under_review"}, 1)
    t3 = rs.update_thesis(t["id"], {"summary": "Revised.", "confidence": 2, "risks": ["Regulation", "China"]}, 2)
    t4 = rs.update_thesis(t["id"], {"status": "invalidated"}, 3)
    assert t4["revision"] == 4 and t4["status"] == "invalidated" and t4["status_changed_at"] >= t2["status_changed_at"]
    hist = rs.get_thesis(t["id"])["history"]                           # newest first
    assert [h["rev"] for h in hist] == [4, 3, 2, 1]
    assert hist[0]["changes"] == {"status": {"from": "under_review", "to": "invalidated"}}
    assert hist[1]["changes"]["confidence"] == {"from": 3, "to": 2}
    assert hist[1]["changes"]["summary"]["from"] == "Mix shift.\nMargin up."
    assert t3["summary"] == "Revised."
    t5 = rs.update_thesis(t["id"], {"status": "closed"}, 4)
    assert t5["status"] == "closed"


def test_thesis_history_pruning_is_counted(monkeypatch):
    monkeypatch.setattr(config, "RESEARCH_MAX_REVISIONS", 3)
    t = rs.create_thesis("AAPL", {"title": "x"})
    for i in range(5):
        t = rs.update_thesis(t["id"], {"summary": f"s{i}"}, t["revision"])
    full = rs.get_thesis(t["id"])
    assert len(full["history"]) == 3 and full["history_pruned"] == 3 and full["history"][0]["rev"] == 6


def test_multiple_theses_per_symbol_sorted_active_first():
    a = rs.create_thesis("AAPL", {"title": "Old", "status": "closed"})
    b = rs.create_thesis("AAPL", {"title": "Current"})
    c = rs.create_thesis("AAPL", {"title": "Bear case", "stance": "bearish", "status": "under_review"})
    rs.create_thesis("MSFT", {"title": "Other"})
    got = rs.list_theses("AAPL")["theses"]
    assert [t["id"] for t in got] == [b["id"], c["id"], a["id"]] and "history" not in got[0]


@pytest.mark.parametrize("fields", [
    {"title": ""}, {"title": "x", "stance": "buy"}, {"title": "x", "status": "won"}, {"title": "x", "confidence": 0},
    {"title": "x", "confidence": 6}, {"title": "x", "confidence": True}, {"title": "x", "confidence": "3"},
    {"title": "x", "risks": "not a list"}, {"title": "x", "risks": ["r"] * 21}, {"title": "x", "summary": "s" * 4001},
    {"title": "x", "evidence": [{"text": "t", "url": "u"}]}, {"title": "x", "unknown": 1}, {"stance": "bullish"},
])
def test_thesis_invalid_inputs(fields):
    with pytest.raises(json_store.StoreError):
        rs.create_thesis("AAPL", fields)
    assert rs.list_theses()["theses"] == []


def test_thesis_concurrency_and_missing_revision():
    t = rs.create_thesis("AAPL", {"title": "x"})
    rs.update_thesis(t["id"], {"title": "A"}, 1)
    with pytest.raises(json_store.Conflict):
        rs.update_thesis(t["id"], {"title": "B"}, 1)
    with pytest.raises(json_store.StoreError, match="revision is required"):
        rs.update_thesis(t["id"], {"title": "C"}, None)
    with pytest.raises(json_store.StoreError):
        rs.update_thesis(t["id"], {}, 2)
    assert rs.get_thesis(t["id"])["title"] == "A"


# ================================================================================================= history
def test_history_is_chronological_and_keeps_deleted_titles_only():
    n = rs.create_note("AAPL", "Short note", "secret body text")
    t = rs.create_thesis("AAPL", {"title": "T"})
    rs.update_thesis(t["id"], {"status": "under_review"}, 1)
    rs.delete_note(n["id"], 1)
    h = rs.history("AAPL")
    assert [e["type"] for e in h["events"]] == ["note_deleted", "thesis_status", "thesis_created", "note_created"]
    assert all(e["at"] for e in h["events"]) and "secret body text" not in json.dumps(h)
    assert h["thesis_revisions"][t["id"]]["revisions"][0]["changes"]["status"]["to"] == "under_review"
    assert rs.history("MSFT")["events"] == []


def test_snapshot_is_server_built_and_labelled(prov, svc):
    prov["specs"]["EXM"] = equity_spec()
    s = rw.save_snapshot("EXM", "Before results", svc=svc["svc"])
    assert s["label"] == "Before results" and s["provider_retrieved_ts"] and s["data"]["technical_bar"]
    assert "not a reconstruction" in s["data"]["note"]
    ids = [m["id"] for m in s["data"]["fundamentals"]]
    assert "pe_ttm" in ids and all(set(m) == {"id", "label", "value", "unit", "currency", "basis", "period_end",
                                               "status", "reason"} for m in s["data"]["fundamentals"])
    h = rs.history("EXM")
    assert h["snapshots"][0]["id"] == s["id"] and h["events"][0]["type"] == "snapshot_saved"
    rs.delete_snapshot(s["id"])
    assert rs.history("EXM")["snapshots"] == []


def test_snapshot_records_provider_failure_instead_of_inventing(prov, svc):
    prov["specs"]["EXM"] = all_limited()
    svc["errors"]["EXM"] = "yfinance returned no data for 'EXM'"
    s = rw.save_snapshot("EXM", svc=svc["svc"])
    assert s["data"]["fundamentals"] is None and s["data"]["fundamentals_status"].startswith("unavailable")
    assert s["data"]["technical"] is None and s["data"]["technical_status"] != "ok"


# ================================================================================================= technical
def _bars(closes):
    days = pd.bdate_range(end="2026-11-20", periods=len(closes))
    return [{"t": d.strftime("%Y-%m-%d"), "o": c, "h": c, "l": c, "c": float(c), "v": 1000.0} for d, c in zip(days, closes)]


def test_technical_rules_uptrend_and_overbought():
    t = rw.technical_from_bars(_bars(np.linspace(50, 150, 250)))
    states = {d["id"]: d["state"] for d in t["descriptions"]}
    assert states["trend"] == "up" and states["rsi"] == "overbought"
    assert all(d["rule"] == rw.RULES[d["id"]] for d in t["descriptions"])
    assert t["returns"]["1m"] == pytest.approx((150 / np.linspace(50, 150, 250)[-22] - 1) * 100, rel=1e-4)
    assert t["range"]["high"] == 150 and t["range"]["pct_from_high"] == 0
    assert len(t["series"]["c"]) == 250 and t["series"]["sma_200"][-1] is not None
    assert t["metrics"]["sma_20"] and t["metrics"]["ema_20"] and t["metrics"]["ema_50"]


def test_technical_rules_downtrend_oversold_and_insufficient_bars():
    states = {d["id"]: d["state"] for d in rw.technical_from_bars(_bars(np.linspace(150, 50, 250)))["descriptions"]}
    assert states["trend"] == "down" and states["rsi"] == "oversold"
    short = {d["id"]: d["state"] for d in rw.technical_from_bars(_bars(np.linspace(10, 12, 30)))["descriptions"]}
    assert short["trend"] == "unavailable"


def test_technical_matches_screener_metrics_and_uses_shared_cache(svc):
    t = rw.technical("AAPL", svc=svc["svc"], now=NOW)
    assert t["status"] == "ok" and t["freshness"] == "historical" and t["downloads"] == 1
    ev = sc.evaluate(sc.prepare_bars(rw.screener.chart_data.normalize_candles(svc["default"], tz_name="America/New_York",
                                                                             intraday=False)[0],
                                     md.resolve_instrument("AAPL"), None, NOW)[0], {})
    assert t["metrics"]["rsi"] == ev["metrics"]["rsi"] and t["metrics"]["sma_50"] == ev["metrics"]["sma_50"]
    again = rw.technical("AAPL", svc=svc["svc"], now=NOW)
    assert again["downloads"] == 0 and again["from_cache"] is True and svc["calls"] == ["AAPL"]


def test_technical_provider_error_is_reported(svc):
    svc["errors"]["NOPE"] = "yfinance returned no data for 'NOPE'"
    t = rw.technical("NOPE", svc=svc["svc"], now=NOW)
    assert t["status"] == "no_data" and t["reason"] and "series" not in t


# ================================================================================================= compare
def test_compare_flags_currency_and_period_mismatches_without_ranking(prov, svc):
    prov["specs"]["AAA"] = equity_spec()
    inr = equity_spec(income_ttm=stmt({"2026-03-31": {"TotalRevenue": 5000.0, "NetIncomeCommonStockholders": 500.0}}))
    inr["info"] = dict(inr["info"], currency="INR", financialCurrency="INR", marketCap=90000.0)
    prov["specs"]["BBB.NS"] = inr
    out = rw.compare(["AAA", "NSE:BBB", "CCC"], svc=svc["svc"], now=NOW)
    assert [c["symbol"] for c in out["columns"]] == ["AAA", "NSE:BBB", "CCC"]        # input order, no ranking
    rows = {r["id"]: r for r in out["rows"]}
    assert not any(k in json.dumps(out).lower() for k in ('"rank"', '"score"', '"best"', '"winner"'))
    mc = rows["market_cap"]
    assert mc["comparable"] is False and any(f["id"] == "currency_mismatch" for f in mc["flags"])
    pe = rows["pe_ttm"]
    assert any(f["id"] == "period_mismatch" for f in pe["flags"]) and pe["comparable"] is False
    assert rows["pe_ttm"]["cells"][2] is None or rows["pe_ttm"]["cells"][2]["status"] != "ok"   # unknown symbol: missing
    assert out["columns"][2]["fundamentals_status"] == "no_data"
    assert any("different currencies" in w for w in out["warnings"])
    assert rows["ret_1m"]["cells"][0]["status"] == "ok"


@pytest.mark.parametrize("raw", ["", "AAPL", "AAPL,AAPL", "A,B,C,D,E", "AAPL,bad sym!", "x" * 201])
def test_compare_symbol_limits_and_invalid_inputs(raw):
    with pytest.raises((json_store.StoreError, md.InvalidSymbol)):
        rw.parse_compare_symbols(raw)


def test_compare_dedupes_equivalent_symbols():
    assert rw.parse_compare_symbols("nse:tcs, TCS.NS ,AAPL") == ["NSE:TCS", "AAPL"]


# ================================================================================================= summary
def test_watchlist_summary_reads_store_and_cache_only(prov):
    t = rs.create_thesis("AAPL", {"title": "Live", "stance": "bullish", "status": "under_review"})
    rs.create_note("MSFT", None, "just a note")
    out = rw.summary(["AAPL", "MSFT", "IBM", "aapl"])["symbols"]
    assert prov["calls"] == []                                         # never contacts the provider
    assert out["AAPL"]["status"] == "active_thesis" and out["AAPL"]["active"]["id"] == t["id"]
    assert out["MSFT"]["status"] == "notes_only" and out["IBM"]["status"] == "none" and out["IBM"]["fundamentals"] is None
    prov["specs"]["IBM"] = equity_spec()
    fu.get("IBM")
    assert rw.summary(["IBM"])["symbols"]["IBM"]["fundamentals"]["market_cap"]["value"] == 2000.0


# ================================================================================================= API
def test_api_notes_crud_and_conflict(client):
    r = client.post("/api/v2/research/notes", json={"symbol": "aapl", "title": "T", "body": "B"})
    assert r.status_code == 201 and r.headers["Cache-Control"] == "no-store"
    n = r.get_json()
    assert client.post("/api/v2/research/notes", json={"symbol": "AAPL", "body": "x", "extra": 1}).status_code == 400
    assert client.put(f"/api/v2/research/notes/{n['id']}", json={"body": "B2", "revision": 1}).status_code == 200
    stale = client.put(f"/api/v2/research/notes/{n['id']}", json={"body": "B3", "revision": 1})
    assert stale.status_code == 409 and stale.get_json()["error"] == "conflict"
    assert client.put(f"/api/v2/research/notes/{n['id']}", json={"body": "B3"}).status_code == 400
    assert client.get("/api/v2/research/notes?symbol=AAPL&q=b2").get_json()["total"] == 1
    assert client.delete(f"/api/v2/research/notes/{n['id']}?revision=2").status_code == 200
    assert client.get(f"/api/v2/research/notes/{n['id']}").status_code == 404
    assert client.get("/api/v2/research/notes/../../etc/passwd").status_code == 404


def test_api_csrf_required_for_every_write(client):
    client.environ_base.pop("HTTP_X_CSRF_TOKEN")
    for method, path, body in (("post", "/api/v2/research/notes", {"symbol": "AAPL", "body": "x"}),
                               ("post", "/api/v2/research/theses", {"symbol": "AAPL", "title": "x"}),
                               ("post", "/api/v2/research/snapshots", {"symbol": "AAPL"}),
                               ("post", "/api/v2/research/recover", {}),
                               ("delete", "/api/v2/research/notes/n_abcdef123456?revision=1", None)):
        r = getattr(client, method)(path, json=body)
        assert r.status_code == 403, path
    assert not os.path.exists(config.RESEARCH_PATH)


def test_api_theses_and_history(client):
    r = client.post("/api/v2/research/theses", json={"symbol": "AAPL", **FULL})
    assert r.status_code == 201
    t = r.get_json()
    r2 = client.put(f"/api/v2/research/theses/{t['id']}", json={"status": "closed", "revision": 1})
    assert r2.status_code == 200 and r2.get_json()["status"] == "closed"
    assert client.post("/api/v2/research/theses", json={"symbol": "AAPL", "title": "x", "stance": "strong buy"}).status_code == 400
    h = client.get("/api/v2/research/history?symbol=AAPL").get_json()
    assert [e["type"] for e in h["events"]] == ["thesis_status", "thesis_created"]
    assert client.get("/api/v2/research/theses?symbol=AAPL").get_json()["theses"][0]["status"] == "closed"


def test_api_fundamentals_errors_and_rate_limit(client, prov, monkeypatch):
    prov["specs"]["EXM"] = equity_spec()
    assert client.get("/api/v2/research/fundamentals?symbol=bad%20sym!").status_code == 400
    assert client.get("/api/v2/research/fundamentals?symbol=" + "A" * 400).status_code == 400
    ok = client.get("/api/v2/research/fundamentals?symbol=EXM")
    assert ok.status_code == 200 and ok.get_json()["status"] == "ok"
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1)
    assert client.get("/api/v2/research/fundamentals?symbol=EXM").status_code == 200      # cached: not limited
    prov["specs"]["RL"] = all_limited()
    assert client.get("/api/v2/research/fundamentals?symbol=RL").status_code == 429       # per-IP limit (1/min)
    from webapp import api_v2
    api_v2._hits.clear()
    r = client.get("/api/v2/research/fundamentals?symbol=RL")
    assert r.status_code == 429 and r.get_json()["error"] == "rate_limited"                # provider rate limit


def test_api_technical_compare_summary_and_capabilities(client, prov):
    prov["specs"]["AAA"] = equity_spec()
    t = client.get("/api/v2/research/technical?symbol=AAA").get_json()
    assert t["status"] == "ok" and t["descriptions"]
    c = client.get("/api/v2/research/compare?symbols=AAA,MSFT")
    assert c.status_code == 200 and len(c.get_json()["columns"]) == 2
    assert client.get("/api/v2/research/compare?symbols=AAA").status_code == 400
    assert client.get("/api/v2/research/compare?symbols=A,B,C,D,E").status_code == 400
    s = client.get("/api/v2/research/summary?symbols=AAA,MSFT").get_json()
    assert set(s["symbols"]) == {"AAA", "MSFT"}
    assert client.get("/api/v2/research/summary?symbols=").status_code == 400
    cap = client.get("/api/v2/research/capabilities").get_json()
    assert cap["limits"]["note_max_chars"] == rs.NOTE_MAX and "durability" in cap["storage"]
    assert "path" not in json.dumps(cap["storage"]).lower()


def test_api_snapshot_rejects_client_supplied_data(client, prov):
    prov["specs"]["AAA"] = equity_spec()
    assert client.post("/api/v2/research/snapshots", json={"symbol": "AAA", "data": {"pe": 1}}).status_code == 400
    r = client.post("/api/v2/research/snapshots", json={"symbol": "AAA", "label": "pre-earnings"})
    assert r.status_code == 201
    sid = r.get_json()["id"]
    assert client.get(f"/api/v2/research/snapshots/{sid}").get_json()["label"] == "pre-earnings"
    assert client.delete(f"/api/v2/research/snapshots/{sid}").status_code == 200


def test_api_export_markdown_is_a_download(client):
    client.post("/api/v2/research/notes", json={"symbol": "AAPL", "title": "Idea", "body": "<b>not html</b>"})
    client.post("/api/v2/research/theses", json={"symbol": "AAPL", **FULL})
    r = client.get("/api/v2/research/export.md?symbol=AAPL")
    assert r.status_code == 200 and r.mimetype == "text/markdown"
    assert r.headers["Content-Disposition"].startswith('attachment; filename="research-AAPL-')
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    text = r.get_data(as_text=True)
    assert "### Thesis: Services re-rating" in text and "(source: 10-K FY2026)" in text and "(no source given)" in text
    assert "<b>not html</b>" in text
    assert re.search(r'filename="research-NSE_TCS-', client.get("/api/v2/research/export.md?symbol=NSE:TCS")
                     .headers["Content-Disposition"])


def test_api_corrupt_store_and_recover(client):
    client.post("/api/v2/research/notes", json={"symbol": "AAPL", "body": "x"})
    with open(config.RESEARCH_PATH, "wb") as fh:
        fh.write(b"\xff\xfe garbage")
    r = client.get("/api/v2/research/notes")
    assert r.status_code == 503 and r.get_json()["error"] == "state_unreadable"
    assert config.RESEARCH_PATH not in r.get_data(as_text=True)
    rec = client.post("/api/v2/research/recover", json={})
    assert rec.status_code == 200 and client.get("/api/v2/research/notes").status_code == 200


def test_api_storage_full_is_413(client, monkeypatch):
    monkeypatch.setattr(config, "RESEARCH_MAX_BYTES", 300)
    r = client.post("/api/v2/research/notes", json={"symbol": "AAPL", "body": "x" * 400})
    assert r.status_code == 413 and r.get_json()["error"] == "storage_full"


def test_api_request_body_limit(client):
    r = client.post("/api/v2/research/notes", data=json.dumps({"symbol": "AAPL", "body": "x" * 70000}),
                    content_type="application/json")
    assert r.status_code == 400 and "too large" in r.get_json()["message"]


def test_restore_route_accepts_backups_larger_than_the_global_cap(client):
    for i in range(60):
        client.post("/api/v2/research/notes", json={"symbol": "AAPL", "body": "y" * 4900 + str(i)})
    backup = client.get("/api/v2/workstation/backup").get_data()
    assert len(backup) > 256 * 1024
    r = client.post("/api/v2/workstation/restore", data=json.dumps({"backup": json.loads(backup), "replace": True}),
                    content_type="application/json")
    assert r.status_code == 200 and r.get_json()["restored"]["research"] == 60
    big = client.post("/api/v2/research/notes", data=b'{"symbol":"AAPL","body":"' + b"z" * 300000 + b'"}',
                      content_type="application/json")
    assert big.status_code in (400, 413)                               # other routes keep their caps


# ================================================================================================= safety
NEW_MODULES = ("fundamentals.py", "research_store.py", "research_workspace.py")


@pytest.mark.parametrize("name", NEW_MODULES)
def test_research_modules_cannot_trade_or_touch_the_portfolio(name):
    src = open(os.path.join(ROOT, name), encoding="utf-8").read()
    for bad in ("paper_broker", "PaperBroker", "order_ledger", "place_order", "trade_executor", "trading.", "import trade",
                "PAPER_PORTFOLIO_PATH", "TRADE_LOG_PATH", "ai_integrations", "requests.post", "subprocess", "eval(",
                "exec(", "pickle"):
        assert bad not in src, (name, bad)


def test_research_reads_do_not_create_files_or_touch_the_portfolio(client, prov, tmp_path):
    prov["specs"]["AAA"] = equity_spec()
    for path in ("/api/v2/research/fundamentals?symbol=AAA", "/api/v2/research/technical?symbol=AAA",
                 "/api/v2/research/notes", "/api/v2/research/theses", "/api/v2/research/history?symbol=AAA",
                 "/api/v2/research/summary?symbols=AAA", "/api/v2/research/compare?symbols=AAA,MSFT",
                 "/api/v2/research/capabilities", "/api/v2/research/export.md"):
        assert client.get(path).status_code == 200, path
    assert not os.path.exists(config.RESEARCH_PATH) and not os.path.exists(config.PAPER_PORTFOLIO_PATH)
    assert not os.path.exists(config.TRADE_LOG_PATH) and not os.path.exists(config.LIVE_ORDER_LEDGER_PATH)


# ================================================================================================= remediation (UI, deploy)
def test_summary_tiles_never_show_raw_metric_ids():
    js = open(os.path.join(ROOT, "webapp/static/ws.js"), encoding="utf-8").read()
    assert "m ? m.label : id" not in js and "const RW_TILES" in js
    block = js[js.index("const RW_TILES"):js.index("};", js.index("const RW_TILES"))]
    assert all(label[0].isupper() for label in re.findall(r"\['\w+', '([^']+)'\]", block))
    assert js == open(os.path.join(ROOT, "public/static/ws.js"), encoding="utf-8").read()


def test_pages_declare_an_inline_icon_allowed_by_the_csp():
    for f in ("webapp/templates/workstation.html", "public/index.html"):
        html = open(os.path.join(ROOT, f), encoding="utf-8").read()
        assert '<link rel="icon" href="data:image/svg+xml,' in html, f
    import app as webapp
    csp = webapp.app.test_client().get("/").headers.get("Content-Security-Policy", "")
    assert "img-src 'self' data:" in csp


def test_deploy_parity_script_compares_git_blobs(monkeypatch, capsys):
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import verify_deploy_parity as vdp
    blobs = {"public/index.html": b"<html>", "public/static/ws.js": b"js", "public/static/ws.css": b"css",
             "public/static/theme-init.js": b"ti", "webapp/static/ws.js": b"js", "webapp/static/ws.css": b"css",
             "webapp/static/theme-init.js": b"ti", "public/wake/wake.js": b"wk",
             **{f"{d}/static/cosmic.{e}": b"cz" for d in ("public", "webapp") for e in ("js", "css")}}
    served = {"/": b"<html>", "/static/ws.js": b"js", "/static/ws.css": b"css", "/static/theme-init.js": b"ti",
              "/static/cosmic.js": b"cz", "/static/cosmic.css": b"cz", "/wake/wake.js": b"wk", "/api/health": b'{"status": "ok"}',
              "/api/v2/auth/status": b'{"auth_enabled": false, "authenticated": true, "csrf_token": "tok"}',
              "/api/v2/meta": b'{"api_version": "17.0"}'}
    monkeypatch.setattr(vdp, "_blob", lambda ref, path: blobs[path])
    monkeypatch.setattr(vdp, "_get", lambda url, timeout=60.0: (200, served[url.split(".app", 1)[-1].split(".com", 1)[-1]]))
    monkeypatch.setattr(vdp.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "abc1234def5678\n"})())
    assert vdp.main(["--ref", "HEAD"]) == 0 and "both hosts serve this release" in capsys.readouterr().out
    served["/static/ws.js"] = b"old js"
    assert vdp.main(["--ref", "HEAD"]) == 1 and "MISMATCH" in capsys.readouterr().out
