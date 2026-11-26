"""
chart_data.py -- read-only data layer for the interactive price chart (Instrument Research).

What it does
  * Declares the chart timeframes the history provider (Yahoo Finance via yfinance) is documented to serve, with the
    lookback ranges allowed for each. Nothing outside this table is requested, so the UI never offers a timeframe the
    provider cannot supply. Per-instrument availability is not known in advance: when the provider returns no bars
    for a timeframe the response says so (status "no_data") instead of substituting anything.
  * Normalises provider candles: non-finite / non-positive prices and impossible OHLC relationships are DROPPED (never
    repaired), duplicate timestamps keep the last row, rows are sorted, a missing or negative volume becomes null.
    Every removal is counted in `quality`. Gaps (holidays, halts, missing intraday slots) are reported, never filled.
  * Places every bar in the exchange's time zone; flags the newest bar when it is still forming.
  * Computes SMA, EMA, Bollinger Bands, RSI and a volume moving average from trailing windows only (no look-ahead),
    with explicit "insufficient_data" when the history is shorter than the window.
  * Compares the instrument with a benchmark as percentage change from the first COMMON bar (never raw prices).

Nothing here places, modifies or reads orders, portfolios or broker state.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

import config
import indicators
import market_data
import market_session


# ---------------------------------------------------------------------------------------------------------------- timeframes
@dataclass(frozen=True)
class Timeframe:
    id: str                 # API / UI id
    label: str
    yahoo_interval: str     # what yfinance is asked for
    seconds: int            # nominal bar length (daily = 1 trading day, weekly = 1 week)
    intraday: bool
    ranges: Tuple[str, ...]
    default_range: str
    cache_ttl: float        # seconds a fetched frame is reused


# Yahoo serves 1-minute bars for roughly the last 30 days (at most 7 days per request), 5/15/30-minute bars for the last
# 60 days and hourly bars for the last 730 days. The ranges below stay inside those limits. These are the provider's
# published/observed limits; they have not been re-verified against the live provider by this build's tests.
TIMEFRAMES: Dict[str, Timeframe] = {tf.id: tf for tf in (
    Timeframe("1m", "1 minute", "1m", 60, True, ("1d", "5d"), "1d", 60.0),
    Timeframe("5m", "5 minutes", "5m", 300, True, ("1d", "5d", "1mo"), "5d", 60.0),
    Timeframe("15m", "15 minutes", "15m", 900, True, ("5d", "1mo"), "5d", 120.0),
    Timeframe("30m", "30 minutes", "30m", 1800, True, ("5d", "1mo"), "1mo", 120.0),
    Timeframe("1h", "1 hour", "60m", 3600, True, ("1mo", "3mo", "6mo", "1y"), "3mo", 300.0),
    Timeframe("1d", "Daily", "1d", 86400, False, ("1mo", "3mo", "6mo", "1y", "2y", "5y", "10y"), "1y", 900.0),
    Timeframe("1w", "Weekly", "1wk", 604800, False, ("1y", "2y", "5y", "10y", "max"), "5y", 900.0),
)}
DEFAULT_TIMEFRAME = "1d"
MAX_BARS = 5000             # the newest MAX_BARS are returned; indicators are computed on the full series first

BENCHMARKS = (("^NSEI", "NIFTY 50"), ("^BSESN", "SENSEX"), ("^NSEBANK", "NIFTY Bank"),
              ("^GSPC", "S&P 500"), ("^IXIC", "NASDAQ Composite"))

# Indicator parameter bounds. Duplicates are rejected so the chart never draws the same line twice.
LIMITS = {
    "sma": {"min": 2, "max": 400, "max_count": 3, "default": [20, 50]},
    "ema": {"min": 2, "max": 400, "max_count": 3, "default": []},
    "bb": {"period_min": 5, "period_max": 200, "k_min": 0.5, "k_max": 4.0, "default": None, "suggested": [20, 2.0]},
    "rsi": {"min": 2, "max": 100, "default": None, "suggested": 14},
    "vma": {"min": 2, "max": 200, "default": None, "suggested": 20},
}

_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)     # replaced by tests


class ChartRequestError(ValueError):
    """Invalid chart request (400)."""


_PATH_RE = re.compile(r"(?:\b[A-Za-z]:[\\/]|\\\\|/(?:home|Users|root|tmp|var|etc|opt|mnt)/)[^\s'\"<>]*")
# Also catches compound names (apikey=, access_token:, x-api-key=, client_secret=), not only a bare "key=".
_KV_SECRET_RE = re.compile(r"(?i)\b([\w-]*(?:token|key|secret|password|passwd|pwd|cookie|session|auth)[\w-]*)(\s*[:=]\s*)[^\s&'\",;]+")


def safe_error_message(e: BaseException, limit: int = 240) -> str:
    """Provider error text for the browser: configured secrets and credential-looking values redacted (security.redact),
    plus anything shaped like `token=...` and local filesystem paths removed. Truncated."""
    import security
    text = security.redact(str(e)) or e.__class__.__name__
    text = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    text = _PATH_RE.sub("[path]", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def capabilities() -> dict:
    return {
        "provider": "yahoo",
        "provider_note": "Chart candles come from Yahoo Finance through the unofficial yfinance library. Intraday "
                         "freshness is not guaranteed by the provider (normally delayed), so intraday charts are labelled "
                         "'unverified', never live.",
        "timeframes": [{"id": tf.id, "label": tf.label, "intraday": tf.intraday, "seconds": tf.seconds,
                        "ranges": list(tf.ranges), "default_range": tf.default_range} for tf in TIMEFRAMES.values()],
        "default_timeframe": DEFAULT_TIMEFRAME,
        "indicators": LIMITS,
        "benchmarks": [{"symbol": s, "label": l} for s, l in BENCHMARKS],
        "max_bars": MAX_BARS,
    }


def resolve_timeframe(tf_id: Optional[str], range_id: Optional[str]) -> Tuple[Timeframe, str]:
    tf = TIMEFRAMES.get((tf_id or DEFAULT_TIMEFRAME).strip())
    if tf is None:
        raise ChartRequestError(f"timeframe must be one of: {', '.join(TIMEFRAMES)}.")
    rng = (range_id or tf.default_range).strip()
    if rng not in tf.ranges:
        raise ChartRequestError(f"range '{rng[:12]}' is not available for the {tf.label} timeframe; "
                                f"use one of: {', '.join(tf.ranges)}.")
    return tf, rng


# ---------------------------------------------------------------------------------------------------------------- parameters
_INT_LIST = re.compile(r"^\s*\d{1,4}(\s*,\s*\d{1,4})*\s*$")


def _int_list(name: str, raw: Optional[str]) -> List[int]:
    if raw is None or raw.strip() == "":
        return []
    if len(raw) > 40 or not _INT_LIST.match(raw):
        raise ChartRequestError(f"{name} must be a comma-separated list of whole-number periods.")
    vals = [int(v) for v in raw.split(",")]
    lim = LIMITS[name]
    if len(vals) > lim["max_count"]:
        raise ChartRequestError(f"At most {lim['max_count']} {name.upper()} lines are allowed.")
    for v in vals:
        if not lim["min"] <= v <= lim["max"]:
            raise ChartRequestError(f"{name.upper()} period must be between {lim['min']} and {lim['max']} (got {v}).")
    if len(set(vals)) != len(vals):
        raise ChartRequestError(f"Duplicate {name.upper()} period: each period may appear once.")
    return vals


def _one_int(name: str, raw: Optional[str]) -> Optional[int]:
    if raw is None or raw.strip() == "":
        return None
    if not re.match(r"^\s*\d{1,4}\s*$", raw):
        raise ChartRequestError(f"{name} must be a whole-number period.")
    v, lim = int(raw), LIMITS[name]
    if not lim["min"] <= v <= lim["max"]:
        raise ChartRequestError(f"{name.upper()} period must be between {lim['min']} and {lim['max']} (got {v}).")
    return v


def _bb(raw: Optional[str]) -> Optional[Tuple[int, float]]:
    if raw is None or raw.strip() == "":
        return None
    m = re.match(r"^\s*(\d{1,4})\s*,\s*(\d{1,2}(?:\.\d{1,2})?)\s*$", raw)
    if not m:
        raise ChartRequestError("bb must be 'period,multiplier', for example 20,2.")
    n, k, lim = int(m.group(1)), float(m.group(2)), LIMITS["bb"]
    if not lim["period_min"] <= n <= lim["period_max"]:
        raise ChartRequestError(f"Bollinger period must be between {lim['period_min']} and {lim['period_max']} (got {n}).")
    if not lim["k_min"] <= k <= lim["k_max"]:
        raise ChartRequestError(f"Bollinger multiplier must be between {lim['k_min']} and {lim['k_max']} (got {k:g}).")
    return n, k


def parse_indicator_spec(args) -> dict:
    """`args` is any mapping with .get (Flask request.args). Unknown keys are ignored; bad values raise ChartRequestError."""
    return {"sma": _int_list("sma", args.get("sma")), "ema": _int_list("ema", args.get("ema")),
            "bb": _bb(args.get("bb")), "rsi": _one_int("rsi", args.get("rsi")), "vma": _one_int("vma", args.get("vma"))}


# ---------------------------------------------------------------------------------------------------------------- candles
def _zone(tz_name: str):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("America/New_York")


def normalize_candles(df: Optional[pd.DataFrame], *, tz_name: str, intraday: bool) -> Tuple[List[dict], dict]:
    """Provider frame -> (bars, quality). Never modifies `df`. Bars are ascending, unique by time, finite and consistent.

    Time handling: a tz-aware index is converted to the exchange zone; a naive index is taken as exchange-local wall-clock
    time (what data_sources.standardize_dataframe produces by default). For daily/weekly bars only the calendar date is
    kept, read in the provider's own zone, so a bar is never shifted onto another trading day by a zone conversion.
    Intraday wall-clock times that do not exist or are ambiguous in the exchange zone (DST changes) are dropped.
    """
    q = {"input_rows": 0, "output_rows": 0, "unsorted_input": False, "volume_missing": 0,
         "dropped": {"missing_columns": 0, "non_finite": 0, "non_positive": 0, "ohlc_inconsistent": 0,
                     "duplicate_timestamp": 0, "invalid_time": 0}}
    if df is None or len(df) == 0:
        return [], q
    q["input_rows"] = int(len(df))
    cols = {c.lower(): c for c in df.columns}
    need = ["open", "high", "low", "close"]
    if any(c not in cols for c in need):
        q["dropped"]["missing_columns"] = int(len(df))
        return [], q
    tz = _zone(tz_name)
    idx = pd.DatetimeIndex(pd.to_datetime(df.index, errors="coerce"))
    if intraday:
        if idx.tz is None:
            idx = idx.tz_localize(tz, ambiguous="NaT", nonexistent="NaT")
        else:
            idx = idx.tz_convert(tz)
    num = lambda c: pd.to_numeric(df[cols[c]], errors="coerce").to_numpy(dtype=float)
    o, hi, lo, c = num("open"), num("high"), num("low"), num("close")
    v = pd.to_numeric(df[cols["volume"]], errors="coerce").to_numpy(dtype=float) if "volume" in cols else np.full(len(df), np.nan)

    rows = []
    for i in range(len(df)):
        stamp = idx[i]
        if stamp is pd.NaT or pd.isna(stamp):
            q["dropped"]["invalid_time"] += 1
            continue
        px = (o[i], hi[i], lo[i], c[i])
        if not all(math.isfinite(x) for x in px):
            q["dropped"]["non_finite"] += 1
            continue
        if min(px) <= 0:
            q["dropped"]["non_positive"] += 1
            continue
        tol = 1e-9 * max(px)
        if hi[i] + tol < max(o[i], c[i], lo[i]) or lo[i] - tol > min(o[i], c[i], hi[i]):
            q["dropped"]["ohlc_inconsistent"] += 1
            continue
        vol = v[i]
        if not math.isfinite(vol) or vol < 0:
            vol = None
            q["volume_missing"] += 1
        if intraday:
            local = stamp.to_pydatetime()
            key = int(local.timestamp())
            t = local.strftime("%Y-%m-%dT%H:%M")
            day = local.strftime("%Y-%m-%d")
        else:
            d = stamp.date()
            day = t = d.isoformat()
            key = int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp())
        rows.append((key, {"t": t, "ts": key, "day": day, "o": float(o[i]), "h": float(hi[i]), "l": float(lo[i]),
                           "c": float(c[i]), "v": None if vol is None else float(vol)}))

    keys = [k for k, _ in rows]
    if any(b < a for a, b in zip(keys, keys[1:])):
        q["unsorted_input"] = True
    by_time: Dict[int, dict] = {}
    for k, bar in rows:                         # stable: a later duplicate replaces an earlier one ("keep last")
        if k in by_time:
            q["dropped"]["duplicate_timestamp"] += 1
        by_time[k] = bar
    bars = [by_time[k] for k in sorted(by_time)]
    q["output_rows"] = len(bars)
    return bars, q


def gap_report(bars: List[dict], tf: Timeframe) -> dict:
    """Counts gaps; never fills them. Exchange holidays are not modelled, so a missing weekday is reported as
    'holiday or missing data' rather than guessed."""
    out = {"note": "Gaps are shown as they are: no candle is interpolated or carried forward."}
    if len(bars) < 2:
        return {**out, "count": 0}
    if tf.intraday:
        slots = gaps = 0
        for a, b in zip(bars, bars[1:]):
            if a["day"] == b["day"]:
                missing = int(round((b["ts"] - a["ts"]) / tf.seconds)) - 1
                if missing > 0:
                    gaps += 1
                    slots += missing
        return {**out, "count": gaps, "missing_intraday_slots": slots, "sessions": len({b["day"] for b in bars}),
                "detail": "Missing slots inside a trading day (overnight and weekend breaks are not counted)."}
    if tf.id == "1d":
        dates = [datetime.fromisoformat(b["t"]).date() for b in bars]
        weekdays = 0
        for a, b in zip(dates, dates[1:]):
            weekdays += int(np.busday_count(a + timedelta(days=1), b))
        return {**out, "count": weekdays, "missing_weekdays": weekdays,
                "detail": "Weekdays with no bar: exchange holidays or missing provider data (holidays are not modelled)."}
    dates = [datetime.fromisoformat(b["t"]).date() for b in bars]
    weeks = sum(max(0, round((b - a).days / 7) - 1) for a, b in zip(dates, dates[1:]))
    return {**out, "count": weeks, "missing_weeks": weeks, "detail": "Calendar weeks with no bar."}


def last_bar_partial(bars: List[dict], tf: Timeframe, inst, now: Optional[datetime] = None) -> bool:
    """True when the newest bar's period has not ended yet (its values will still change)."""
    if not bars:
        return False
    now = now or _now()
    tz = _zone(inst.timezone)
    local = now.astimezone(tz)
    last = bars[-1]
    if tf.intraday:
        return now.timestamp() < last["ts"] + tf.seconds
    bar_date = datetime.fromisoformat(last["t"]).date()
    over_today = local.weekday() >= 5 or market_session.session_is_over(local, inst.exchange)
    if tf.id == "1d":
        return bar_date == local.date() and not over_today
    week_end = bar_date + timedelta(days=4 - bar_date.weekday()) if bar_date.weekday() < 5 else bar_date
    if local.date() > week_end:
        return False
    return not (local.date() == week_end and over_today)


