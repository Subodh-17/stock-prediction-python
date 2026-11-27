"""
fundamentals.py -- company fundamentals from the existing Yahoo provider (yfinance), normalised (Sprint 6).

Read-only. No new provider, no API key, no paid service. Everything here is CURRENT provider data (what Yahoo returns
today, including any restatements); nothing is a point-in-time reconstruction.

What a live probe established (2026-11-27, see docs/SPRINT6_RESEARCH_INTELLIGENCE.md) and how it is handled:
  * Statements (income / balance sheet / cash flow; yearly, quarterly, trailing-twelve-months) exist for most equities but
    not for ETFs, funds or indices; quarterly frames can be stale or have gaps. Every figure carries its period end and
    basis (ttm / annual / quarterly / point-in-time / current / forward); stale periods are flagged.
  * Trading and reporting currencies can differ (VOD.L: price in GBp, statements in EUR) and the provider's own ratios
    then divide one currency by another. Ratios are computed HERE from market cap and statement figures, and only when
    the currencies match; otherwise they are withheld with the reason. No FX conversion is applied anywhere.
  * Rows that do not exist are unavailable, never zero (banks have no gross-profit line; the provider's 0.0 gross margin
    is not used).
  * Ratios on a negative or zero denominator (negative earnings, negative equity, zero revenue) are "not meaningful".
  * Dividend fields in the provider summary use mixed units, so trailing dividends and yield are computed from one
    5-year daily price+dividend series (one request).
  * (Remediation 2026-11-28) The provider summary (Ticker.info) needs Yahoo's cookie+crumb handshake; when that fails
    (seen on the Render host) yfinance logs HTTP 401 and returns {}. That is classified (see classify_summary) instead
    of being read as "unknown ticker"; the chart service decides whether the symbol exists, and statements, a dated
    market cap and the reporting currency come from the crumb-free services. See fetch_raw and
    docs/SPRINT6_RESEARCH_INTELLIGENCE.md §2a.

Bounded: one cached result per instrument (FUNDAMENTALS_TTL_SECONDS), a short negative cache for failures, single-flight
per instrument, at most FUNDAMENTALS_CONCURRENCY provider calls in flight process-wide, provider rate limits surfaced as
market_data.RateLimited.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Callable, Dict, List, Optional

import config
import logging_utils
import market_data
import security

PROVIDER = "yahoo"
SUMMARY_MAX_CHARS = 1500
QUARTER_STALE_DAYS = 200          # latest quarter / TTM period end older than this -> stale
ANNUAL_STALE_DAYS = 550           # latest fiscal year end older than this -> stale
DISCLAIMER = ("Provider data from Yahoo Finance through the unofficial yfinance library. Figures are as the provider "
              "returns them today (restatements included), not as they were known on past dates. Computed ratios use "
              "the formulas shown. Nothing here is a valuation verdict, a forecast or advice.")

_cache = market_data.TTLCache(maxsize=256)
_fail = market_data.TTLCache(maxsize=256)
_flight = market_data.SingleFlight()
_CALL_SEM = threading.BoundedSemaphore(max(1, int(config.FUNDAMENTALS_CONCURRENCY)))
_POOL = ThreadPoolExecutor(max_workers=max(1, int(config.FUNDAMENTALS_CONCURRENCY)), thread_name_prefix="fundamentals")
STATS = {"upstream_calls": 0, "cache_hits": 0, "fetches": 0}
_stats_lock = threading.Lock()

# Minor-unit price currencies -> (major currency, divisor). Yahoo quotes some listings in minor units.
_MINOR = {"GBp": ("GBP", 100.0), "GBX": ("GBP", 100.0), "ZAc": ("ZAR", 100.0), "ILA": ("ILS", 100.0)}
_EQUITY_TYPES = {"EQUITY"}
_FUND_TYPES = {"ETF", "MUTUALFUND"}

# Statement row keys (yfinance 1.7, pretty=False). First key present wins; the key used is reported.
ROWS = {
    "revenue": ("TotalRevenue", "OperatingRevenue"),
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncome",),
    "net_income": ("NetIncomeCommonStockholders", "NetIncome"),
    "eps_diluted": ("DilutedEPS",),
    "ebitda": ("EBITDA",),
    "total_assets": ("TotalAssets",),
    "total_liabilities": ("TotalLiabilitiesNetMinorityInterest",),
    "cash": ("CashAndCashEquivalents",),
    "cash_st": ("CashCashEquivalentsAndShortTermInvestments",),
    "total_debt": ("TotalDebt",),
    "equity": ("StockholdersEquity", "CommonStockEquity"),
    "operating_cash_flow": ("OperatingCashFlow",),
    "capex": ("CapitalExpenditure",),
    "free_cash_flow": ("FreeCashFlow",),
}
PARTS = ("info", "income_ttm", "income_annual", "income_quarterly", "balance_annual", "balance_quarterly",
         "cashflow_ttm", "cashflow_annual", "actions")
FALLBACK_PARTS = ("valuation", "currency_probe")           # requested only when the provider summary is unavailable


# ---------------------------------------------------------------------------------------------------------- fetch
# Why the summary needs special handling (Sprint 6 remediation, verified 2026-11-28): Ticker.info reads Yahoo's
# quoteSummary and v7/quote services, which require a cookie+crumb handshake. Without a valid crumb both answer
# HTTP 401 ("Invalid Crumb" / "Unauthorized"); yfinance (hide_exceptions=True, its default) LOGS that error and returns
# an empty dict. The chart service (prices, dividends, splits, instrument metadata) and the fundamentals-timeseries
# service (statements, valuation measures) need no crumb. On hosts where the handshake fails (observed on the Render
# deployment) the summary is therefore empty while everything else works. An empty summary is NOT evidence that a
# symbol is unknown: the failure is classified from the HTTP status yfinance logged, and the chart service decides
# whether the symbol exists.
_tl = threading.local()
_HTTP_RE = re.compile(r"HTTP Error (\d{3})\b|\b(\d{3}) (?:Client|Server) Error\b")
_YCODE_RE = re.compile(r'"code"\s*:\s*"([A-Za-z ]{1,40})"\s*,\s*"description"\s*:\s*"([^"]{0,160})"')
_NETWORK_NAMES = ("ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "SSLError", "CurlError",
                  "ProxyError", "RemoteDisconnected", "TimeoutError")
SUMMARY_STATES = ("ok", "not_found", "unauthorized", "rate_limited", "server_error", "http_error", "network_error",
                  "parse_error", "empty")


class _YfLogCapture(logging.Handler):
    """Collects yfinance's own error log lines for the CURRENT thread only (while a summary request is in progress).
    Only the HTTP status and Yahoo's error code/description are ever kept; URLs, cookies and crumbs are never stored."""
    def emit(self, record):
        buf = getattr(_tl, "buf", None)
        if buf is not None and len(buf) < 8:
            try:
                buf.append(record.getMessage()[:4000])
            except Exception:  # noqa: BLE001
                pass


logging.getLogger("yfinance").addHandler(_YfLogCapture(level=logging.WARNING))
_log = logging_utils.get_logger("fundamentals")


