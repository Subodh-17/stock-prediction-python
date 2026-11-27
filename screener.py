"""
screener.py -- technical screener over a small, bounded symbol universe (Sprint 3). Read-only: it never trades and never
writes portfolio or broker state.

Data
  * Completed DAILY bars only, from the same provider path and cache as the Research chart's Daily / 1-year view
    (MarketDataService.get_candles(symbol, "1d", "1y") -> chart_data.normalize_candles). A scan right after viewing a
    chart, or a repeated scan, therefore makes no provider request for those symbols.
  * The newest bar is excluded while its session is still trading (chart_data.last_bar_partial), so every condition is
    evaluated on a settled close. Each row states the bar it was evaluated on.
  * Optional `as_of` (YYYY-MM-DD): bars after that date are removed BEFORE any calculation, so a historical evaluation
    cannot see later bars (no look-ahead). It is limited to the downloaded 1-year window.

Indicators reuse indicators.py (sma_strict, ema_seeded, rsi [Wilder], bollinger [population std]); nothing is
re-implemented. A metric that cannot be computed (short history, missing volume) is null -- never zero -- and a filter
that needs it is reported as "unknown"; such a symbol is "insufficient_data", not a match.

Request control
  * At most config.SCREENER_MAX_SYMBOLS symbols per scan; at most config.SCREENER_MAX_FETCHES uncached downloads per
    scan (further uncached symbols are "skipped" -- cached ones are still evaluated); at most
    config.SCREENER_CONCURRENCY downloads at a time process-wide; scans run one at a time on their own worker; after a
    provider rate limit no further downloads are started in that scan; no new symbol starts after the deadline.
  * The per-symbol download is MarketDataService.get_candles: TTL cache, negative cache, single-flight, bounded retry.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

import chart_data
import config
import forecast_service
import indicators
import market_data
import watchlists

TIMEFRAME = chart_data.TIMEFRAMES["1d"]
LOOKBACK = "1y"
TREND_FAST, TREND_SLOW = 50, 200            # display-only trend label (documented in METHODOLOGY.md)
VOLATILITY_WINDOW = 20
TRADING_DAYS = 252

# Curated, deliberately small universes of large, liquid listings. They are NOT index replicas and are not updated
# automatically; membership is fixed in this file and documented. Indices often carry no (or all-zero) traded volume.
UNIVERSES: Dict[str, dict] = {
    "nse_large_caps": {
        "label": "NSE large caps (curated, 25)",
        "description": "25 large, liquid NSE listings chosen for this workstation. Not the NIFTY 50 and not rebalanced.",
        "symbols": ["NSE:RELIANCE", "NSE:TCS", "NSE:HDFCBANK", "NSE:INFY", "NSE:ICICIBANK", "NSE:HINDUNILVR", "NSE:ITC",
                    "NSE:SBIN", "NSE:BHARTIARTL", "NSE:KOTAKBANK", "NSE:LT", "NSE:AXISBANK", "NSE:BAJFINANCE",
                    "NSE:ASIANPAINT", "NSE:MARUTI", "NSE:HCLTECH", "NSE:SUNPHARMA", "NSE:TITAN", "NSE:ULTRACEMCO",
                    "NSE:WIPRO", "NSE:NESTLEIND", "NSE:POWERGRID", "NSE:NTPC", "NSE:ONGC", "NSE:TECHM"]},
    "us_large_caps": {
        "label": "US large caps (curated, 25)",
        "description": "25 large, liquid US-listed stocks chosen for this workstation. Not the S&P 500 and not rebalanced.",
        "symbols": ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "BRK-B", "JPM", "V", "UNH", "XOM", "JNJ",
                    "WMT", "PG", "MA", "HD", "AVGO", "LLY", "COST", "KO", "PEP", "ORCL", "NFLX", "AMD"]},
    "indices_etfs": {
        "label": "Indices & ETFs (10)",
        "description": "Benchmark indices (volume filters are unknown when the provider reports no/zero volume) and four ETFs.",
        "symbols": ["^NSEI", "^BSESN", "^NSEBANK", "^GSPC", "^IXIC", "^DJI", "SPY", "QQQ", "IWM", "NSE:NIFTYBEES"]},
}

# Filter parameter bounds (also served by /screener/capabilities so the UI validates with the same numbers).
BOUNDS = {
    "price": (0.0, 1e7), "change_pct": (-100.0, 1000.0), "change": (-1e7, 1e7), "volume": (0.0, 1e13),
    "period": (2, 200), "within": (1, 20), "rsi_period": (chart_data.LIMITS["rsi"]["min"], chart_data.LIMITS["rsi"]["max"]),
    "rsi_value": (0.0, 100.0), "rvol_period": (5, 100), "rvol": (0.0, 1000.0), "bb_period": (5, 100), "bb_k": (0.5, 4.0),
    "pctb": (-10.0, 10.0), "squeeze_lookback": (20, 200),
}
CROSS_CONDITIONS = ("above", "below", "crossed_up", "crossed_down")
BB_POSITIONS = ("above_upper", "below_lower", "inside")
RESULT_TTL_SECONDS = 900
_MAX_RESULTS = 16

_SCAN_EXEC = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screener")   # scans run one at a time
_FETCH_SEM = threading.BoundedSemaphore(config.SCREENER_CONCURRENCY)            # downloads in flight, all scans
_results_lock = threading.Lock()
_RESULTS: "OrderedDict[str, tuple]" = OrderedDict()                              # key -> (stored_monotonic, payload)
_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)                # replaced by tests


class ScreenerError(ValueError):
    """Invalid scan request (HTTP 400)."""


# --------------------------------------------------------------------------------------------------------- universe
def configured_universe() -> List[str]:
    raw = [s for s in (config.SCREENER_CUSTOM_UNIVERSE or "").split(",") if s.strip()]
    out = []
    for s in raw[: config.SCREENER_MAX_SYMBOLS]:
        try:
            c = watchlists.canonical_symbol(s)
        except watchlists.WatchlistError:
            continue                                   # an invalid configured symbol is ignored, never guessed
        if c not in out:
            out.append(c)
    return out


def universes() -> List[dict]:
    out = [{"id": uid, "label": u["label"], "description": u["description"], "size": len(u["symbols"]),
            "symbols": list(u["symbols"])} for uid, u in UNIVERSES.items()]
    conf = configured_universe()
    if conf:
        out.append({"id": "configured", "label": f"Server-configured ({len(conf)})",
                    "description": "Symbols set by the server operator (SCREENER_CUSTOM_UNIVERSE).",
                    "size": len(conf), "symbols": conf})
    out.append({"id": "watchlist", "label": "A watchlist", "description": "The symbols of one of your watchlists.",
                "size": None, "symbols": None})
    out.append({"id": "custom", "label": "Custom list", "description": f"Up to {config.SCREENER_MAX_SYMBOLS} symbols you type.",
                "size": None, "symbols": None})
    return out


def capabilities() -> dict:
    return {
        "provider": "yahoo",
        "timeframe": TIMEFRAME.id, "timeframe_label": "Daily (completed bars)", "lookback": LOOKBACK,
        "bar_basis": "The newest COMPLETED daily bar. A bar whose session is still trading is excluded.",
        "freshness": "historical",
        "freshness_note": "Screener values come from daily historical bars (Yahoo Finance via yfinance). They are not "
                          "live or intraday prices.",
        "universes": universes(),
        "bounds": BOUNDS, "cross_conditions": list(CROSS_CONDITIONS), "bollinger_positions": list(BB_POSITIONS),
        "defaults": {"rsi_period": 14, "rsi_oversold": 30, "rsi_overbought": 70, "rvol_period": 20, "bb_period": 20,
                     "bb_k": 2.0, "squeeze_lookback": 120, "within": 5, "trend": [TREND_FAST, TREND_SLOW]},
        "limits": {"max_symbols": config.SCREENER_MAX_SYMBOLS, "max_fetches_per_scan": config.SCREENER_MAX_FETCHES,
                   "concurrency": config.SCREENER_CONCURRENCY, "deadline_seconds": config.SCREENER_SCAN_DEADLINE_SECONDS},
    }


# --------------------------------------------------------------------------------------------------------- validation
_FILTER_KEYS = {"price_min", "price_max", "change_pct_min", "change_pct_max", "change_min", "change_max",
                "price_vs_sma", "sma_cross", "ema_cross", "rsi", "volume_min", "rvol", "bollinger"}
_REQUEST_KEYS = {"universe", "watchlist_id", "symbols", "filters", "as_of"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _num(name: str, v, lo: float, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ScreenerError(f"{name} must be a number.")
    if v < lo or v > hi:
        raise ScreenerError(f"{name} must be between {lo:g} and {hi:g}.")
    return float(v)


def _int(name: str, v, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        else:
            raise ScreenerError(f"{name} must be a whole number.")
    if v < lo or v > hi:
        raise ScreenerError(f"{name} must be between {lo} and {hi}.")
    return v


def _obj(name: str, v, allowed: set) -> dict:
    if not isinstance(v, dict):
        raise ScreenerError(f"{name} must be an object.")
    extra = set(v) - allowed
    if extra:
        raise ScreenerError(f"Unknown {name} field: {sorted(extra)[0][:24]}.")
    return v


def _pair(name: str, lo_v, hi_v):
    if lo_v is not None and hi_v is not None and lo_v > hi_v:
        raise ScreenerError(f"{name}: the minimum is greater than the maximum.")


def _cross(name: str, v) -> dict:
    v = _obj(name, v, {"fast", "slow", "condition", "within"})
    fast = _int(f"{name}.fast", v.get("fast"), *BOUNDS["period"])
    slow = _int(f"{name}.slow", v.get("slow"), *BOUNDS["period"])
    if fast >= slow:
        raise ScreenerError(f"{name}: the fast period must be shorter than the slow period.")
    cond = v.get("condition")
    if cond not in CROSS_CONDITIONS:
        raise ScreenerError(f"{name}.condition must be one of: {', '.join(CROSS_CONDITIONS)}.")
    within = _int(f"{name}.within", v.get("within", 5), *BOUNDS["within"])
    return {"fast": fast, "slow": slow, "condition": cond, "within": within}


def normalize_filters(f) -> dict:
    """Strictly validated, canonical filter set (unknown keys, wrong types and out-of-range values are rejected)."""
    if f is None:
        return {}
    f = _obj("filters", f, _FILTER_KEYS)
    out: dict = {}
    for k, b in (("price_min", "price"), ("price_max", "price"), ("change_pct_min", "change_pct"),
                 ("change_pct_max", "change_pct"), ("change_min", "change"), ("change_max", "change"),
                 ("volume_min", "volume")):
        if f.get(k) is not None:
            out[k] = _num(k, f[k], *BOUNDS[b])
    _pair("price", out.get("price_min"), out.get("price_max"))
    _pair("change_pct", out.get("change_pct_min"), out.get("change_pct_max"))
    _pair("change", out.get("change_min"), out.get("change_max"))
    if f.get("price_vs_sma") is not None:
        v = _obj("price_vs_sma", f["price_vs_sma"], {"period", "side"})
        if v.get("side") not in ("above", "below"):
            raise ScreenerError("price_vs_sma.side must be 'above' or 'below'.")
        out["price_vs_sma"] = {"period": _int("price_vs_sma.period", v.get("period"), *BOUNDS["period"]), "side": v["side"]}
    for k in ("sma_cross", "ema_cross"):
        if f.get(k) is not None:
            out[k] = _cross(k, f[k])
    if f.get("rsi") is not None:
        v = _obj("rsi", f["rsi"], {"period", "min", "max", "zone", "oversold", "overbought"})
        r = {"period": _int("rsi.period", v.get("period", 14), *BOUNDS["rsi_period"])}
        for k in ("min", "max"):
            if v.get(k) is not None:
                r[k] = _num(f"rsi.{k}", v[k], *BOUNDS["rsi_value"])
        _pair("rsi", r.get("min"), r.get("max"))
        if v.get("zone") is not None:
            if v["zone"] not in ("oversold", "overbought"):
                raise ScreenerError("rsi.zone must be 'oversold' or 'overbought'.")
            r["zone"] = v["zone"]
            r["oversold"] = _num("rsi.oversold", v.get("oversold", 30), *BOUNDS["rsi_value"])
            r["overbought"] = _num("rsi.overbought", v.get("overbought", 70), *BOUNDS["rsi_value"])
            if r["oversold"] >= r["overbought"]:
                raise ScreenerError("rsi: the oversold threshold must be below the overbought threshold.")
        if len(r) > 1:                                   # a period alone filters nothing
            out["rsi"] = r
    if f.get("rvol") is not None:
        v = _obj("rvol", f["rvol"], {"period", "min", "max"})
        r = {"period": _int("rvol.period", v.get("period", 20), *BOUNDS["rvol_period"])}
        for k in ("min", "max"):
            if v.get(k) is not None:
                r[k] = _num(f"rvol.{k}", v[k], *BOUNDS["rvol"])
        _pair("rvol", r.get("min"), r.get("max"))
        if len(r) > 1:
            out["rvol"] = r
    if f.get("bollinger") is not None:
        v = _obj("bollinger", f["bollinger"], {"period", "k", "position", "pctb_min", "pctb_max", "squeeze",
                                               "squeeze_lookback"})
        r = {"period": _int("bollinger.period", v.get("period", 20), *BOUNDS["bb_period"]),
             "k": _num("bollinger.k", v.get("k", 2.0), *BOUNDS["bb_k"])}
        if v.get("position") is not None:
            if v["position"] not in BB_POSITIONS:
                raise ScreenerError(f"bollinger.position must be one of: {', '.join(BB_POSITIONS)}.")
            r["position"] = v["position"]
        for k in ("pctb_min", "pctb_max"):
            if v.get(k) is not None:
                r[k] = _num(f"bollinger.{k}", v[k], *BOUNDS["pctb"])
        _pair("bollinger %B", r.get("pctb_min"), r.get("pctb_max"))
        if v.get("squeeze") is not None:
            if not isinstance(v["squeeze"], bool):
                raise ScreenerError("bollinger.squeeze must be true or false.")
            if v["squeeze"]:
                r["squeeze"] = True
                r["squeeze_lookback"] = _int("bollinger.squeeze_lookback", v.get("squeeze_lookback", 120),
                                             *BOUNDS["squeeze_lookback"])
        if len(r) > 2:
            out["bollinger"] = r
    return out


def _as_of(v) -> Optional[str]:
    if v in (None, ""):
        return None
    if not isinstance(v, str) or not _DATE_RE.match(v):
        raise ScreenerError("as_of must be a date like 2026-05-29.")
    try:
        d = date.fromisoformat(v)
    except ValueError:
        raise ScreenerError("as_of is not a valid calendar date.") from None
    today = _now().date()
    if d > today:
        raise ScreenerError("as_of cannot be in the future.")
    if (today - d).days > 366:
        raise ScreenerError("as_of must be within the last year (the screener downloads one year of daily bars).")
    return v


def resolve_request(body) -> dict:
    """Validate a scan request. Returns {"universe", "label", "symbols", "filters", "as_of"}; raises ScreenerError or
    watchlists.WatchlistError (unknown watchlist -> 404). Symbol expansion is bounded: nothing beyond
    SCREENER_MAX_SYMBOLS is ever accepted."""
    if not isinstance(body, dict):
        raise ScreenerError("The request body must be a JSON object.")
    extra = set(body) - _REQUEST_KEYS
    if extra:
        raise ScreenerError(f"Unknown request field: {sorted(extra)[0][:24]}.")
    uid = body.get("universe")
    if not isinstance(uid, str):
        raise ScreenerError("universe is required.")
    if uid in UNIVERSES:
        syms, label = list(UNIVERSES[uid]["symbols"]), UNIVERSES[uid]["label"]
    elif uid == "configured":
        syms, label = configured_universe(), "Server-configured universe"
        if not syms:
            raise ScreenerError("No server-configured universe is set.")
    elif uid == "watchlist":
        wl = watchlists.get(body.get("watchlist_id"))
        syms, label = list(wl["symbols"]), f"Watchlist: {wl['name']}"
    elif uid == "custom":
        raw = body.get("symbols")
        if not isinstance(raw, list) or not raw:
            raise ScreenerError("symbols must be a non-empty list for a custom universe.")
        if len(raw) > config.SCREENER_MAX_SYMBOLS:
            raise ScreenerError(f"A scan covers at most {config.SCREENER_MAX_SYMBOLS} symbols.")
        syms = []
        for s in raw:
            try:
                c = watchlists.canonical_symbol(s)
            except watchlists.WatchlistError as e:
                raise ScreenerError(f"Invalid symbol {str(s)[:24]!r}: {e}") from None
            if c not in syms:
                syms.append(c)
        label = f"Custom list ({len(syms)})"
    else:
        raise ScreenerError("universe must be one of: " + ", ".join([*UNIVERSES, "configured", "watchlist", "custom"]) + ".")
    if len(syms) > config.SCREENER_MAX_SYMBOLS:
        raise ScreenerError(f"This universe has {len(syms)} symbols; a scan covers at most {config.SCREENER_MAX_SYMBOLS}.")
    if uid != "custom" and body.get("symbols") is not None:
        raise ScreenerError("symbols is only used with the custom universe.")
    return {"universe": uid, "label": label, "symbols": syms, "filters": normalize_filters(body.get("filters")),
            "as_of": _as_of(body.get("as_of"))}


def scan_key(req: dict) -> str:
    material = {"u": req["universe"], "s": req["symbols"], "f": req["filters"], "a": req["as_of"],
                "d": _now().date().isoformat()}
    return "screener|" + hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:32]


# --------------------------------------------------------------------------------------------------------- evaluation
def _f(x) -> Optional[float]:
    return None if x is None or not np.isfinite(x) else float(x)


def _rounded(m: dict) -> dict:
    """Reported values are rounded to 6 decimals; every filter decision is made on the unrounded values."""
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in m.items()}


def _cross_state(fast: np.ndarray, slow: np.ndarray, cond: str, within: int) -> Optional[bool]:
    """Evaluated at the LAST index i. above/below: fast vs slow at i. crossed_up: some j in (i-within, i] has
    fast[j-1] <= slow[j-1] and fast[j] > slow[j], and fast is still above slow at i (crossed_down mirrors it).
    None when any value needed is unavailable."""
    i = len(fast) - 1
    if i < 0 or not (np.isfinite(fast[i]) and np.isfinite(slow[i])):
        return None
    if cond == "above":
        return bool(fast[i] > slow[i])
    if cond == "below":
        return bool(fast[i] < slow[i])
    lo = i - within
    if lo < 0 or not (np.all(np.isfinite(fast[lo:i + 1])) and np.all(np.isfinite(slow[lo:i + 1]))):
        return None
    up = cond == "crossed_up"
    if (fast[i] > slow[i]) != up or fast[i] == slow[i]:
        return False
    for j in range(lo + 1, i + 1):
        if up and fast[j - 1] <= slow[j - 1] and fast[j] > slow[j]:
            return True
        if not up and fast[j - 1] >= slow[j - 1] and fast[j] < slow[j]:
            return True
    return False


def evaluate(bars: List[dict], filters: dict) -> dict:
    """Metrics and filter checks at the LAST bar of `bars` (the caller has already removed later bars). Pure function.

    Returns {"metrics": {...}, "checks": [{"id", "label", "pass": True/False/None}], "status": match | no_match |
    insufficient_data}. A check is None when its inputs are unavailable; any False -> no_match; else any None ->
    insufficient_data; else match. With no filters every evaluable symbol is a match."""
    filters = normalize_filters(filters)          # idempotent; also protects direct callers from unvalidated input
    n = len(bars)
    c = np.array([b["c"] for b in bars], float)
    v = np.array([np.nan if b.get("v") is None else b["v"] for b in bars], float)
    i = n - 1
    m: dict = {"close": _f(c[i]) if n else None, "prev_close": _f(c[i - 1]) if n > 1 else None}
    m["change"] = None if m["prev_close"] is None else _f(c[i] - c[i - 1])
    m["change_pct"] = None if m["prev_close"] in (None, 0) else _f((c[i] / c[i - 1] - 1) * 100)
    volume_reported = bool(n and np.any(np.isfinite(v) & (v > 0)))
    m["volume"] = _f(v[i]) if (n and volume_reported) else None

    def last(a) -> Optional[float]:
        return _f(a[i]) if n and len(a) == n else None

    rsi_p = (filters.get("rsi") or {}).get("period", 14)
    m["rsi_period"] = rsi_p
    m["rsi"] = last(indicators.rsi(c, rsi_p)) if n else None

    rvol_p = (filters.get("rvol") or {}).get("period", 20)
    m["rvol_period"] = rvol_p
    m["avg_volume"] = m["rvol"] = None
    if n > rvol_p:
        prior = v[i - rvol_p:i]                                  # the rvol_p bars BEFORE the evaluated bar
        if np.all(np.isfinite(prior)):
            avg = float(prior.mean())
            m["avg_volume"] = _f(avg)
            if avg > 0 and np.isfinite(v[i]):
                m["rvol"] = _f(v[i] / avg)

    s_fast, s_slow = (indicators.sma_strict(c, TREND_FAST), indicators.sma_strict(c, TREND_SLOW)) if n else ([], [])
    m["sma_50"], m["sma_200"] = last(s_fast), last(s_slow)
    if None in (m["close"], m["sma_50"], m["sma_200"]):
        m["trend"] = None
    elif m["close"] > m["sma_50"] > m["sma_200"]:
        m["trend"] = "up"
    elif m["close"] < m["sma_50"] < m["sma_200"]:
        m["trend"] = "down"
    else:
        m["trend"] = "mixed"

    m["volatility_20d"] = None
    if n > VOLATILITY_WINDOW:
        r = np.diff(np.log(c[i - VOLATILITY_WINDOW:i + 1]))
        m["volatility_20d"] = _f(float(np.std(r, ddof=1)) * math.sqrt(TRADING_DAYS) * 100)

    bbf = filters.get("bollinger") or {}
    bb_p, bb_k = bbf.get("period", 20), bbf.get("k", 2.0)
    m["bb_period"], m["bb_k"] = bb_p, bb_k
    lo, mid, up = indicators.bollinger(c, bb_p, bb_k) if n else (np.array([]),) * 3
    m["bb_upper"], m["bb_middle"], m["bb_lower"] = last(up), last(mid), last(lo)
    m["pctb"] = m["bandwidth"] = None
    if None not in (m["bb_upper"], m["bb_lower"], m["close"]) and up[i] > lo[i]:
        m["pctb"] = _f((c[i] - lo[i]) / (up[i] - lo[i]))
        m["bandwidth"] = _f((up[i] - lo[i]) / mid[i]) if mid[i] else None

    checks: List[dict] = []

    def check(cid: str, label: str, ok: Optional[bool]):
        checks.append({"id": cid, "label": label, "pass": ok})

    def bound(cid, label, val, lo_v, hi_v):
        if lo_v is None and hi_v is None:
            return
        ok = None if val is None else ((lo_v is None or val >= lo_v) and (hi_v is None or val <= hi_v))
        check(cid, label, ok)

    rng = lambda a, b, unit="": " ".join(x for x in (f"≥ {a:g}{unit}" if a is not None else "",
                                                     f"≤ {b:g}{unit}" if b is not None else "") if x)
    bound("price", f"Price {rng(filters.get('price_min'), filters.get('price_max'))}", m["close"],
          filters.get("price_min"), filters.get("price_max"))
    bound("change_pct", f"Change {rng(filters.get('change_pct_min'), filters.get('change_pct_max'), '%')}",
          m["change_pct"], filters.get("change_pct_min"), filters.get("change_pct_max"))
    bound("change", f"Price change {rng(filters.get('change_min'), filters.get('change_max'))}", m["change"],
          filters.get("change_min"), filters.get("change_max"))
    bound("volume", f"Volume ≥ {filters.get('volume_min', 0):g}", m["volume"], filters.get("volume_min"), None)

    if filters.get("price_vs_sma"):
        p, side = filters["price_vs_sma"]["period"], filters["price_vs_sma"]["side"]
        s = last(indicators.sma_strict(c, p)) if n else None
        m[f"sma_{p}"] = s
        check("price_vs_sma", f"Close {side} SMA {p}", None if s is None or m["close"] is None else
              (m["close"] > s if side == "above" else m["close"] < s))
    for kind, fn in (("sma_cross", indicators.sma_strict), ("ema_cross", indicators.ema_seeded)):
        x = filters.get(kind)
        if not x:
            continue
        fa, sl = (fn(c, x["fast"]), fn(c, x["slow"])) if n else (np.array([]), np.array([]))
        tag = kind[:3]
        m[f"{tag}_{x['fast']}"], m[f"{tag}_{x['slow']}"] = last(fa), last(sl)
        words = {"above": "above", "below": "below", "crossed_up": f"crossed above within {x['within']} bars of",
                 "crossed_down": f"crossed below within {x['within']} bars of"}[x["condition"]]
        check(kind, f"{tag.upper()} {x['fast']} {words} {tag.upper()} {x['slow']}",
              _cross_state(np.asarray(fa), np.asarray(sl), x["condition"], x["within"]))
    if filters.get("rsi"):
        r = filters["rsi"]
        if "min" in r or "max" in r:
            bound("rsi", f"RSI {r['period']} {rng(r.get('min'), r.get('max'))}", m["rsi"], r.get("min"), r.get("max"))
        if r.get("zone") == "oversold":
            check("rsi_zone", f"RSI {r['period']} oversold (≤ {r['oversold']:g})", None if m["rsi"] is None else m["rsi"] <= r["oversold"])
        elif r.get("zone") == "overbought":
            check("rsi_zone", f"RSI {r['period']} overbought (≥ {r['overbought']:g})", None if m["rsi"] is None else m["rsi"] >= r["overbought"])
    if filters.get("rvol"):
        r = filters["rvol"]
        bound("rvol", f"Relative volume ({r['period']}d) {rng(r.get('min'), r.get('max'), '×')}", m["rvol"], r.get("min"), r.get("max"))
    if bbf:
        if bbf.get("position"):
            pos = bbf["position"]
            ok = None
            if None not in (m["bb_upper"], m["bb_lower"], m["close"]):
                ok = (m["close"] > m["bb_upper"] if pos == "above_upper" else m["close"] < m["bb_lower"]
                      if pos == "below_lower" else m["bb_lower"] <= m["close"] <= m["bb_upper"])
            check("bb_position", {"above_upper": "Close above upper band", "below_lower": "Close below lower band",
                                  "inside": "Close inside the bands"}[pos] + f" (BB {bb_p}, {bb_k:g})", ok)
        if "pctb_min" in bbf or "pctb_max" in bbf:
            bound("bb_pctb", f"%B {rng(bbf.get('pctb_min'), bbf.get('pctb_max'))}", m["pctb"], bbf.get("pctb_min"), bbf.get("pctb_max"))
        if bbf.get("squeeze"):
            L = bbf["squeeze_lookback"]
            ok = None
            if n >= L:
                with np.errstate(divide="ignore", invalid="ignore"):
                    bw = (up - lo) / mid
                win = bw[i - L + 1:i + 1]
                if np.all(np.isfinite(win)):
                    ok = bool(win[-1] <= win.min() + 1e-12)
            check("bb_squeeze", f"Band width at its {L}-bar low (squeeze)", ok)

    if any(ch["pass"] is False for ch in checks):
        status = "no_match"
    elif any(ch["pass"] is None for ch in checks):
        status = "insufficient_data"
    elif n == 0:
        status = "insufficient_data"
    else:
        status = "match"
    return {"metrics": _rounded(m), "checks": checks, "status": status}


def prepare_bars(bars: List[dict], inst, as_of: Optional[str], now: datetime) -> Tuple[List[dict], bool]:
    """Remove the still-forming bar and anything after `as_of`. Returns (bars, partial_excluded)."""
    partial = chart_data.last_bar_partial(bars, TIMEFRAME, inst, now)
    if partial:
        bars = bars[:-1]
    if as_of:
        bars = [b for b in bars if b["t"] <= as_of]
    return bars, partial



# --------------------------------------------------------------------------------------------------------- shared fetch
class FetchBudget:
    """Per-run download budget shared by the symbols of one scan (or one alert evaluation): at most `max_fetches`
    uncached downloads, no further downloads after a provider rate limit. Thread-safe."""
    def __init__(self, max_fetches: int, what: str = "scan", again: str = "Scan again"):
        self.max_fetches, self.what, self.again = max_fetches, what, again
        self.fetches = self.cache_hits = 0
        self.rate_limited = False
        self._lock = threading.Lock()

    def reserve(self) -> Optional[str]:
        """None if a download may start (and counts it), else the reason it may not."""
        with self._lock:
            if self.rate_limited:
                return f"Not requested: the provider rate-limited an earlier symbol in this {self.what}."
            if self.fetches >= self.max_fetches:
                return (f"Not requested: this {self.what} reached its limit of {self.max_fetches} downloads. "
                        f"{self.again} to continue (already-downloaded symbols are reused).")
            self.fetches += 1
            return None

    def hit(self):
        with self._lock:
            self.cache_hits += 1

    def limited(self):
        with self._lock:
            self.rate_limited = True


def load_completed_bars(svc, sym: str, budget: FetchBudget, *, as_of: Optional[str], now: datetime,
                        deadline: Optional[float] = None) -> dict:
    """Completed daily bars for `sym` through the shared chart cache, within `budget`. Never raises for provider
    problems. Returns {"status": "ok", "bars", "extra"} or {"status": skipped | invalid_symbol | rate_limited | no_data |
    provider_error | insufficient_data, "reason", "extra"}. Bars after `as_of` and a still-forming bar are removed."""
    if deadline is not None and time.monotonic() > deadline:
        return {"status": "skipped", "reason": f"Scan time limit ({config.SCREENER_SCAN_DEADLINE_SECONDS:g}s) reached.",
                "extra": {}}
    try:
        cached = svc.candles_cached(sym, TIMEFRAME.yahoo_interval, LOOKBACK)
    except market_data.InvalidSymbol as e:
        return {"status": "invalid_symbol", "reason": chart_data.safe_error_message(e), "extra": {}}
    if not cached:
        why = budget.reserve()
        if why:
            return {"status": "skipped", "reason": why, "extra": {}}
    try:
        if cached:
            got = chart_data._fetch(svc, sym, TIMEFRAME, LOOKBACK)
        else:
            with _FETCH_SEM:
                got = chart_data._fetch(svc, sym, TIMEFRAME, LOOKBACK)
    except market_data.RateLimited as e:
        budget.limited()
        return {"status": "rate_limited", "reason": chart_data.safe_error_message(e), "extra": {}}
    except market_data.ProviderError as e:
        kind = getattr(e, "kind", "")
        return {"status": "no_data" if kind == "no_data" else "provider_error", "reason": chart_data.safe_error_message(e),
                "extra": {}}
    except market_data.InvalidSymbol as e:
        return {"status": "invalid_symbol", "reason": chart_data.safe_error_message(e), "extra": {}}
    except Exception as e:  # noqa: BLE001 - an adapter bug must not abort the other symbols
        return {"status": "provider_error", "reason": f"Unexpected provider failure ({type(e).__name__}).", "extra": {}}
    if got.get("from_cache"):
        budget.hit()
    inst = market_data.resolve_instrument(sym)
    bars, quality = chart_data.normalize_candles(got["frame"], tz_name=inst.timezone, intraday=False)
    if not bars:
        return {"status": "no_data", "reason": "The provider returned no valid daily bars.",
                "extra": {"from_cache": got.get("from_cache")}}
    bars, partial = prepare_bars(bars, inst, as_of, now)
    extra = {"partial_bar_excluded": partial, "from_cache": bool(got.get("from_cache")),
             "cache_age_seconds": got.get("cache_age_seconds"), "bars_available": len(bars),
             "dropped_bars": sum(quality["dropped"].values()), "retrieved_ts": got.get("retrieved_ts")}
    if not bars:
        return {"status": "insufficient_data", "reason": "No completed bars on or before the evaluation date.", "extra": extra}
    return {"status": "ok", "bars": bars, "extra": extra}


# --------------------------------------------------------------------------------------------------------- scan
def _row(sym: str, status: str, reason: Optional[str] = None, **extra) -> dict:
    try:
        inst = market_data.resolve_instrument(sym)
        meta = {"exchange": inst.exchange, "currency": inst.currency_hint, "timezone": inst.timezone}
    except market_data.InvalidSymbol:
        meta = {"exchange": None, "currency": None, "timezone": None}
    return {"symbol": sym, **meta, "status": status, "reason": reason, "metrics": None, "checks": [],
            "evaluated_bar": None, "partial_bar_excluded": False, "from_cache": None, "cache_age_seconds": None,
            "bars_available": 0, **extra}


def run_scan(req: dict, *, svc=None, job: Optional[dict] = None, now: Optional[datetime] = None) -> dict:
    """Evaluate every symbol of a resolved request. Per-symbol failures never abort the scan."""
    svc = svc or market_data.get_service()
    now = now or _now()
    t0 = time.monotonic()
    deadline = t0 + config.SCREENER_SCAN_DEADLINE_SECONDS
    syms = req["symbols"]
    state = {"done": 0, "cancelled": False}
    budget = FetchBudget(config.SCREENER_MAX_FETCHES, "scan", "Scan again")
    lock = threading.Lock()
    rows: List[Optional[dict]] = [None] * len(syms)

    def progress():
        if job is not None:
            with forecast_service._lock:
                job["progress"] = {"total": len(syms), "done": state["done"], "provider_requests": budget.fetches,
                                   "cache_hits": budget.cache_hits}

    def cancelled() -> bool:
        if job is None:
            return False
        with forecast_service._lock:
            return bool(job.get("cancel"))

    def one(idx: int, sym: str) -> dict:
        if cancelled():
            with lock:
                state["cancelled"] = True
            return _row(sym, "skipped", "Scan cancelled before this symbol was evaluated.")
        got = load_completed_bars(svc, sym, budget, as_of=req["as_of"], now=now, deadline=deadline)
        if got["status"] != "ok":
            return _row(sym, got["status"], got["reason"], **got["extra"])
        bars, extra = got["bars"], got["extra"]
        ev = evaluate(bars, req["filters"])
        reason = None
        if ev["status"] == "insufficient_data":
            unknown = [ch["label"] for ch in ev["checks"] if ch["pass"] is None]
            reason = (f"Not enough history ({len(bars)} bars) to evaluate: " + "; ".join(unknown)) if unknown else None
        out = _row(sym, ev["status"], reason, **extra)
        out.update(metrics=ev["metrics"], checks=ev["checks"], evaluated_bar=bars[-1]["t"])
        return out

    def task(idx: int, sym: str):
        r = one(idx, sym)
        rows[idx] = r
        with lock:
            state["done"] += 1
        progress()

    progress()
    with ThreadPoolExecutor(max_workers=config.SCREENER_CONCURRENCY, thread_name_prefix="screener-sym") as ex:
        list(ex.map(lambda a: task(*a), enumerate(syms)))

    counts = {k: 0 for k in ("match", "no_match", "insufficient_data", "no_data", "provider_error", "rate_limited",
                             "invalid_symbol", "skipped")}
    for r in rows:
        counts[r["status"]] += 1
    counts["evaluated"] = counts["match"] + counts["no_match"] + counts["insufficient_data"]
    counts["total"] = len(rows)
    complete = counts["skipped"] == 0
    notes = []
    if budget.rate_limited:
        notes.append("The provider rate-limited this scan; symbols after that were not requested. Wait a minute and scan again.")
    if counts["skipped"] and not state["cancelled"]:
        notes.append(f"{counts['skipped']} symbol(s) were skipped by the scan limits; their results are not shown as matches or misses.")
    evaluated = sorted({r["evaluated_bar"] for r in rows if r["evaluated_bar"]})
    return {
        "status": "cancelled" if state["cancelled"] else ("complete" if complete else "partial"),
        "scan_ts": now.replace(microsecond=0).isoformat(), "timeframe": TIMEFRAME.id, "lookback": LOOKBACK,
        "bar_basis": "completed daily bars", "as_of": req["as_of"], "universe": {"id": req["universe"], "label": req["label"],
                                                                                 "size": len(syms)},
        "filters": req["filters"], "counts": counts, "evaluated_bars": evaluated,
        "provider_requests": budget.fetches, "cache_hits": budget.cache_hits,
        "duration_ms": round((time.monotonic() - t0) * 1000, 1), "freshness": market_data.FRESHNESS_HISTORICAL,
        "provider": "yahoo", "notes": notes, "rows": rows,
        "limits": {"max_symbols": config.SCREENER_MAX_SYMBOLS, "max_fetches_per_scan": config.SCREENER_MAX_FETCHES,
                   "concurrency": config.SCREENER_CONCURRENCY},
    }


# --------------------------------------------------------------------------------------------------------- jobs + results
def _store(key: str, payload: dict) -> None:
    with _results_lock:
        _RESULTS[key] = (time.monotonic(), payload)
        _RESULTS.move_to_end(key)
        while len(_RESULTS) > _MAX_RESULTS:
            _RESULTS.popitem(last=False)


def get_result(key: str) -> Optional[dict]:
    if not isinstance(key, str) or not key.startswith("screener|") or len(key) > 64:
        return None
    with _results_lock:
        item = _RESULTS.get(key)
        if not item or time.monotonic() - item[0] > RESULT_TTL_SECONDS:
            return None
        return item[1]


def submit_scan(req: dict, *, svc=None) -> dict:
    """Queue a scan on the screener worker (identical in-flight scans share one job). Progress is job['progress']; the
    payload is stored under job['result_key'] (also for a cancelled scan, which keeps its partial rows)."""
    key = scan_key(req)

    def fn(job):
        payload = run_scan(req, svc=svc, job=job)
        rk = f"{key}|{job['id']}"[:64]
        rk = "screener|" + hashlib.sha256(rk.encode()).hexdigest()[:32]
        _store(rk, {"key": rk, **payload})
        if payload["status"] == "cancelled":
            with forecast_service._lock:
                job["result_key"] = rk
            raise forecast_service.Cancelled()
        return rk
    return forecast_service.submit_task("screener", key, fn, executor=_SCAN_EXEC)


# --------------------------------------------------------------------------------------------------------- CSV export
# Stable column order (documented in docs/API.md). There is no company-name column: the history provider does not
# supply names reliably, and the export never guesses.
CSV_COLUMNS = ("symbol", "exchange", "currency", "status", "evaluated_bar", "close", "prev_close", "change", "change_pct",
               "volume", "avg_volume", "rvol", "rvol_period", "rsi", "rsi_period", "sma_50", "sma_200", "other_moving_averages",
               "trend", "volatility_20d", "bb_lower", "bb_middle", "bb_upper", "bb_period", "bb_k", "pctb", "bandwidth",
               "checks_passed", "checks_total", "filter_results", "reason", "partial_bar_excluded", "from_cache",
               "data_retrieved_utc", "freshness", "timeframe", "as_of", "scan_ts_utc", "universe")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "|", "%")
_METRIC_COLS = ("close", "prev_close", "change", "change_pct", "volume", "avg_volume", "rvol", "rvol_period", "rsi",
                "rsi_period", "sma_50", "sma_200", "trend", "volatility_20d", "bb_lower", "bb_middle", "bb_upper",
                "bb_period", "bb_k", "pctb", "bandwidth")
_MA_RE = re.compile(r"^(sma|ema)_\d+$")


def csv_text(v) -> str:
    """One CSV cell. Numbers are written as numbers; text that a spreadsheet could execute as a formula (leading = + - @
    tab, CR, | or %) is prefixed with an apostrophe; line breaks inside text become spaces. Missing values are empty."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return ""
        return repr(v) if isinstance(v, float) else str(v)
    text = " ".join(str(v).split())                   # tabs, CR and LF inside text become single spaces
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def to_csv(result: dict) -> Tuple[bytes, str]:
    """(UTF-8 CSV bytes with BOM, safe file name) for a stored scan result. Generated in memory; nothing is written to
    disk. Rows follow the result's universe order."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    w.writerow(CSV_COLUMNS)
    meta = {"freshness": result.get("freshness"), "timeframe": result.get("timeframe"), "as_of": result.get("as_of"),
            "scan_ts_utc": result.get("scan_ts"), "universe": (result.get("universe") or {}).get("label")}
    for r in result.get("rows") or []:
        m = r.get("metrics") or {}
        checks = r.get("checks") or []
        others = "; ".join(f"{k}={csv_text(m[k])}" for k in sorted(m) if _MA_RE.match(k) and k not in ("sma_50", "sma_200")
                           and m[k] is not None)
        results = "; ".join(f"{c.get('label')}: {'pass' if c.get('pass') is True else 'fail' if c.get('pass') is False else 'unknown'}"
                            for c in checks)
        row = {"symbol": r.get("symbol"), "exchange": r.get("exchange"), "currency": r.get("currency"),
               "status": r.get("status"), "evaluated_bar": r.get("evaluated_bar"),
               **{k: m.get(k) for k in _METRIC_COLS}, "other_moving_averages": others,
               "checks_passed": sum(1 for c in checks if c.get("pass") is True), "checks_total": len(checks),
               "filter_results": results, "reason": r.get("reason"), "partial_bar_excluded": r.get("partial_bar_excluded"),
               "from_cache": r.get("from_cache"), "data_retrieved_utc": r.get("retrieved_ts"), **meta}
        w.writerow([csv_text(row.get(c)) for c in CSV_COLUMNS])
    uid = re.sub(r"[^A-Za-z0-9_-]", "", str((result.get("universe") or {}).get("id") or "scan"))[:24] or "scan"
    day = re.sub(r"[^0-9-]", "", str(result.get("scan_ts") or ""))[:10] or "undated"
    return ("﻿" + buf.getvalue()).encode("utf-8"), f"screener_{uid}_{day}.csv"