# ---------------------------------------------------------------------------------------------------------------- indicators
def _series(a) -> List[Optional[float]]:
    return [None if not np.isfinite(x) else round(float(x), 6) for x in a]


def _first_index(a) -> Optional[int]:
    idx = np.flatnonzero(np.isfinite(a))
    return int(idx[0]) if len(idx) else None


def compute_indicators(bars: List[dict], spec: dict) -> List[dict]:
    """Trailing-window indicators. Value i uses bars[0..i] only. Each entry states its pane and warm-up."""
    c = np.array([b["c"] for b in bars], float)
    vol = np.array([np.nan if b["v"] is None else b["v"] for b in bars], float)
    n_bars = len(bars)
    out = []

    def entry(kind, params, pane, needed, lines):
        first = None
        for arr in lines.values():
            f = _first_index(arr)
            first = f if first is None or (f is not None and f > first) else first
        status = "ok" if first is not None else "insufficient_data"
        return {"id": kind + ":" + ",".join(str(p) for p in params.values()), "type": kind, "params": params, "pane": pane,
                "status": status, "bars_needed": needed, "bars_available": n_bars, "first_valid_index": first,
                "lines": {k: _series(v) for k, v in lines.items()}}

    for n in spec.get("sma") or []:
        out.append(entry("sma", {"period": n}, "price", n, {"value": indicators.sma_strict(c, n)}))
    for n in spec.get("ema") or []:
        out.append(entry("ema", {"period": n}, "price", n, {"value": indicators.ema_seeded(c, n)}))
    if spec.get("bb"):
        n, k = spec["bb"]
        lo, mid, up = indicators.bollinger(c, n, k) if n_bars else (np.array([]),) * 3
        out.append(entry("bb", {"period": n, "k": k}, "price", n, {"upper": up, "middle": mid, "lower": lo}))
    if spec.get("rsi"):
        n = spec["rsi"]
        out.append(entry("rsi", {"period": n}, "rsi", n + 1, {"value": indicators.rsi(c, n)}))
    if spec.get("vma"):
        n = spec["vma"]
        out.append(entry("vma", {"period": n}, "volume", n, {"value": indicators.sma_strict(vol, n)}))
    return out