class _Ticker:
    """Indirection so tests can supply fake tickers (no network)."""
    factory: Callable = None


def _ticker(sym: str):
    if _Ticker.factory is not None:
        return _Ticker.factory(sym)
    import yfinance as yf
    return yf.Ticker(sym)


def _is_rate_limit(e: BaseException) -> bool:
    msg = str(e).lower()
    return type(e).__name__ == "YFRateLimitError" or "429" in msg or "too many requests" in msg or "rate limit" in msg


def _safe_provider_text(text: str) -> str:
    text = re.sub(r"https?://\S+", "[url]", text or "")
    return security.redact(text)[:120]


def classify_summary(info, messages: List[str], exc: Optional[BaseException]) -> dict:
    """Pure: what happened to the provider-summary request. Returns {state, http_status, provider_code,
    provider_message}; state is one of SUMMARY_STATES."""
    out = {"state": "empty", "http_status": None, "provider_code": None, "provider_message": None}
    if isinstance(info, dict) and (info.get("quoteType") or info.get("longName") or info.get("shortName")):
        out["state"] = "ok"
        return out
    for m in messages or []:
        hm = _HTTP_RE.search(m)
        if hm and out["http_status"] is None:
            out["http_status"] = int(hm.group(1) or hm.group(2))
        cm = _YCODE_RE.search(m)
        if cm and out["provider_code"] is None:
            out["provider_code"] = _safe_provider_text(cm.group(1))
            out["provider_message"] = _safe_provider_text(cm.group(2))
    st = out["http_status"]
    if exc is not None and st is None:
        name = type(exc).__name__
        out["state"] = ("rate_limited" if _is_rate_limit(exc) else
                        "parse_error" if name in ("YFDataException", "JSONDecodeError", "ValueError", "KeyError",
                                                  "TypeError") else "network_error")
        out["provider_message"] = name
    elif st == 404:
        out["state"] = "not_found"
    elif st in (401, 403):
        out["state"] = "unauthorized"
    elif st == 429:
        out["state"] = "rate_limited"
    elif st is not None and st >= 500:
        out["state"] = "server_error"
    elif st is not None:
        out["state"] = "http_error"
    return out


def describe_summary(s: dict) -> str:
    """One sentence for users and logs (no URLs, cookies or crumbs)."""
    code = f"HTTP {s['http_status']}" if s.get("http_status") else None
    detail = ", ".join(x for x in (code, s.get("provider_message")) if x)
    what = {"not_found": "reported the symbol as not found",
            "unauthorized": "refused the request (its cookie/crumb check failed for this server)",
            "rate_limited": "rate-limited the request", "server_error": "returned a server error",
            "http_error": "returned an HTTP error", "network_error": "could not be reached",
            "parse_error": "returned a response that could not be read",
            "empty": "returned an empty response"}.get(s.get("state"), "was unavailable")
    return f"Yahoo's company-summary service {what}" + (f" ({detail})" if detail else "") + "."


def _call(sym: str, part: str):
    t = _ticker(sym)
    if part == "info":
        return t.info or {}
    if part == "actions":
        df = t.history(period="5y", interval="1d", actions=True, auto_adjust=False)
        meta = {}
        try:
            getm = getattr(t, "get_history_metadata", None)
            m = getm() if getm else None
            # yfinance returns a dict-like HistoryMetadata (not a dict); copy only plain fields, never the lazily
            # loaded ones (e.g. tradingPeriods), which would trigger another request.
            if m is not None and hasattr(m, "get"):
                meta = {k: m.get(k) for k in _META_KEYS if isinstance(m.get(k), (str, int, float))}
        except Exception:  # noqa: BLE001 - metadata is optional
            meta = {}
        return {"frame": df, "meta": meta}
    if part == "valuation":
        return t.get_valuation_measures(freq="trailing", periods=1)
    if part == "currency_probe":
        return _reporting_currency(t, sym)
    kind, freq = part.split("_")
    freq = {"ttm": "trailing", "annual": "yearly", "quarterly": "quarterly"}[freq]
    fn = {"income": t.get_income_stmt, "balance": t.get_balance_sheet, "cashflow": t.get_cashflow}[kind]
    return fn(freq=freq)


_META_KEYS = ("currency", "instrumentType", "longName", "shortName", "fullExchangeName", "exchangeName",
              "exchangeTimezoneName")
_TIMESERIES_URL = "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{sym}"


def _reporting_currency(t, sym: str) -> Optional[str]:
    """Reporting currency when the summary is unavailable: ONE request to the fundamentals-timeseries service (the
    service yfinance's statements come from; no crumb needed) through yfinance's own HTTP session. Returns the single
    currency code of the most recent revenue/equity values, or None when absent or inconsistent (ratios are then
    withheld). Fake tickers in tests provide `reporting_currency()` instead."""
    if hasattr(t, "reporting_currency"):
        return t.reporting_currency()
    from yfinance.data import YfData
    now = int(time.time())
    params = {"symbol": sym, "type": "trailingTotalRevenue,annualTotalRevenue,annualStockholdersEquity",
              "period1": now - 3 * 366 * 86400, "period2": now + 86400}
    data = YfData().get_raw_json(_TIMESERIES_URL.format(sym=sym), params=params, timeout=20)
    codes = set()
    for res in ((data or {}).get("timeseries") or {}).get("result") or []:
        kind = ((res.get("meta") or {}).get("type") or [None])[0]
        pts = [p for p in (res.get(kind) or []) if isinstance(p, dict) and p.get("currencyCode")]
        if pts:
            codes.add(str(pts[-1]["currencyCode"]).upper()[:3])
    return codes.pop() if len(codes) == 1 else None


def _fetch_part(sym: str, part: str):
    with _CALL_SEM:
        with _stats_lock:
            STATS["upstream_calls"] += 1
        try:
            return part, _call(sym, part), None
        except Exception as e:  # noqa: BLE001 - one failed part must not hide the others
            if _is_rate_limit(e):
                return part, None, "rate_limited"
            return part, None, f"{type(e).__name__}: {chart_safe(e)}"


def _fetch_summary(sym: str):
    """Ticker.info with the HTTP failure yfinance swallowed made visible. Returns (info dict or None, classification)."""
    with _CALL_SEM:
        with _stats_lock:
            STATS["upstream_calls"] += 1
        _tl.buf = []
        exc, info = None, None
        try:
            info = _call(sym, "info")
        except Exception as e:  # noqa: BLE001
            exc = e
        finally:
            msgs, _tl.buf = _tl.buf, None
    return (info if isinstance(info, dict) else None), classify_summary(info, msgs, exc)


def chart_safe(e: BaseException) -> str:
    import chart_data
    return chart_data.safe_error_message(e, 160)


def _chart_frame(v):
    return v.get("frame") if isinstance(v, dict) else v


def _has_rows(df) -> bool:
    return df is not None and not isinstance(df, (str, dict)) and not getattr(df, "empty", True)


