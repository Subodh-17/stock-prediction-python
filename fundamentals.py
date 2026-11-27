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

Bounded: one cached result per instrument (FUNDAMENTALS_TTL_SECONDS), a short negative cache for failures, single-flight
per instrument, at most FUNDAMENTALS_CONCURRENCY provider calls in flight process-wide, provider rate limits surfaced as
market_data.RateLimited.
"""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Callable, Dict, List, Optional

import config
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


class _Ticker:
    """Indirection so tests can supply fake tickers (no network)."""
    factory: Callable = None


def _ticker(sym: str):
    if _Ticker.factory is not None:
        return _Ticker.factory(sym)
    import yfinance as yf
    return yf.Ticker(sym)


# ---------------------------------------------------------------------------------------------------------- fetch
def _is_rate_limit(e: BaseException) -> bool:
    msg = str(e).lower()
    return type(e).__name__ == "YFRateLimitError" or "429" in msg or "too many requests" in msg or "rate limit" in msg


def _call(sym: str, part: str):
    t = _ticker(sym)
    if part == "info":
        return t.info or {}
    if part == "actions":
        return t.history(period="5y", interval="1d", actions=True, auto_adjust=False)
    kind, freq = part.split("_")
    freq = {"ttm": "trailing", "annual": "yearly", "quarterly": "quarterly"}[freq]
    fn = {"income": t.get_income_stmt, "balance": t.get_balance_sheet, "cashflow": t.get_cashflow}[kind]
    return fn(freq=freq)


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


def chart_safe(e: BaseException) -> str:
    import chart_data
    return chart_data.safe_error_message(e, 160)


def fetch_raw(inst: market_data.Instrument) -> dict:
    """All parts for one instrument. The provider summary is requested first: an unknown symbol stops there (one call),
    an index needs nothing else, and funds only need the dividend series. Statements are requested only for equities
    (or when the summary itself failed). Raises market_data.RateLimited if the provider rate-limited any part."""
    sym = inst.yahoo_symbol
    raw, errors = {}, {}
    _, info, err = _fetch_part(sym, "info")
    raw["info"] = info if isinstance(info, dict) else None
    if err:
        errors["info"] = err
    if err == "rate_limited":
        raise market_data.RateLimited(f"Yahoo rate-limited the fundamentals request for {sym}.")
    qtype = str((info or {}).get("quoteType") or "").upper()
    known = bool(info) and (qtype or info.get("longName") or info.get("shortName"))
    if not err and not known:
        parts = []                                        # unknown symbol: nothing else to ask for
    elif qtype == "INDEX":
        parts = []
    elif qtype in _FUND_TYPES:
        parts = ["actions"]
    elif qtype and qtype not in _EQUITY_TYPES:
        parts = []
    else:
        parts = [p for p in PARTS if p != "info"]
    futures = [_POOL.submit(_fetch_part, sym, p) for p in parts]
    for f in futures:
        part, value, perr = f.result()
        raw[part] = value
        if perr:
            errors[part] = perr
    if any(v == "rate_limited" for v in errors.values()):
        raise market_data.RateLimited(f"Yahoo rate-limited the fundamentals request for {sym}.")
    return {"raw": raw, "errors": errors, "requested": ["info"] + parts}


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
    qtype = str(info.get("quoteType") or "").upper() or None
    warnings: List[str] = []

    inc_t, inc_a, inc_q = Frame(raw.get("income_ttm")), Frame(raw.get("income_annual")), Frame(raw.get("income_quarterly"))
    bal_a, bal_q = Frame(raw.get("balance_annual")), Frame(raw.get("balance_quarterly"))
    cf_t, cf_a = Frame(raw.get("cashflow_ttm")), Frame(raw.get("cashflow_annual"))
    has_statements = any(f.periods for f in (inc_t, inc_a, inc_q, bal_a, bal_q, cf_t, cf_a))
    name = info.get("longName") or info.get("shortName")
    if not name and not qtype and not has_statements:
        return {"status": "no_data", "message": f"The provider returned no company data for {inst.yahoo_symbol}.",
                "instrument": inst.to_dict(), "provider": PROVIDER, "parts": _parts(errors, raw),
                "sections": [], "warnings": [], "disclaimer": DISCLAIMER}

    trade_cur_raw = info.get("currency") or inst.currency_hint
    trade_cur, minor_div = normalize_currency(trade_cur_raw)
    fin_cur_raw = info.get("financialCurrency")
    fin_cur, _ = normalize_currency(fin_cur_raw)
    same_cur = bool(trade_cur and fin_cur and trade_cur == fin_cur)
    if fin_cur is None:
        cur_reason = "The provider does not state the currency of the financial statements, so ratios that combine " \
                     "the market price with statement figures are withheld."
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
    prof = [
        _m("name", "Company name", _txt(name), unit="text", basis="profile", source="provider summary"),
        _m("symbol", "Symbol", inst.yahoo_symbol, unit="text", basis="profile", source="request"),
        _m("exchange", "Exchange", _txt(info.get("fullExchangeName") or info.get("exchange")), unit="text",
           basis="profile", source="provider summary"),
        _m("asset_type", "Asset type", _txt(qtype), unit="text", basis="profile", source="provider summary"),
        _m("sector", "Sector", _txt(info.get("sector")), unit="text", basis="profile", source="provider summary",
           reason="The provider reports no sector (common for ETFs, indices and some listings)."),
        _m("industry", "Industry", _txt(info.get("industry")), unit="text", basis="profile", source="provider summary",
           reason="The provider reports no industry."),
        _m("country", "Country", _txt(info.get("country")), unit="text", basis="profile", source="provider summary"),
        _m("currency", "Trading currency", _txt(trade_cur_raw), unit="text", basis="profile", source="provider summary"),
        _m("financial_currency", "Reporting currency", _txt(fin_cur_raw), unit="text", basis="profile",
           source="provider summary", reason="The provider does not state the reporting currency."),
        _m("summary", "Business summary", _txt(summary), unit="text", basis="profile", source="provider summary"),
    ]
    sections.append({"id": "profile", "label": "Company information", "metrics": prof})

    if qtype and qtype not in _EQUITY_TYPES:
        what = "funds and ETFs" if qtype in _FUND_TYPES else "indices" if qtype == "INDEX" else f"{qtype.lower()} instruments"
        if qtype in _FUND_TYPES:
            divs, actions = _dividends_and_actions(raw.get("actions"), info, cur_reason, today, errors, fund=True)
            sections.append({"id": "dividends", "label": "Distributions", "metrics": divs})
            warnings.append(f"Company financial statements are not reported for {what}; the profile and trailing "
                            f"distributions are shown.")
            return _result(inst, info, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason,
                           periods={}, qtype=qtype, status="ok", now=now, corporate_actions=actions)
        warnings.append(f"Company financial statements are not reported for {what}; only the profile is shown.")
        return _result(inst, info, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason,
                       periods={}, qtype=qtype, status="ok", now=now)

    # ---- market (current)
    mcap = _finite(info.get("marketCap"))
    shares = _finite(info.get("sharesOutstanding"))
    market = [
        _m("market_cap", "Market capitalisation", mcap if mcap and mcap > 0 else None, unit="money", currency=trade_cur,
           basis="current", source="provider summary", reason="The provider reports no market capitalisation."),
        _m("shares_outstanding", "Shares outstanding", shares if shares and shares > 0 else None, unit="shares",
           basis="current", source="provider summary"),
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

    mc = market[0]["value"]
    ev = None
    cash_for_ev = cash_st["value"] if cash_st["value"] is not None else cash["value"]
    if not cur_reason and mc is not None and debt["value"] is not None and cash_for_ev is not None:
        ev = mc + debt["value"] - cash_for_ev
    valuation = [
        val("pe_ttm", "P/E" + (" (trailing)" if inc_basis == "ttm" else " (latest fiscal year)"), mc,
            "market capitalisation", N, "net income to common", inc_basis, inc_p,
            nonpos_reason="Net income is zero or negative, so P/E is not meaningful."),
        _forward_pe(info, cur_reason),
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

    divs, actions = _dividends_and_actions(raw.get("actions"), info, cur_reason, today, errors)
    dates = _dates(info, inc_t, inc_a, inc_q, bal_p, today)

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
    return _result(inst, info, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason,
                   periods=periods, qtype=qtype, status="ok" if has_statements else "partial", now=now,
                   corporate_actions=actions)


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


def _forward_pe(info: dict, cur_reason) -> dict:
    v = _finite(info.get("forwardPE"))
    base = dict(unit="ratio", basis="forward", kind="provider_estimate", source="provider summary (analyst estimate)",
                formula="price ÷ estimated next-fiscal-year EPS (provider-computed)",
                note="A forward estimate by analysts as aggregated by the provider, not a reported figure.")
    if cur_reason:
        return _m("pe_forward", "P/E (forward, estimate)", status="withheld", reason=cur_reason, **base)
    if v is None:
        return _m("pe_forward", "P/E (forward, estimate)", reason="The provider reports no forward estimate.", **base)
    if v <= 0:
        return _m("pe_forward", "P/E (forward, estimate)", status="not_meaningful",
                  reason="Estimated forward EPS is zero or negative.", **base)
    return _m("pe_forward", "P/E (forward, estimate)", v, **base)


def _dividends_and_actions(df, info, cur_reason, today, errors, fund=False):
    """Trailing dividends / yield from ONE price+dividend series (same units), plus splits in the series."""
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
        price_cur = info.get("currency")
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
                      else None, reason="The provider reports no indicated dividend yield.", **base))
    pr = _finite(info.get("payoutRatio"))
    out.append(_m("payout_ratio", "Payout ratio (provider)", pr * 100 if pr is not None and pr >= 0 else None,
                  unit="percent", basis="ttm", kind="provider_computed", source="provider summary",
                  formula="dividends ÷ net income (provider-computed)", reason="The provider reports no payout ratio."))
    return out, actions


def _split_text(f: float) -> str:
    if f >= 1:
        return f"{f:g}:1"
    inv = 1 / f
    return f"1:{inv:g}" if abs(inv - round(inv)) < 1e-6 else f"{f:g}:1"


def _dates(info, inc_t: Frame, inc_a: Frame, inc_q: Frame, bal_p, today) -> List[dict]:
    last_e, next_e = _epoch_date(info.get("earningsTimestamp")), _epoch_date(info.get("earningsTimestampStart"))
    d = lambda mid, label, v, src, reason=None, note=None, basis="profile": _m(  # noqa: E731
        mid, label, v, unit="date", basis=basis, source=src, reason=reason, note=note)
    return [
        d("ttm_period_end", "Trailing-12-month period ends", inc_t.latest, "income statement (TTM)"),
        d("annual_period_end", "Latest fiscal year ends", inc_a.latest, "income statement (annual)"),
        d("quarter_period_end", "Latest reported quarter ends", inc_q.latest, "income statement (quarterly)"),
        d("balance_period_end", "Balance sheet date", bal_p, "balance sheet"),
        d("last_earnings", "Last earnings date", last_e if last_e and last_e <= today else None, "provider summary",
          reason="The provider reports no past earnings date."),
        d("next_earnings", "Next earnings date (provider estimate)", next_e if next_e and next_e > today else None,
          "provider summary", reason="The provider reports no upcoming earnings date.",
          note="Scheduled or estimated by the provider; it can change.", basis="forward"),
    ]


def _parts(errors: dict, raw: dict) -> dict:
    out = {}
    for p in PARTS:
        if p in errors:
            out[p] = "error"
        elif p not in raw:
            out[p] = "not_requested"
        else:
            v = raw.get(p)
            out[p] = "empty" if v is None or (hasattr(v, "empty") and v.empty) or (isinstance(v, dict) and len(v) < 3) \
                else "ok"
    return out


def _result(inst, info, sections, warnings, errors, raw, trade_cur_raw, fin_cur_raw, same_cur, cur_reason, *, periods,
            qtype, status, now, corporate_actions=None) -> dict:
    failed = sorted(p for p in errors)
    if failed:
        warnings.append("Some provider requests failed and their figures are shown as unavailable: "
                        + ", ".join(p.replace("_", " ") for p in failed) + ".")
    return {"status": status, "instrument": inst.to_dict(), "provider": PROVIDER, "asset_type": qtype,
            "name": _txt(info.get("longName") or info.get("shortName")),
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
        return out

    try:
        payload = _flight.do(key, work)
    except market_data.RateLimited as e:
        _fail.set(key, ("rate_limited", security.redact(str(e))), config.FUNDAMENTALS_FAILURE_TTL_SECONDS)
        raise
    except market_data.ProviderError as e:
        _fail.set(key, ("error", security.redact(str(e))), config.FUNDAMENTALS_FAILURE_TTL_SECONDS)
        raise
    if payload.get("status") == "no_data" or all(v == "error" for v in payload.get("parts", {}).values()):
        _cache.set(key, payload, config.FUNDAMENTALS_FAILURE_TTL_SECONDS)     # short: may be a transient outage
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