# ---------------------------------------------------------------------------------------------------------------- summary
def summarize(bars: List[dict], tf: Timeframe, partial: bool) -> dict:
    """Price/volume context derived ONLY from the returned bars. 'Latest' is the newest bar's close, which is a
    historical (or, intraday, unverified-delay) value -- the live/delayed quote is reported separately by /quote."""
    if not bars:
        return {"available": False}
    last = bars[-1]
    if tf.intraday:
        session = [b for b in bars if b["day"] == last["day"]]
        earlier = [b for b in bars if b["day"] < last["day"]]
        prev_close = earlier[-1]["c"] if earlier else None
        prev_label = "Previous session close"
    else:
        session = [last]
        prev_close = bars[-2]["c"] if len(bars) > 1 else None
        prev_label = "Previous close" if tf.id == "1d" else "Previous week close"
    vols = [b["v"] for b in session if b["v"] is not None]
    hi_bar = max(bars, key=lambda b: b["h"])
    lo_bar = min(bars, key=lambda b: b["l"])
    last20 = [b["v"] for b in bars[-20:]]
    volume_reported = any(b["v"] for b in bars if b["v"] is not None)
    avg20 = (sum(last20) / 20.0) if len(last20) == 20 and all(v is not None for v in last20) and volume_reported else None
    change = None if prev_close is None else last["c"] - prev_close
    return {
        "available": True,
        "last_close": last["c"], "last_bar_time": last["t"], "last_bar_partial": partial,
        "prev_close": prev_close, "prev_close_label": prev_label,
        "change": change, "change_pct": None if prev_close in (None, 0) else (last["c"] / prev_close - 1) * 100,
        "session_label": "Latest session" if tf.intraday else ("Latest bar" if tf.id == "1d" else "Latest week"),
        "session_open": session[0]["o"], "session_high": max(b["h"] for b in session),
        "session_low": min(b["l"] for b in session),
        "session_volume": sum(vols) if vols and volume_reported else None,
        "range_high": hi_bar["h"], "range_high_time": hi_bar["t"], "range_low": lo_bar["l"], "range_low_time": lo_bar["t"],
        "range_return_pct": (last["c"] / bars[0]["c"] - 1) * 100,
        "avg_volume_20": avg20, "volume_reported": volume_reported,
        "bars": len(bars), "first_bar_time": bars[0]["t"],
    }