def fetch_raw(inst: market_data.Instrument) -> dict:
    """All parts for one instrument.

    Summary available: as before -- an index needs nothing else, a fund only its dividend series, an equity the
    statements and the series.
    Summary unavailable (any state but "ok"): the chart service is asked first. No price series and no error -> the
    symbol is unknown (no_data). Otherwise its metadata gives the instrument type, and an equity's statements,
    valuation measures (dated market cap) and reporting currency are requested from the timeseries service. Nothing
    from the missing summary is guessed.
    Raises market_data.RateLimited only when the provider rate-limited and nothing usable was returned."""
    sym = inst.yahoo_symbol
    raw, errors = {}, {}
    info, summary = _fetch_summary(sym)
    raw["info"] = info
    if summary["state"] != "ok":
        errors["info"] = summary["state"]
    requested = ["info"]
    if summary["state"] == "ok":
        qtype = str(info.get("quoteType") or "").upper()
        if qtype == "INDEX" or (qtype and qtype not in _EQUITY_TYPES and qtype not in _FUND_TYPES):
            parts = []
        elif qtype in _FUND_TYPES:
            parts = ["actions"]
        else:
            parts = [p for p in PARTS if p != "info"]
    else:
        _, act, aerr = _fetch_part(sym, "actions")
        requested.append("actions")
        raw["actions"] = act
        if aerr:
            errors["actions"] = aerr
        meta = act.get("meta") if isinstance(act, dict) else {}
        qtype = str((meta or {}).get("instrumentType") or "").upper()
        if not _has_rows(_chart_frame(act)) and not aerr and summary["state"] in ("not_found", "empty"):
            parts = []                                    # neither service knows the symbol: genuinely no data
        elif not _has_rows(_chart_frame(act)) and aerr:
            parts = []                                    # both services failed: nothing to build on
        elif qtype in ("", *_EQUITY_TYPES):
            parts = [p for p in PARTS if p not in ("info", "actions")] + list(FALLBACK_PARTS)
        else:
            parts = []                                    # funds, indices, others: the chart series is all we can use
    futures = [_POOL.submit(_fetch_part, sym, p) for p in parts]
    for f in futures:
        part, value, perr = f.result()
        raw[part] = value
        if perr:
            errors[part] = perr
    requested += parts
    usable = summary["state"] == "ok" or any(_has_rows(_chart_frame(raw.get(p))) for p in requested if p != "info")
    if not usable and (summary["state"] == "rate_limited" or any(v == "rate_limited" for v in errors.values())):
        raise market_data.RateLimited(f"Yahoo rate-limited the fundamentals request for {sym}.")
    return {"raw": raw, "errors": errors, "requested": requested, "summary": summary}


# ---------------------------------------------------------------------------------------------------------- helpers
def _finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _date_str(v) -> Optional[str]:
    try:
        return str(v)[:10] if v is not None else None
    except Exception:  # noqa: BLE001
        return None


