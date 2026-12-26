"""
research_workspace.py -- technical context, comparison, snapshots and watchlist research status (Sprint 6).

Read-only with respect to trading and the portfolio: nothing here constructs a broker, places or changes an order, or
reads or writes the paper portfolio. Market data comes through the existing shared paths only:
  * daily bars: screener.load_completed_bars (shared chart cache, per-request download budget, 3 downloads in flight,
    completed bars only -- a still-forming bar is never evaluated);
  * metrics: screener.evaluate (the screener's own SMA/RSI/Bollinger/volatility definitions, so the same symbol shows
    the same numbers everywhere) plus a few extra series from indicators.py;
  * fundamentals: fundamentals.get / fundamentals.cached.

Technical "interpretations" are fixed, documented rules (see RULES) that describe the CURRENT state of an indicator in
words. They are not signals and not predictions, and no rule combines indicators into a score.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import List, Optional

import numpy as np

import config
import fundamentals
import indicators
import json_store
import market_data
import research_store
import screener

SERIES_MAX = 260
RETURN_WINDOWS = (("1m", 21), ("3m", 63), ("6m", 126))
COMPARE_DEADLINE_SECONDS = 40.0
RULES = {
    "trend": "Close vs the 50- and 200-day simple moving averages: close > SMA 50 > SMA 200 is described as an uptrend, "
             "close < SMA 50 < SMA 200 as a downtrend, anything else as mixed (the screener's definition).",
    "rsi": "RSI 14 (Wilder): at or above 70 is conventionally called overbought, at or below 30 oversold, otherwise "
           "neutral. These are descriptive labels only.",
    "bollinger": "Bollinger Bands (20 days, 2 population standard deviations): the close is above the upper band, below "
                 "the lower band, or inside the bands.",
    "range": "Position of the close between the lowest and highest close of the completed daily bars in the window "
             "(about one year).",
    "volatility": "20-day annualised volatility of daily log returns, compared with the same measure over the whole "
                  "window: more than 1.25× is described as elevated, less than 0.8× as subdued, otherwise typical.",
    "volume": "Volume of the last completed bar vs the average of the 20 bars before it: ≥ 1.5× is described as above "
              "average, ≤ 0.5× as below average.",
}
DISCLAIMER = ("Descriptions of the current state of standard indicators on completed daily bars, using the fixed rules "
              "shown. They are not signals, not forecasts and not advice.")


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _r(x, d=4) -> Optional[float]:
    v = _f(x)
    return None if v is None else round(v, d)


def _fmt_price(val) -> str:
    """Format prices with 4 decimals when 0 < |v| < 1, else 2 decimals; avoids scientific notation (:g)."""
    v = _f(val)
    if v is None:
        return "—"
    return f"{v:,.{4 if 0 < abs(v) < 1 else 2}f}"


# ------------------------------------------------------------------------------------------------ technical context
def technical_from_bars(bars: List[dict]) -> dict:
    """Pure: metrics, rule-based descriptions and a compact chart series from completed daily bars (oldest first)."""
    ev = screener.evaluate(bars, {})
    m = dict(ev["metrics"])
    c = np.array([b["c"] for b in bars], float)
    n = len(c)
    i = n - 1
    sma20 = indicators.sma_strict(c, 20)
    ema20, ema50 = indicators.ema_seeded(c, 20), indicators.ema_seeded(c, 50)
    sma50, sma200 = indicators.sma_strict(c, screener.TREND_FAST), indicators.sma_strict(c, screener.TREND_SLOW)
    lo_b, mid_b, up_b = indicators.bollinger(c, 20, 2.0)
    last = lambda a: _r(a[i]) if n and len(a) == n else None  # noqa: E731
    m.update({"sma_20": last(sma20), "ema_20": last(ema20), "ema_50": last(ema50)})
    rets = {}
    for label, k in RETURN_WINDOWS:
        rets[label] = _r((c[i] / c[i - k] - 1) * 100) if n > k and c[i - k] > 0 else None
    rets["window"] = _r((c[i] / c[0] - 1) * 100) if n > 1 and c[0] > 0 else None
    hi_i, lo_i = (int(np.argmax(c)), int(np.argmin(c))) if n else (None, None)
    rng = {"high": _r(c[hi_i]) if n else None, "high_date": bars[hi_i]["t"] if n else None,
           "low": _r(c[lo_i]) if n else None, "low_date": bars[lo_i]["t"] if n else None,
           "pct_from_high": _r((c[i] / c[hi_i] - 1) * 100) if n else None,
           "pct_from_low": _r((c[i] / c[lo_i] - 1) * 100) if n and c[lo_i] > 0 else None,
           "position": _r((c[i] - c[lo_i]) / (c[hi_i] - c[lo_i])) if n and c[hi_i] > c[lo_i] else None}
    vol_window = None
    if n > 21:
        lr = np.diff(np.log(c))
        vol_window = _r(float(np.std(lr, ddof=1)) * math.sqrt(screener.TRADING_DAYS) * 100)
    m["volatility_window"] = vol_window

    desc = []

    def add(rid, state, text):
        desc.append({"id": rid, "state": state, "text": text, "rule": RULES[rid]})

    if m.get("trend"):
        add("trend", m["trend"], {"up": "Close is above its 50-day average, which is above its 200-day average (uptrend by this rule).",
                                  "down": "Close is below its 50-day average, which is below its 200-day average (downtrend by this rule).",
                                  "mixed": "The close and the 50- and 200-day averages are not in trend order (mixed)."}[m["trend"]])
    else:
        add("trend", "unavailable", "Not enough completed daily bars for a 200-day average.")
    rsi = m.get("rsi")
    if rsi is None:
        add("rsi", "unavailable", "Not enough bars for RSI 14.")
    else:
        st = "overbought" if rsi >= 70 else "oversold" if rsi <= 30 else "neutral"
        add("rsi", st, f"RSI 14 is {rsi:.1f}: " + {"overbought": "at or above 70 (conventionally called overbought).",
                                                  "oversold": "at or below 30 (conventionally called oversold).",
                                                  "neutral": "between 30 and 70 (neutral range)."}[st])
    pctb = m.get("pctb")
    if pctb is None:
        add("bollinger", "unavailable", "Not enough bars (or no band width) for Bollinger Bands 20/2.")
    else:
        st = "above_upper" if pctb > 1 else "below_lower" if pctb < 0 else "inside"
        add("bollinger", st, {"above_upper": "Close is above the upper Bollinger Band (20, 2).",
                              "below_lower": "Close is below the lower Bollinger Band (20, 2).",
                              "inside": f"Close is inside the Bollinger Bands (20, 2); %B is {pctb:.2f}."}[st])
    if rng["position"] is not None:
        add("range", "position", f"Close is {abs(rng['pct_from_high']):.1f}% below the window high of {_fmt_price(rng['high'])} "
                                 f"({rng['high_date']}) and {rng['pct_from_low']:.1f}% above the low of {_fmt_price(rng['low'])} "
                                 f"({rng['low_date']})." if rng["pct_from_high"] < 0 else
            f"Close is at the window high ({rng['high_date']}).")
    v20 = m.get("volatility_20d")
    if v20 is None or not vol_window:
        add("volatility", "unavailable", "Not enough bars for the volatility comparison.")
    else:
        ratio = v20 / vol_window
        st = "elevated" if ratio > 1.25 else "subdued" if ratio < 0.8 else "typical"
        add("volatility", st, f"20-day annualised volatility is {v20:.1f}%, {ratio:.2f}× the {vol_window:.1f}% of the "
                              f"whole window ({st}).")
    rv = m.get("rvol")
    if rv is None:
        add("volume", "unavailable", "Volume is not reported for this instrument (common for indices) or too few bars.")
    else:
        st = "above_average" if rv >= 1.5 else "below_average" if rv <= 0.5 else "typical"
        add("volume", st, f"Last completed bar's volume is {rv:.2f}× its 20-bar average"
                          + {"above_average": " (above average).", "below_average": " (below average).",
                             "typical": "."}[st])

    cut = max(0, n - SERIES_MAX)
    vols = [b.get("v") for b in bars[cut:]]
    series = {"t": [b["t"] for b in bars[cut:]], "c": [_r(x, 6) for x in c[cut:]],
              "sma_50": [_r(x, 6) for x in sma50[cut:]], "sma_200": [_r(x, 6) for x in sma200[cut:]],
              "bb_upper": [_r(x, 6) for x in up_b[cut:]], "bb_lower": [_r(x, 6) for x in lo_b[cut:]],
              "v": vols if any(v for v in vols) else None}
    return {"metrics": m, "returns": rets, "range": rng, "descriptions": desc, "series": series,
            "evaluated_bar": bars[i]["t"] if n else None, "first_bar": bars[0]["t"] if n else None, "bars": n}


def technical(symbol: str, *, svc=None, now: Optional[datetime] = None) -> dict:
    """Technical context for one symbol (one daily-history download at most; usually served by the shared cache)."""
    inst = market_data.resolve_instrument(symbol)
    svc = svc or market_data.get_service()
    now = now or datetime.now(timezone.utc)
    budget = screener.FetchBudget(1, what="request", again="Try again")
    got = screener.load_completed_bars(svc, symbol, budget, as_of=None, now=now)
    base = {"symbol": symbol, "instrument": inst.to_dict(), "provider": "yahoo", "timeframe": "1d",
            "lookback": screener.LOOKBACK, "adjusted": True, "rules": RULES, "disclaimer": DISCLAIMER,
            "freshness": market_data.FRESHNESS_HISTORICAL, "downloads": budget.fetches, "cache_hits": budget.cache_hits,
            **{k: got["extra"].get(k) for k in ("from_cache", "cache_age_seconds", "retrieved_ts", "partial_bar_excluded",
                                                "dropped_bars")}}
    if got["status"] != "ok":
        return {**base, "status": got["status"], "reason": got.get("reason")}
    out = technical_from_bars(got["bars"])
    return {**base, "status": "ok", **out}


# ---------------------------------------------------------------------------------------------------- snapshots
SNAPSHOT_FUNDAMENTALS = ("market_cap", "revenue", "net_income", "eps_diluted", "gross_margin", "operating_margin",
                         "net_margin", "revenue_growth_annual", "revenue_growth_quarter_yoy", "total_debt", "equity",
                         "free_cash_flow", "pe_ttm", "pe_forward", "pb", "ps_ttm", "ev_ebitda", "dividend_yield_ttm")
SNAPSHOT_TECH = ("close", "change_pct", "sma_50", "sma_200", "trend", "rsi", "volatility_20d", "pctb", "rvol")


def build_snapshot(symbol: str, *, svc=None) -> dict:
    """Snapshot data built on the server from what the provider returns now (cached results are reused). Returns
    (data, provider_retrieved_ts). Provider failures are recorded inside the snapshot, never filled in."""
    data = {"note": "Values as returned by the provider when this snapshot was saved (see the retrieval times). "
                    "They are not a reconstruction of what was known on any earlier date, and the provider may have "
                    "restated figures since.",
            "fundamentals": None, "fundamentals_status": None, "fundamentals_retrieved_ts": None,
            "technical": None, "technical_status": None, "technical_bar": None}
    try:
        f = fundamentals.get(symbol)
        data["fundamentals_status"] = f.get("status")
        data["fundamentals_retrieved_ts"] = f.get("retrieved_ts")
        data["currency"] = f.get("currency")
        data["fundamentals"] = [{k: m[k] for k in ("id", "label", "value", "unit", "currency", "basis", "period_end",
                                                    "status", "reason")}
                                for mid in SNAPSHOT_FUNDAMENTALS for m in [fundamentals.metric(f, mid)] if m]
    except (market_data.RateLimited, market_data.ProviderError) as e:
        data["fundamentals_status"] = "unavailable: " + fundamentals.chart_safe(e)
    t = technical(symbol, svc=svc)
    data["technical_status"] = t["status"] if t["status"] == "ok" else f"{t['status']}: {t.get('reason') or ''}".strip()
    if t["status"] == "ok":
        data["technical"] = {k: t["metrics"].get(k) for k in SNAPSHOT_TECH} | {"returns": t["returns"]}
        data["technical_bar"] = t["evaluated_bar"]
    return data, data["fundamentals_retrieved_ts"] or t.get("retrieved_ts")


def save_snapshot(symbol: str, label=None, *, svc=None) -> dict:
    sym = research_store.symbol_arg(symbol)
    data, retrieved = build_snapshot(sym, svc=svc)
    return research_store.create_snapshot(sym, data, label=label, provider_retrieved_ts=retrieved)


# ---------------------------------------------------------------------------------------------- watchlist summary
def summary(symbols) -> dict:
    """Research status (local store) and CACHED fundamentals for up to 50 symbols. Never contacts a provider."""
    if not isinstance(symbols, list) or not symbols or len(symbols) > config.WATCHLIST_MAX_SYMBOLS:
        raise json_store.StoreError(f"Send 1-{config.WATCHLIST_MAX_SYMBOLS} symbols.", "invalid_input")
    canon = []
    for s in symbols:
        c = research_store.symbol_arg(s)
        if c not in canon:
            canon.append(c)
    status = research_store.summary_for(canon)
    rows = {}
    for sym in canon:
        f = fundamentals.cached(sym)
        fund = None
        if f and f.get("status") in ("ok", "partial"):
            mc, pe, sector = (fundamentals.metric(f, k) for k in ("market_cap", "pe_ttm", "sector"))
            fund = {"market_cap": mc and {k: mc[k] for k in ("value", "currency", "status")},
                    "pe_ttm": pe and {k: pe[k] for k in ("value", "status", "reason", "period_end")},
                    "sector": sector and sector["value"], "asset_type": f.get("asset_type"),
                    "retrieved_ts": f.get("retrieved_ts")}
        rows[sym] = {**status[sym], "fundamentals": fund}
    return {"symbols": rows, "note": "Research status is read from your saved notes and theses. Fundamentals appear "
                                     "only if this server already has them cached (open a symbol's research to load "
                                     "them); this view never downloads data."}


# ---------------------------------------------------------------------------------------------------- comparison
COMPARE_ROWS = (
    # (id, label, group, source, absolute-money?)
    ("market_cap", "Market capitalisation", "Size", "fundamentals", True),
    ("revenue", "Revenue", "Size", "fundamentals", True),
    ("revenue_growth_annual", "Revenue growth (fiscal year)", "Growth", "fundamentals", False),
    ("revenue_growth_quarter_yoy", "Revenue growth (quarter YoY)", "Growth", "fundamentals", False),
    ("gross_margin", "Gross margin", "Profitability", "fundamentals", False),
    ("operating_margin", "Operating margin", "Profitability", "fundamentals", False),
    ("net_margin", "Net margin", "Profitability", "fundamentals", False),
    ("pe_ttm", "P/E", "Valuation", "fundamentals", False),
    ("pe_forward", "P/E (forward, estimate)", "Valuation", "fundamentals", False),
    ("pb", "P/B", "Valuation", "fundamentals", False),
    ("ps_ttm", "P/S", "Valuation", "fundamentals", False),
    ("ev_ebitda", "EV/EBITDA", "Valuation", "fundamentals", False),
    ("dividend_yield_ttm", "Dividend yield (trailing)", "Income", "fundamentals", False),
)
TECH_ROWS = (("ret_1m", "Price change, 1 month (21 bars)", "1m"), ("ret_3m", "Price change, 3 months (63 bars)", "3m"),
             ("ret_6m", "Price change, 6 months (126 bars)", "6m"), ("ret_window", "Price change, whole window (~1 year)", "window"))


def parse_compare_symbols(raw) -> List[str]:
    if not isinstance(raw, str) or not raw.strip():
        raise json_store.StoreError("symbols is required (2-4 symbols, comma-separated).", "invalid_input")
    if len(raw) > 200:
        raise json_store.StoreError("symbols is too long.", "invalid_input")
    out = []
    for part in raw.split(","):
        if not part.strip():
            continue
        c = research_store.symbol_arg(part)
        if c not in out:
            out.append(c)
    mx = config.RESEARCH_COMPARE_MAX_SYMBOLS
    if not 2 <= len(out) <= mx:
        raise json_store.StoreError(f"Compare 2-{mx} different symbols (got {len(out)}).", "invalid_input")
    return out


def compare(symbols: List[str], *, svc=None, now: Optional[datetime] = None) -> dict:
    """Side-by-side evidence for 2-4 symbols. No ranking, no scores, no 'best' column: rows whose values are not
    comparable (different currencies or reporting periods) are flagged and not presented as comparable."""
    svc = svc or market_data.get_service()
    now = now or datetime.now(timezone.utc)
    t_end = time.monotonic() + COMPARE_DEADLINE_SECONDS
    budget = screener.FetchBudget(len(symbols), what="comparison", again="Compare again")
    cols, funds, techs = [], {}, {}
    status = research_store.summary_for(symbols)
    for sym in symbols:
        col = {"symbol": sym, "fundamentals_status": None, "technical_status": None, "name": None, "asset_type": None,
               "currency": None}
        if time.monotonic() > t_end:
            col["fundamentals_status"] = col["technical_status"] = "skipped: comparison time limit reached"
            cols.append(col)
            continue
        try:
            f = fundamentals.get(sym)
            funds[sym] = f
            col.update(fundamentals_status=f.get("status"), name=f.get("name"), asset_type=f.get("asset_type"),
                       currency=f.get("currency"), periods=f.get("periods"), retrieved_ts=f.get("retrieved_ts"),
                       from_cache=f.get("from_cache"))
        except market_data.RateLimited as e:
            col["fundamentals_status"] = "rate_limited: " + fundamentals.chart_safe(e)
        except market_data.ProviderError as e:
            col["fundamentals_status"] = "unavailable: " + fundamentals.chart_safe(e)
        got = screener.load_completed_bars(svc, sym, budget, as_of=None, now=now, deadline=t_end)
        if got["status"] == "ok":
            techs[sym] = technical_from_bars(got["bars"])
            col["technical_status"] = "ok"
            col["evaluated_bar"] = techs[sym]["evaluated_bar"]
        else:
            col["technical_status"] = f"{got['status']}: {got.get('reason') or ''}".strip(": ")
        col["research"] = status[sym]
        cols.append(col)

    rows = []
    for mid, label, group, _src, absolute in COMPARE_ROWS:
        cells = []
        for sym in symbols:
            m = fundamentals.metric(funds.get(sym), mid)
            cells.append(None if m is None else {k: m.get(k) for k in ("value", "unit", "currency", "basis", "period_end",
                                                                       "status", "reason")})
        rows.append(_row_checks({"id": mid, "label": label, "group": group, "cells": cells}, absolute))
    for mid, label, key in TECH_ROWS:
        cells = [None if s not in techs else {"value": techs[s]["returns"].get(key), "unit": "percent", "basis": "price",
                                              "period_end": techs[s]["evaluated_bar"],
                                              "status": "ok" if techs[s]["returns"].get(key) is not None else "unavailable",
                                              "reason": None if techs[s]["returns"].get(key) is not None else
                                              "Not enough completed daily bars."} for s in symbols]
        rows.append(_row_checks({"id": mid, "label": label, "group": "Price performance", "cells": cells}, False,
                                tech=True))
    for mid, label in (("trend", "Trend (close vs SMA 50 / SMA 200)"), ("rsi", "RSI 14"), ("volatility_20d", "Volatility, 20-day annualised")):
        cells = [None if s not in techs else {"value": techs[s]["metrics"].get(mid),
                                              "unit": "text" if mid == "trend" else "percent" if mid == "volatility_20d" else "index",
                                              "basis": "price", "period_end": techs[s]["evaluated_bar"],
                                              "status": "ok" if techs[s]["metrics"].get(mid) is not None else "unavailable",
                                              "reason": None if techs[s]["metrics"].get(mid) is not None else "Not enough completed daily bars."}
                 for s in symbols]
        rows.append(_row_checks({"id": mid, "label": label, "group": "Technical context", "cells": cells}, False, tech=True))

    warnings = []
    curs = {(c.get("currency") or {}).get("trading") for c in cols if c.get("currency")}
    if len(curs) > 1:
        warnings.append("The instruments trade in different currencies (" + ", ".join(sorted(x for x in curs if x)) +
                        "). Absolute amounts are shown in each instrument's own currency and are not converted; price "
                        "changes are in local currency and include no exchange-rate effect.")
    types = {c.get("asset_type") for c in cols if c.get("asset_type")}
    if len(types) > 1:
        warnings.append("The instruments are of different types (" + ", ".join(sorted(types)) + "); company financial "
                        "metrics exist only for equities.")
    return {"symbols": symbols, "columns": cols, "rows": rows, "warnings": warnings,
            "downloads": {"daily_history": budget.fetches, "daily_history_cache_hits": budget.cache_hits},
            "generated_at": now.replace(microsecond=0).isoformat(),
            "note": "Evidence side by side, in the order you entered the symbols. Nothing is ranked or scored. Flags "
                    "mark values that should not be compared directly.",
            "disclaimer": fundamentals.DISCLAIMER}


def _row_checks(row: dict, absolute: bool, tech: bool = False) -> dict:
    ok = [c for c in row["cells"] if c and c.get("status") == "ok"]
    flags = []
    if absolute and len({c.get("currency") for c in ok}) > 1:
        flags.append({"id": "currency_mismatch", "text": "Different currencies; not converted, so these amounts are "
                                                         "not directly comparable."})
    ends = sorted({c["period_end"] for c in ok if c.get("period_end")})
    if not tech and len(ends) > 1:
        try:
            span = (datetime.strptime(ends[-1], "%Y-%m-%d") - datetime.strptime(ends[0], "%Y-%m-%d")).days
        except ValueError:
            span = 0
        if span > 100:
            flags.append({"id": "period_mismatch", "text": f"Reporting periods end on different dates ({ends[0]} to "
                                                           f"{ends[-1]}, {span} days apart)."})
    bases = {c.get("basis") for c in ok}
    if not tech and len(bases) > 1:
        flags.append({"id": "basis_mismatch", "text": "Different bases (" + ", ".join(sorted(b for b in bases if b)) +
                                                      ") because some providers' statements were missing."})
    if tech and len(ends) > 1:
        flags.append({"id": "bar_mismatch", "text": f"Latest completed bars differ ({ends[0]} to {ends[-1]}): "
                                                    f"exchange calendars or data delays differ."})
    row["flags"] = flags
    row["comparable"] = not any(f["id"] in ("currency_mismatch", "period_mismatch", "basis_mismatch") for f in flags)
    return row