# ---------------------------------------------------------------------------------------------------------------- assembly
def _fetch(svc, symbol: str, tf: Timeframe, rng: str) -> dict:
    return svc.get_candles(symbol, tf.yahoo_interval, rng, ttl=tf.cache_ttl if tf.intraday else
                           max(tf.cache_ttl, config.HISTORY_TTL_SECONDS))


def _strip(bars: List[dict]) -> List[dict]:
    return [{k: b[k] for k in ("t", "ts", "o", "h", "l", "c", "v")} for b in bars]


def build_chart(symbol: str, tf: Timeframe, rng: str, spec: dict, *, svc=None, now: Optional[datetime] = None) -> dict:
    """Full chart payload. Raises market_data.InvalidSymbol / ProviderError / RateLimited for the API to map."""
    svc = svc or market_data.get_service()
    inst = market_data.resolve_instrument(symbol)
    now = now or _now()
    base = {"instrument": inst.to_dict(), "provider": "yahoo", "timeframe": tf.id, "timeframe_label": tf.label,
            "range": rng, "interval_seconds": tf.seconds, "intraday": tf.intraday, "timezone": inst.timezone,
            "adjusted": True, "adjustment_note": "Prices are split/dividend-adjusted by the provider (yfinance auto_adjust=True).",
            "max_bars": MAX_BARS}
    try:
        got = _fetch(svc, symbol, tf, rng)
    except market_data.ProviderError as e:
        if getattr(e, "kind", "") != "no_data":
            raise
        return {**base, "status": "no_data", "message": f"The provider returned no {tf.label.lower()} bars for "
                f"{inst.yahoo_symbol} over {rng}.", "bars": [], "indicators": [], "summary": {"available": False},
                "freshness": market_data.FRESHNESS_UNAVAILABLE, "from_cache": False}
    bars, quality = normalize_candles(got["frame"], tz_name=inst.timezone, intraday=tf.intraday)
    partial = last_bar_partial(bars, tf, inst, now)
    quality["gaps"] = gap_report(bars, tf)
    ind = compute_indicators(bars, spec)
    truncated = len(bars) > MAX_BARS
    if truncated:                                  # indicators were computed on the full series; slice everything alike
        cut = len(bars) - MAX_BARS
        bars = bars[cut:]
        for e in ind:
            e["lines"] = {k: v[cut:] for k, v in e["lines"].items()}
            e["first_valid_index"] = None if e["first_valid_index"] is None else max(0, e["first_valid_index"] - cut)
    if not bars:
        return {**base, "status": "no_data", "message": "No valid bars remained after data-quality checks.",
                "bars": [], "indicators": [], "summary": {"available": False}, "quality": quality,
                "freshness": market_data.FRESHNESS_UNAVAILABLE, "from_cache": got["from_cache"],
                "retrieved_ts": got["retrieved_ts"]}
    if tf.intraday:
        freshness = market_data.FRESHNESS_UNVERIFIED
        fresh_note = ("Intraday bars from Yahoo are normally delayed and the delay is not guaranteed, so they are "
                      "labelled unverified. Not a live feed.")
        age = max(0.0, now.timestamp() - (bars[-1]["ts"] + tf.seconds))
    else:
        freshness = market_data.FRESHNESS_HISTORICAL
        fresh_note = "Completed historical bars" + (" plus the current, still-forming bar." if partial else ".")
        age = None
    return {**base, "status": "ok", "freshness": freshness, "freshness_note": fresh_note,
            "last_bar_age_seconds": None if age is None else round(age, 1),
            "session": market_session.get_exchange_session(inst, now_utc=now),
            "retrieved_ts": got["retrieved_ts"], "from_cache": got["from_cache"],
            "cache_age_seconds": got["cache_age_seconds"], "last_bar_partial": partial,
            "truncated": truncated, "bars": _strip(bars), "quality": quality, "indicators": ind,
            "summary": summarize(bars, tf, partial)}