def _epoch_date(v) -> Optional[str]:
    f = _finite(v)
    if f is None or f <= 0:
        return None
    try:
        return datetime.fromtimestamp(f, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _days(a: Optional[str], b: Optional[str]) -> Optional[int]:
    try:
        return (datetime.strptime(b, "%Y-%m-%d") - datetime.strptime(a, "%Y-%m-%d")).days
    except (TypeError, ValueError):
        return None


class Frame:
    """A statement frame reduced to {period_end: {row: value}} (newest first). Tolerates None / empty frames."""
    def __init__(self, df):
        self.periods: List[str] = []
        self.data: Dict[str, Dict[str, float]] = {}
        if df is None or getattr(df, "empty", True):
            return
        try:
            cols = list(df.columns)
            index = [str(i) for i in df.index]
        except Exception:  # noqa: BLE001
            return
        for c in cols:
            p = _date_str(c)
            if not p or len(p) != 10:
                continue
            vals = {}
            for row, v in zip(index, df[c].tolist()):
                fv = _finite(v)
                if fv is not None:
                    vals[row] = fv
            if vals:
                self.data[p] = vals
        self.periods = sorted(self.data, reverse=True)

    def get(self, period: Optional[str], name: str):
        """(value, row key used) or (None, None)."""
        if not period or period not in self.data:
            return None, None
        for key in ROWS[name]:
            if key in self.data[period]:
                return self.data[period][key], key
        return None, None

    @property
    def latest(self) -> Optional[str]:
        return self.periods[0] if self.periods else None

    def year_before(self, period: str, lo: int, hi: int) -> Optional[str]:
        for p in self.periods:
            d = _days(p, period)
            if d is not None and lo <= d <= hi:
                return p
        return None


def _m(mid, label, value=None, *, unit, basis, currency=None, period_end=None, source=None, kind="reported",
       formula=None, status=None, reason=None, note=None) -> dict:
    if status is None:
        status = "ok" if value is not None else "unavailable"
    if status != "ok":
        value = None
    if isinstance(value, float):
        value = round(value, 6) if unit in ("ratio", "percent", "per_share") else value
    return {"id": mid, "label": label, "value": value, "unit": unit, "currency": currency, "basis": basis,
            "period_end": period_end, "source": source, "kind": kind, "formula": formula, "status": status,
            "reason": reason if status != "ok" else None, "note": note}


def _ratio(num, den, *, pct=False) -> Optional[float]:
    if num is None or den is None or den == 0:
        return None
    r = num / den
    return r * 100 if pct else r


def normalize_currency(code: Optional[str]):
    """(major currency, divisor) for a provider price currency; minor units such as GBp -> ("GBP", 100)."""
    if not code or not isinstance(code, str):
        return None, 1.0
    if code in _MINOR:
        return _MINOR[code]
    return code.upper(), 1.0


# ---------------------------------------------------------------------------------------------------------- build
def build(inst: market_data.Instrument, fetched: dict, *, now: Optional[datetime] = None) -> dict:
    """Pure: normalised fundamentals from the raw parts. `now` is injectable for staleness tests."""
    now = now or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    raw, errors = fetched["raw"], dict(fetched.get("errors") or {})
    info = raw.get("info") if isinstance(raw.get("info"), dict) else {}
    summ = fetched.get("summary") or classify_summary(info, [], None)
    fallback = summ["state"] != "ok"
    act = raw.get("actions")
    meta = (act.get("meta") if isinstance(act, dict) else None) or {}
    psrc = "provider summary" if not fallback else "provider chart metadata"
    sreason = None if not fallback else (describe_summary(summ) + " This field is only available from that service.")
    qtype = str(info.get("quoteType") or (meta.get("instrumentType") if fallback else "") or "").upper() or None
    warnings: List[str] = []
    if fallback:
        warnings.append(describe_summary(summ) + " Statements, prices and dividends come from Yahoo's other services; "
                        "sector, industry, business summary, shares outstanding, payout ratio, indicated dividend yield "
                        "and earnings dates are unavailable until it answers again.")

    inc_t, inc_a, inc_q = Frame(raw.get("income_ttm")), Frame(raw.get("income_annual")), Frame(raw.get("income_quarterly"))
    bal_a, bal_q = Frame(raw.get("balance_annual")), Frame(raw.get("balance_quarterly"))
    cf_t, cf_a = Frame(raw.get("cashflow_ttm")), Frame(raw.get("cashflow_annual"))
    has_statements = any(f.periods for f in (inc_t, inc_a, inc_q, bal_a, bal_q, cf_t, cf_a))
    name = info.get("longName") or info.get("shortName") or (meta.get("longName") or meta.get("shortName") if fallback else None)
    diagnostics = {"summary_service": summ["state"], "http_status": summ.get("http_status"),
                   "provider_code": summ.get("provider_code"), "fallback": fallback,
                   "requested": list(fetched.get("requested") or [])}
    if not name and not qtype and not has_statements:
        chart_failed = "actions" in errors
        if fallback and (chart_failed or summ["state"] not in ("not_found", "empty")):
            return {"status": "provider_unavailable", "instrument": inst.to_dict(), "provider": PROVIDER,
                    "message": describe_summary(summ) + (" The price service also failed." if chart_failed else
                                                         " No other Yahoo service returned data either."),
                    "parts": _parts(errors, raw), "diagnostics": diagnostics, "sections": [], "warnings": [],
                    "disclaimer": DISCLAIMER}
        why = ("Yahoo reported the symbol as not found" if summ["state"] == "not_found" else
               "Yahoo returned no company summary") + " and has no price history or statements for it"
        return {"status": "no_data", "message": f"The provider has no data for {inst.yahoo_symbol} ({why}).",
                "instrument": inst.to_dict(), "provider": PROVIDER, "parts": _parts(errors, raw),
                "diagnostics": diagnostics, "sections": [], "warnings": [], "disclaimer": DISCLAIMER}

    trade_cur_raw = info.get("currency") or (meta.get("currency") if fallback else None) or inst.currency_hint
    trade_cur, minor_div = normalize_currency(trade_cur_raw)
    probe = raw.get("currency_probe") if isinstance(raw.get("currency_probe"), str) else None
    fin_cur_raw = info.get("financialCurrency") or (probe if fallback else None)
    fin_src = "provider summary" if info.get("financialCurrency") else \
        "currency code on the provider's statement values" if fin_cur_raw else "provider summary"
    fin_cur, _ = normalize_currency(fin_cur_raw)
    same_cur = bool(trade_cur and fin_cur and trade_cur == fin_cur)
    if fin_cur is None:
        cur_reason = "The provider does not state the currency of the financial statements, so ratios that combine " \
                     "the market price with statement figures are withheld." + (f" ({describe_summary(summ)})" if fallback else "")
    elif not same_cur:
        cur_reason = (f"Market data is in {trade_cur_raw} and the financial statements are in {fin_cur}. No currency "
                      f"conversion is applied, so ratios that combine the two are withheld.")
    else:
        cur_reason = None
    if cur_reason and has_statements:
        warnings.append(cur_reason)
    if minor_div != 1.0:
        warnings.append(f"Prices are quoted in {trade_cur_raw} (1/{int(minor_div)} of {trade_cur}). Market "
                        f"capitalisation is shown in {trade_cur}, as the provider reports it.")

    sections = []
    # ---- profile
    summary = info.get("longBusinessSummary")
    if isinstance(summary, str) and len(summary) > SUMMARY_MAX_CHARS:
        summary = summary[:SUMMARY_MAX_CHARS - 1].rstrip() + "…"
    exch = info.get("fullExchangeName") or info.get("exchange") or (meta.get("fullExchangeName") or
                                                                     meta.get("exchangeName") if fallback else None)
    prof = [
        _m("name", "Company name", _txt(name), unit="text", basis="profile", source=psrc),
        _m("symbol", "Symbol", inst.yahoo_symbol, unit="text", basis="profile", source="request"),
        _m("exchange", "Exchange", _txt(exch), unit="text", basis="profile", source=psrc),
        _m("asset_type", "Asset type", _txt(qtype), unit="text", basis="profile", source=psrc),
        _m("sector", "Sector", _txt(info.get("sector")), unit="text", basis="profile", source="provider summary",
           reason=sreason or "The provider reports no sector (common for ETFs, indices and some listings)."),
        _m("industry", "Industry", _txt(info.get("industry")), unit="text", basis="profile", source="provider summary",
           reason=sreason or "The provider reports no industry."),
        _m("country", "Country", _txt(info.get("country")), unit="text", basis="profile", source="provider summary",
           reason=sreason),
        _m("currency", "Trading currency", _txt(trade_cur_raw), unit="text", basis="profile", source=psrc),
        _m("financial_currency", "Reporting currency", _txt(fin_cur_raw), unit="text", basis="profile",
           source=fin_src, reason="The provider does not state the reporting currency."),
        _m("summary", "Business summary", _txt(summary), unit="text", basis="profile", source="provider summary",
           reason=sreason),
    ]
    sections.append({"id": "profile", "label": "Company information", "metrics": prof})

    if qtype and qtype not in _EQUITY_TYPES:
        what = "funds and ETFs" if qtype in _FUND_TYPES else "indices" if qtype == "INDEX" else f"{qtype.lower()} instruments"
        if qtype in _FUND_TYPES:
            sections.append({"id": "fund", "label": "Fund facts", "metrics": _fund_facts(info, trade_cur_raw, sreason)})
            divs, actions = _dividends_and_actions(raw.get("actions"), info, cur_reason, today, errors, fund=True,
                                                    price_currency=trade_cur_raw)
            sections.append({"id": "dividends", "label": "Distributions", "metrics": divs})
            warnings.append(f"Company financial statements are not reported for {what}; the profile, fund facts "
                            f"and trailing distributions are shown.")
            return _result(inst, name, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason,
                           periods={}, qtype=qtype, status="ok", now=now, corporate_actions=actions,
                           diagnostics=diagnostics)
        warnings.append(f"Company financial statements are not reported for {what}; only the profile is shown.")
        return _result(inst, name, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason,
                       periods={}, qtype=qtype, status="ok", now=now, diagnostics=diagnostics)

    # ---- market (current)
    mcap = _finite(info.get("marketCap"))
    shares = _finite(info.get("sharesOutstanding"))
    vm = _valuation_row(raw.get("valuation"), "Market Cap") if fallback else (None, None)
    if fallback and vm[0] is not None:
        market_cap = _m("market_cap", "Market capitalisation", vm[0] if vm[0] > 0 else None, unit="money",
                        currency=trade_cur, basis="current", period_end=vm[1],
                        source="provider valuation measures (fundamentals-timeseries service)",
                        note="Used because the company-summary service was unavailable; dated by the provider"
                             + ("." if vm[1] else " (no date given)."))
    else:
        market_cap = _m("market_cap", "Market capitalisation", mcap if mcap and mcap > 0 else None, unit="money",
                        currency=trade_cur, basis="current", source="provider summary",
                        reason=sreason or "The provider reports no market capitalisation.")
    market = [
        market_cap,
        _m("shares_outstanding", "Shares outstanding", shares if shares and shares > 0 else None, unit="shares",
           basis="current", source="provider summary", reason=sreason),
    ]

    # ---- income: TTM preferred, else latest fiscal year
    ttm_p = inc_t.latest
    if ttm_p:
        inc_f, inc_p, inc_basis, inc_src = inc_t, ttm_p, "ttm", "income statement (trailing 12 months)"
    else:
        inc_f, inc_p, inc_basis, inc_src = inc_a, inc_a.latest, "annual", "income statement (latest fiscal year)"
        if inc_a.latest:
            warnings.append("No trailing-twelve-month income statement was returned; income figures are from the "
                            "latest fiscal year.")

    def stmt(f, p, key, label, basis, src, unit="money", reason=None):
        v, used = f.get(p, key)
        return _m(key, label, v, unit=unit, currency=fin_cur if unit in ("money", "per_share") else None, basis=basis,
                  period_end=p, source=f"{src} · {used}" if used else src,
                  reason=reason or ("No income statement was returned." if not p else
                                    f"The provider's statement has no {label.lower()} line."))

    rev = stmt(inc_f, inc_p, "revenue", "Revenue", inc_basis, inc_src)
    gp = stmt(inc_f, inc_p, "gross_profit", "Gross profit", inc_basis, inc_src,
              reason=None if not inc_p else "The provider's statement has no gross-profit line (common for banks, "
                                            "insurers and other financial companies).")
    oi = stmt(inc_f, inc_p, "operating_income", "Operating income", inc_basis, inc_src)
    ni = stmt(inc_f, inc_p, "net_income", "Net income (to common)", inc_basis, inc_src)
    eps = stmt(inc_f, inc_p, "eps_diluted", "Diluted EPS", inc_basis, inc_src, unit="per_share")
    t_eps = _finite(info.get("trailingEps"))
    if eps["value"] is None and inc_basis == "ttm" and t_eps is not None:
        eps = _m("eps_diluted", "Diluted EPS", t_eps, unit="per_share", currency=fin_cur, basis="ttm", period_end=None,
                 kind="provider_computed", source="provider summary (trailing EPS)",
                 note="The trailing-twelve-month statement has no EPS line; this is the provider's own trailing EPS, "
                      "whose period end the provider does not state.")
    ebitda = stmt(inc_f, inc_p, "ebitda", "EBITDA", inc_basis, inc_src)
    R, G, O, N, E = rev["value"], gp["value"], oi["value"], ni["value"], ebitda["value"]

    def margin(mid, label, num, num_label):
        if R is None:
            return _m(mid, label, unit="percent", basis=inc_basis, period_end=inc_p, kind="computed",
                      formula=f"{num_label} ÷ revenue", reason="Revenue is unavailable.")
        if R <= 0:
            return _m(mid, label, unit="percent", basis=inc_basis, period_end=inc_p, kind="computed",
                      formula=f"{num_label} ÷ revenue", status="not_meaningful", reason="Revenue is zero or negative.")
        if num is None:
            return _m(mid, label, unit="percent", basis=inc_basis, period_end=inc_p, kind="computed",
                      formula=f"{num_label} ÷ revenue", reason=f"{num_label.capitalize()} is unavailable.")
        return _m(mid, label, _ratio(num, R, pct=True), unit="percent", basis=inc_basis, period_end=inc_p,
                  kind="computed", formula=f"{num_label} ÷ revenue (same statement and period)", source=inc_src)

    perf = [rev, gp, oi, ni, eps, ebitda,
            margin("gross_margin", "Gross margin", G, "gross profit"),
            margin("operating_margin", "Operating margin", O, "operating income"),
            margin("net_margin", "Net margin", N, "net income")]
    perf += _growth(inc_a, inc_q, fin_cur)

    # ---- balance sheet: the most recent of quarterly / annual (point in time)
    bal_f, bal_p = (bal_q, bal_q.latest) if (bal_q.latest or "") >= (bal_a.latest or "") and bal_q.latest else (bal_a, bal_a.latest)
    bsrc = "balance sheet (quarterly)" if bal_f is bal_q else "balance sheet (annual)"

    def bal(key, label, reason=None):
        v, used = bal_f.get(bal_p, key)
        return _m(key, label, v, unit="money", currency=fin_cur, basis="point_in_time", period_end=bal_p,
                  source=f"{bsrc} · {used}" if used else bsrc,
                  reason=reason or ("No balance sheet was returned." if not bal_p else
                                    f"The provider's balance sheet has no {label.lower()} line."))
    ta, tl = bal("total_assets", "Total assets"), bal("total_liabilities", "Total liabilities")
    cash, cash_st = bal("cash", "Cash and equivalents"), bal("cash_st", "Cash and short-term investments")
    debt, eq = bal("total_debt", "Total debt"), bal("equity", "Shareholders' equity")
    balance = [ta, tl, cash, cash_st, debt, eq]

    # ---- cash flow: TTM preferred, else latest fiscal year
    if cf_t.latest:
        cf_f, cf_p, cf_basis, cf_src = cf_t, cf_t.latest, "ttm", "cash-flow statement (trailing 12 months)"
    else:
        cf_f, cf_p, cf_basis, cf_src = cf_a, cf_a.latest, "annual", "cash-flow statement (latest fiscal year)"

    def cfm(key, label):
        v, used = cf_f.get(cf_p, key)
        return _m(key, label, v, unit="money", currency=fin_cur, basis=cf_basis, period_end=cf_p,
                  source=f"{cf_src} · {used}" if used else cf_src,
                  reason="No cash-flow statement was returned." if not cf_p else
                  f"The provider's cash-flow statement has no {label.lower()} line.")
    ocf, capex, fcf = cfm("operating_cash_flow", "Operating cash flow"), cfm("capex", "Capital expenditure"), \
        cfm("free_cash_flow", "Free cash flow")
    if fcf["value"] is None and ocf["value"] is not None and capex["value"] is not None:
        fcf = _m("free_cash_flow", "Free cash flow", ocf["value"] + capex["value"], unit="money", currency=fin_cur,
                 basis=cf_basis, period_end=cf_p, kind="computed", source=cf_src,
                 formula="operating cash flow + capital expenditure (capital expenditure is reported as negative)")
    cashflow = [ocf, capex, fcf]

    # ---- valuation (computed here; only with matching currencies)
    def val(mid, label, num, num_label, den, den_label, basis, period_end, *, nonpos_reason):
        formula = f"{num_label} ÷ {den_label}"
        if cur_reason:
            return _m(mid, label, unit="ratio", basis=basis, period_end=period_end, kind="computed", formula=formula,
                      status="withheld", reason=cur_reason)
        if num is None or den is None:
            missing = num_label if num is None else den_label
            return _m(mid, label, unit="ratio", basis=basis, period_end=period_end, kind="computed", formula=formula,
                      reason=f"{missing.capitalize()} is unavailable.")
        if den <= 0:
            return _m(mid, label, unit="ratio", basis=basis, period_end=period_end, kind="computed", formula=formula,
                      status="not_meaningful", reason=nonpos_reason)
        return _m(mid, label, num / den, unit="ratio", basis=basis, period_end=period_end, kind="computed",
                  formula=formula, note="Current market value over the stated financial period.")

    mc = market_cap["value"]
    ev = None
    cash_for_ev = cash_st["value"] if cash_st["value"] is not None else cash["value"]
    if not cur_reason and mc is not None and debt["value"] is not None and cash_for_ev is not None:
        ev = mc + debt["value"] - cash_for_ev
    valuation = [
        val("pe_ttm", "P/E" + (" (trailing)" if inc_basis == "ttm" else " (latest fiscal year)"), mc,
            "market capitalisation", N, "net income to common", inc_basis, inc_p,
            nonpos_reason="Net income is zero or negative, so P/E is not meaningful."),
        # Forward P/E only from the summary: the valuation-measures series disagreed with it in a live check
        # (RELIANCE.NS 24.6 vs 18.7 on 2026-11-28), so it is not substituted when the summary is unavailable.
        _forward_pe(info.get("forwardPE"), cur_reason, missing=sreason),
        val("pb", "P/B", mc, "market capitalisation", eq["value"], "shareholders' equity", "point_in_time", bal_p,
            nonpos_reason="Shareholders' equity is zero or negative, so P/B is not meaningful."),
        val("ps_ttm", "P/S" + (" (trailing)" if inc_basis == "ttm" else " (latest fiscal year)"), mc,
            "market capitalisation", R, "revenue", inc_basis, inc_p,
            nonpos_reason="Revenue is zero or negative, so P/S is not meaningful."),
        _m("enterprise_value", "Enterprise value", ev, unit="money", currency=trade_cur, basis="current",
           period_end=bal_p, kind="computed", formula="market capitalisation + total debt − cash and short-term investments",
           status="withheld" if cur_reason else None,
           reason=cur_reason or "Market capitalisation, total debt or cash is unavailable."),
        val("ev_ebitda", "EV/EBITDA" + (" (trailing)" if inc_basis == "ttm" else " (latest fiscal year)"), ev,
            "enterprise value", E, "EBITDA", inc_basis, inc_p,
            nonpos_reason="EBITDA is zero or negative, so EV/EBITDA is not meaningful."),
    ]

    divs, actions = _dividends_and_actions(raw.get("actions"), info, cur_reason, today, errors, missing=sreason,
                                           price_currency=trade_cur_raw)
    dates = _dates(info, inc_t, inc_a, inc_q, bal_p, today, missing=sreason)

    periods = {"income": inc_p, "income_basis": inc_basis, "balance": bal_p, "cashflow": cf_p, "cashflow_basis": cf_basis,
               "annual": inc_a.latest, "quarterly": inc_q.latest}
    for label, p, limit in (("trailing-twelve-month income", ttm_p, QUARTER_STALE_DAYS),
                            ("quarterly income", inc_q.latest, QUARTER_STALE_DAYS),
                            ("annual income", inc_a.latest, ANNUAL_STALE_DAYS),
                            ("balance sheet", bal_p, QUARTER_STALE_DAYS if bal_f is bal_q else ANNUAL_STALE_DAYS)):
        d = _days(p, today)
        if d is not None and d > limit:
            warnings.append(f"The latest {label} period ends {p} ({d} days ago); newer figures may exist but were not "
                            f"returned by the provider.")
    if inc_q.latest and inc_t.latest and _days(inc_q.latest, inc_t.latest) and _days(inc_q.latest, inc_t.latest) > 100:
        warnings.append(f"The quarterly income statement ends {inc_q.latest}, earlier than the trailing-twelve-month "
                        f"figures ({inc_t.latest}); quarterly growth, where shown, refers to that older quarter.")
    if not has_statements:
        warnings.append("The provider returned no financial statements for this instrument.")

    sections += [
        {"id": "market", "label": "Market data", "metrics": market},
        {"id": "performance", "label": "Financial performance", "metrics": perf},
        {"id": "balance", "label": "Balance sheet", "metrics": balance},
        {"id": "cashflow", "label": "Cash flow", "metrics": cashflow},
        {"id": "valuation", "label": "Valuation", "metrics": valuation},
        {"id": "dividends", "label": "Dividends", "metrics": divs},
        {"id": "dates", "label": "Reporting dates", "metrics": dates},
    ]
    return _result(inst, name, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason,
                   periods=periods, qtype=qtype, status="ok" if has_statements else "partial", now=now,
                   corporate_actions=actions, diagnostics=diagnostics)


def _txt(v) -> Optional[str]:
    if v is None:
        return None
    s = " ".join(str(v).split())
    return s[:SUMMARY_MAX_CHARS] if s else None


def _growth(inc_a: Frame, inc_q: Frame, fin_cur) -> List[dict]:
    out = []
    a1 = inc_a.latest
    a0 = inc_a.year_before(a1, 330, 400) if a1 else None
    q1 = inc_q.latest
    q0 = inc_q.year_before(q1, 350, 380) if q1 else None
    for mid, label, f, p1, p0, key, basis, src in (
            ("revenue_growth_annual", "Revenue growth (fiscal year over prior year)", inc_a, a1, a0, "revenue", "annual",
             "income statement (annual)"),
            ("revenue_growth_quarter_yoy", "Revenue growth (latest quarter vs same quarter a year earlier)", inc_q, q1, q0,
             "revenue", "quarterly", "income statement (quarterly)"),
            ("eps_growth_annual", "Diluted EPS growth (fiscal year over prior year)", inc_a, a1, a0, "eps_diluted",
             "annual", "income statement (annual)")):
        formula = f"{'revenue' if key == 'revenue' else 'diluted EPS'} in the period ending {p1 or '—'} ÷ the period " \
                  f"ending {p0 or '—'} − 1"
        if not p1:
            out.append(_m(mid, label, unit="percent", basis=basis, kind="computed", formula=formula, source=src,
                          reason="No statement of this frequency was returned."))
            continue
        if not p0:
            out.append(_m(mid, label, unit="percent", basis=basis, period_end=p1, kind="computed", formula=formula,
                          source=src, reason="The provider did not return the comparable period a year earlier "
                                             "(missing or non-consecutive periods are never bridged)."))
            continue
        v1, _ = f.get(p1, key)
        v0, _ = f.get(p0, key)
        if v1 is None or v0 is None:
            out.append(_m(mid, label, unit="percent", basis=basis, period_end=p1, kind="computed", formula=formula,
                          source=src, reason="One of the two periods has no value for this line."))
        elif v0 <= 0:
            out.append(_m(mid, label, unit="percent", basis=basis, period_end=p1, kind="computed", formula=formula,
                          source=src, status="not_meaningful",
                          reason="The earlier period is zero or negative, so a growth rate is not meaningful."))
        else:
            out.append(_m(mid, label, (v1 / v0 - 1) * 100, unit="percent", basis=basis, period_end=p1, kind="computed",
                          formula=formula, source=src))
    return out


def _valuation_row(df, row: str):
    """(value of the 'Current' column, ISO date of the newest dated column) from yfinance valuation measures."""
    if not _has_rows(df):
        return None, None
    try:
        if row not in df.index:
            return None, None
        r = df.loc[row]
        val = _finite(r.get("Current")) if "Current" in df.columns else None
        dated = [c for c in df.columns if c != "Current"]
        iso = None
        if dated:
            try:
                iso = datetime.strptime(str(dated[0]), "%m/%d/%Y").strftime("%Y-%m-%d")
            except ValueError:
                iso = None
        return val, iso
    except Exception:  # noqa: BLE001
        return None, None


def _fund_facts(info: dict, trade_cur_raw, sreason) -> List[dict]:
    """Expense ratio and total assets for funds. A 2026-11-28 probe of 10 funds found `netExpenseRatio` already in
    percent (SPY 0.0945, VOO 0.03, GLD 0.4) and `totalAssets` only for US-listed funds; neither carries an as-of date."""
    er = _finite(info.get("netExpenseRatio"))
    ta = _finite(info.get("totalAssets"))
    cur, div = normalize_currency(trade_cur_raw)
    er_reason = sreason or ("The provider reports no expense ratio." if er is None else
                            "The provider's value is outside 0-5%, so it is not shown.")
    ta_reason = sreason or ("The provider reports no total assets (seen only for US-listed funds)." if ta is None else
                            "The fund trades in a minor currency unit; the unit of total assets is not verified.")
    return [
        _m("expense_ratio", "Expense ratio (net)", er if er is not None and 0 <= er <= 5 else None, unit="percent",
           basis="current", kind="reported", source="provider summary",
           note="As reported by the provider; it does not state an as-of date.", reason=er_reason),
        _m("total_assets_fund", "Total assets (fund)", ta if ta is not None and ta > 0 and div == 1.0 else None,
           unit="money", currency=cur, basis="current", kind="reported", source="provider summary",
           note="As reported by the provider; it does not state an as-of date.", reason=ta_reason),
    ]


def _forward_pe(value, cur_reason, source="provider summary (analyst estimate)", missing=None) -> dict:
    v = _finite(value)
    base = dict(unit="ratio", basis="forward", kind="provider_estimate", source=source,
                formula="price ÷ estimated next-fiscal-year EPS (provider-computed)",
                note="A forward estimate by analysts as aggregated by the provider, not a reported figure.")
    if cur_reason:
        return _m("pe_forward", "P/E (forward, estimate)", status="withheld", reason=cur_reason, **base)
    if v is None:
        return _m("pe_forward", "P/E (forward, estimate)", reason=missing or "The provider reports no forward estimate.",
                  **base)
    if v <= 0:
        return _m("pe_forward", "P/E (forward, estimate)", status="not_meaningful",
                  reason="Estimated forward EPS is zero or negative.", **base)
    return _m("pe_forward", "P/E (forward, estimate)", v, **base)


def _dividends_and_actions(df, info, cur_reason, today, errors, fund=False, missing=None, price_currency=None):
    """Trailing dividends / yield from ONE price+dividend series (same units), plus splits in the series."""
    df = _chart_frame(df)
    src = "provider daily price and dividend series (5 years, unadjusted for dividends)"
    out, actions = [], {"splits": [], "last_split": None, "dividend_events_5y": None, "note": None}
    events, close, last_day, ok = [], None, None, False
    try:
        if df is not None and not getattr(df, "empty", True) and "Close" in df.columns:
            closes = [(_date_str(i), _finite(c)) for i, c in zip(df.index, df["Close"].tolist())]
            closes = [(d, c) for d, c in closes if d and c and c > 0]
            if closes:
                last_day, close = closes[-1]
                ok = True
            if "Dividends" in df.columns:
                events = [(_date_str(i), _finite(v)) for i, v in zip(df.index, df["Dividends"].tolist())]
                events = [(d, v) for d, v in events if d and v and v > 0]
            if "Stock Splits" in df.columns:
                for i, v in zip(df.index, df["Stock Splits"].tolist()):
                    fv = _finite(v)
                    if fv and fv > 0 and fv != 1:
                        actions["splits"].append({"date": _date_str(i), "ratio": _split_text(fv)})
    except Exception:  # noqa: BLE001
        ok = False
    last_split_date, last_split = _epoch_date(info.get("lastSplitDate")), info.get("lastSplitFactor")
    if last_split_date and isinstance(last_split, str) and len(last_split) <= 16:
        actions["last_split"] = {"date": last_split_date, "ratio": last_split}
    if not ok:
        why = "The price and dividend series could not be retrieved." if "actions" in errors else \
            "The provider returned no price series for dividends."
        out.append(_m("dividends_ttm", "Dividends per share (trailing 12 months)", unit="per_share", basis="ttm",
                      kind="computed", source=src, reason=why))
        out.append(_m("dividend_yield_ttm", "Dividend yield (trailing 12 months)", unit="percent", basis="ttm",
                      kind="computed", source=src, reason=why))
    else:
        start = (datetime.strptime(last_day, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
        ttm = [v for d, v in events if d > start]
        total = sum(ttm)
        price_cur = info.get("currency") or price_currency
        note0 = None if events else "No dividend events in the provider's 5-year series."
        out.append(_m("dividends_ttm", "Dividends per share (trailing 12 months)", total, unit="per_share",
                      currency=price_cur, basis="ttm", period_end=last_day, kind="computed", source=src,
                      formula=f"sum of dividends with ex-date after {start}", note=note0 or f"{len(ttm)} payment(s)."))
        out.append(_m("dividend_yield_ttm", "Dividend yield (trailing 12 months)", total / close * 100, unit="percent",
                      basis="ttm", period_end=last_day, kind="computed", source=src,
                      formula=f"trailing dividends ÷ close on {last_day} (same series and currency)", note=note0))
        out.append(_m("last_dividend", "Most recent dividend (ex-date)", events[-1][1] if events else None,
                      unit="per_share", currency=price_cur, basis="point_in_time",
                      period_end=events[-1][0] if events else None, kind="reported", source=src,
                      reason="No dividend events in the provider's 5-year series."))
        actions["dividend_events_5y"] = len(events)
    actions["note"] = ("Price history in this app is split- and dividend-adjusted by the provider; splits and dividends "
                       "listed here are the provider's records over the last 5 years.")
    if fund:
        return out, actions
    fy = _finite(info.get("dividendYield"))
    base = dict(unit="percent", basis="forward", kind="provider_computed", source="provider summary",
                formula="indicated annual dividend ÷ price (provider-computed)")
    if cur_reason:
        out.append(_m("dividend_yield_forward", "Dividend yield (indicated, provider)", status="withheld",
                      reason=cur_reason, **base))
    else:
        out.append(_m("dividend_yield_forward", "Dividend yield (indicated, provider)", fy if fy is not None and fy >= 0
                      else None, reason=missing or "The provider reports no indicated dividend yield.", **base))
    pr = _finite(info.get("payoutRatio"))
    out.append(_m("payout_ratio", "Payout ratio (provider)", pr * 100 if pr is not None and pr >= 0 else None,
                  unit="percent", basis="ttm", kind="provider_computed", source="provider summary",
                  formula="dividends ÷ net income (provider-computed)",
                  reason=missing or "The provider reports no payout ratio."))
    return out, actions


def _split_text(f: float) -> str:
    if f >= 1:
        return f"{f:g}:1"
    inv = 1 / f
    return f"1:{inv:g}" if abs(inv - round(inv)) < 1e-6 else f"{f:g}:1"


def _dates(info, inc_t: Frame, inc_a: Frame, inc_q: Frame, bal_p, today, missing=None) -> List[dict]:
    last_e, next_e = _epoch_date(info.get("earningsTimestamp")), _epoch_date(info.get("earningsTimestampStart"))
    d = lambda mid, label, v, src, reason=None, note=None, basis="profile": _m(  # noqa: E731
        mid, label, v, unit="date", basis=basis, source=src, reason=reason, note=note)
    return [
        d("ttm_period_end", "Trailing-12-month period ends", inc_t.latest, "income statement (TTM)"),
        d("annual_period_end", "Latest fiscal year ends", inc_a.latest, "income statement (annual)"),
        d("quarter_period_end", "Latest reported quarter ends", inc_q.latest, "income statement (quarterly)"),
        d("balance_period_end", "Balance sheet date", bal_p, "balance sheet"),
        d("last_earnings", "Last earnings date", last_e if last_e and last_e <= today else None, "provider summary",
          reason=missing or "The provider reports no past earnings date."),
        d("next_earnings", "Next earnings date (provider estimate)", next_e if next_e and next_e > today else None,
          "provider summary", reason=missing or "The provider reports no upcoming earnings date.",
          note="Scheduled or estimated by the provider; it can change.", basis="forward"),
    ]


def _parts(errors: dict, raw: dict) -> dict:
    out = {}
    for p in PARTS + FALLBACK_PARTS:
        if p in errors:
            out[p] = "error"
        elif p not in raw:
            out[p] = "not_requested"
        else:
            v = raw.get(p)
            if p == "info":
                out[p] = "ok" if isinstance(v, dict) and len(v) >= 3 else "empty"
            elif p == "currency_probe":
                out[p] = "ok" if isinstance(v, str) and v else "empty"
            else:
                out[p] = "ok" if _has_rows(_chart_frame(v)) else "empty"
    return out


def _result(inst, name, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason, *, periods,
            qtype, status, now, corporate_actions=None, diagnostics=None) -> dict:
    failed = sorted(p for p in errors if p != "info")      # the summary failure has its own warning
    if failed:
        warnings.append("Some provider requests failed and their figures are shown as unavailable: "
                        + ", ".join(p.replace("_", " ") for p in failed) + ".")
    return {"status": status, "instrument": inst.to_dict(), "provider": PROVIDER, "asset_type": qtype,
            "name": _txt(name), "diagnostics": diagnostics,
            "currency": {"trading": trade_cur_raw, "reporting": fin_cur_raw, "consistent": same_cur,
                         "note": cur_reason},
            "periods": periods, "sections": sections, "corporate_actions": corporate_actions,
            "warnings": warnings, "parts": _parts(errors, raw), "computed_at": now.replace(microsecond=0).isoformat(),
            "disclaimer": DISCLAIMER}


# ---------------------------------------------------------------------------------------------------------- service
def _key(inst) -> str:
    return f"f|{inst.key}"


def cached(raw_symbol: str) -> Optional[dict]:
    """Cached fundamentals or None. Never contacts the provider (watchlist and comparison views use this)."""
    inst = market_data.resolve_instrument(raw_symbol)
    hit = _cache.get(_key(inst))
    if not hit:
        return None
    payload, age_s, _ = hit
    return {**payload, "from_cache": True, "cache_age_seconds": round(age_s, 1)}


def get(raw_symbol: str, *, force: bool = False) -> dict:
    """Fundamentals for one symbol. Raises market_data.InvalidSymbol / RateLimited / ProviderError."""
    inst = market_data.resolve_instrument(raw_symbol)
    key = _key(inst)
    if not force:
        hit = _cache.get(key)
        if hit:
            payload, age_s, _ = hit
            with _stats_lock:
                STATS["cache_hits"] += 1
            return {**payload, "from_cache": True, "cache_age_seconds": round(age_s, 1)}
    failed = _fail.get(key)
    if failed:
        (kind, msg), age_s, _ = failed
        wait = max(1, int(config.FUNDAMENTALS_FAILURE_TTL_SECONDS - age_s))
        if kind == "rate_limited":
            raise market_data.RateLimited(f"{msg} (recent failure, not retried for {wait}s)")
        raise market_data.ProviderError(f"{msg} (recent failure, not retried for {wait}s)", kind="recent_failure")

    def work():
        t0 = time.perf_counter()
        with _stats_lock:
            STATS["fetches"] += 1
        fetched = fetch_raw(inst)
        out = build(inst, fetched)
        out["retrieved_ts"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        d = out.get("diagnostics") or {}
        # One sanitised line per provider fetch: states and HTTP status only (no URLs, cookies, crumbs or bodies).
        _log.info("fundamentals %s status=%s summary=%s http=%s fallback=%s parts=%s latency_ms=%s", inst.yahoo_symbol,
                  out.get("status"), d.get("summary_service"), d.get("http_status"), d.get("fallback"),
                  ",".join(f"{k}:{v}" for k, v in sorted((out.get("parts") or {}).items()) if v != "not_requested"),
                  out["latency_ms"])
        return out

    try:
        payload = _flight.do(key, work)
    except market_data.RateLimited as e:
        _fail.set(key, ("rate_limited", security.redact(str(e))), config.FUNDAMENTALS_FAILURE_TTL_SECONDS)
        raise
    except market_data.ProviderError as e:
        _fail.set(key, ("error", security.redact(str(e))), config.FUNDAMENTALS_FAILURE_TTL_SECONDS)
        raise
    if payload.get("status") == "provider_unavailable":
        # Yahoo could not be used at all: an error (502), never "no company data". Not retried for a short while.
        _fail.set(key, ("error", payload["message"]), config.FUNDAMENTALS_FAILURE_TTL_SECONDS)
        raise market_data.ProviderError(payload["message"], kind="provider_unavailable")
    if payload.get("status") == "no_data":
        _cache.set(key, payload, config.FUNDAMENTALS_FAILURE_TTL_SECONDS)     # short: may be a transient outage
    elif (payload.get("diagnostics") or {}).get("fallback") or any(
            v == "error" for k, v in (payload.get("parts") or {}).items() if k != "info"):
        _cache.set(key, payload, config.FUNDAMENTALS_DEGRADED_TTL_SECONDS)    # incomplete: retry the provider sooner
    else:
        _cache.set(key, payload, config.FUNDAMENTALS_TTL_SECONDS)
    return {**payload, "from_cache": False, "cache_age_seconds": 0.0}


def metric(payload: Optional[dict], mid: str) -> Optional[dict]:
    for s in (payload or {}).get("sections", []):
        for m in s["metrics"]:
            if m["id"] == mid:
                return m
    return None


def clear_cache() -> None:
    """Drop cached results (tests, and nothing else)."""
    for c in (_cache, _fail):
        with c._lock:
            c._d.clear()