def compare(primary: List[dict], bench: List[dict], tf: Timeframe) -> dict:
    """Normalised performance on COMMON bars only: pct_i = (close_i / close_at_first_common_bar - 1) * 100.

    Bars are matched on exchange-local calendar date (daily/weekly) or on the exact UTC bar start (intraday). Bars present
    in only one series are excluded and counted; nothing is interpolated or forward-filled."""
    key = (lambda b: b["ts"]) if tf.intraday else (lambda b: b["t"])
    a = {key(b): b for b in primary}
    b_ = {key(b): b for b in bench}
    common = sorted(set(a) & set(b_))
    excluded = {"instrument_only": len(set(a) - set(b_)), "benchmark_only": len(set(b_) - set(a))}
    if len(common) < 2:
        return {"status": "insufficient_overlap", "common_points": len(common), "excluded": excluded,
                "message": "The instrument and the benchmark have fewer than two bars in common for this timeframe and range."}
    a0, b0 = a[common[0]]["c"], b_[common[0]]["c"]
    pts = [{"t": a[k]["t"], "instrument_pct": round((a[k]["c"] / a0 - 1) * 100, 4),
            "benchmark_pct": round((b_[k]["c"] / b0 - 1) * 100, 4)} for k in common]
    ri, rb = pts[-1]["instrument_pct"], pts[-1]["benchmark_pct"]
    return {"status": "ok", "method": "percent change from the first common bar's close",
            "base_time": pts[0]["t"], "end_time": pts[-1]["t"], "common_points": len(common), "excluded": excluded,
            "instrument_return_pct": ri, "benchmark_return_pct": rb, "relative_pct_points": round(ri - rb, 4),
            "points": pts}


def build_comparison(symbol: str, benchmark: str, tf: Timeframe, rng: str, *, svc=None, now: Optional[datetime] = None) -> dict:
    svc = svc or market_data.get_service()
    inst = market_data.resolve_instrument(symbol)
    try:
        binst = market_data.resolve_instrument(benchmark)
    except market_data.InvalidSymbol as e:
        raise ChartRequestError(f"benchmark: {e}")
    if binst.key == inst.key:
        raise ChartRequestError("Choose a benchmark that is different from the instrument.")
    now = now or _now()
    label = dict(BENCHMARKS).get(binst.yahoo_symbol, binst.yahoo_symbol)
    base = {"instrument": inst.to_dict(), "benchmark": {**binst.to_dict(), "label": label}, "timeframe": tf.id, "range": rng}
    try:
        got_a = _fetch(svc, symbol, tf, rng)
    except market_data.ProviderError as e:
        if getattr(e, "kind", "") != "no_data":
            raise
        return {**base, "status": "no_data", "message": f"The provider returned no bars for {symbol}."}
    bars_a, _ = normalize_candles(got_a["frame"], tz_name=inst.timezone, intraday=tf.intraday)
    if not bars_a:
        return {**base, "status": "no_data", "message": f"No usable bars remained for {symbol} after data quality checks."}
    try:
        got_b = _fetch(svc, benchmark, tf, rng)
    except market_data.ProviderError as e:
        if getattr(e, "kind", "") != "no_data":
            raise
        return {**base, "status": "no_data", "message": f"The provider returned no bars for the benchmark {label}."}
    bars_b, _ = normalize_candles(got_b["frame"], tz_name=binst.timezone, intraday=tf.intraday)
    if not bars_b:
        return {**base, "status": "no_data", "message": f"No usable bars remained for the benchmark {label} after data quality checks."}
    res = compare(bars_a, bars_b, tf)
    warnings = ["The instrument's prices are split/dividend-adjusted; index levels are price indices without "
                "reinvested dividends, so the comparison slightly favours the instrument by its dividend yield."]
    if inst.timezone != binst.timezone:
        warnings.append(("Different time zones: bars are matched by exchange-local calendar date, but the two sessions "
                         "do not cover the same hours.") if not tf.intraday else
                        "Different time zones: intraday bars are matched on the exact time, so overlap is usually small or empty.")
    if inst.currency_hint != binst.currency_hint or inst.currency_hint is None:
        warnings.append("Returns are in each series' own currency; no currency conversion is applied.")
    partial = [n for n, bars, i in (("instrument", bars_a, inst), ("benchmark", bars_b, binst)) if last_bar_partial(bars, tf, i, now)]
    if partial:
        warnings.append(f"The newest bar of the {' and '.join(partial)} is still forming; the latest point will change.")
    return {**base, **res, "warnings": warnings, "retrieved_ts": got_b["retrieved_ts"], "from_cache": got_b["from_cache"]}
