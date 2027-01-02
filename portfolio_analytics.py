"""
portfolio_analytics.py -- read-only Portfolio Intelligence for the PAPER portfolio.

Nothing here writes anything: the paper portfolio file is parsed directly (a PaperBroker is never constructed, because its
constructor creates a missing portfolio file), the trade log is only read, and no order, broker or AI code is imported.
The full metric contract (formula, source, window, missing data, exact/estimated/unavailable) is in
docs/SPRINT5_PORTFOLIO_INTELLIGENCE.md; the essentials are repeated next to each calculation below.

Sections of the payload
  holdings     exact quantities and average cost from the paper state; prices from the quote service (labelled with
               their freshness); unrealised P&L and day change per position.
  totals       cash, invested value, equity, cost basis, unrealised P&L, day change. Summed only when every holding has a
               usable price AND all holdings share one currency (the paper cash has no currency of its own; it is treated
               as being in that currency). Otherwise the total is unavailable with the reason -- never a partial sum.
  allocation   weights, market/currency breakdown, concentration (largest, top 3/5, HHI, effective number), warnings.
               Sector is reported as unavailable: the data provider used here does not supply it reliably.
  risk         HYPOTHETICAL: today's weights (cash earning 0) applied to each holding's trailing completed daily returns,
               rebalanced daily. Annualised volatility, downside deviation, Sharpe, drawdown, correlations, risk
               contributions. It describes the risk of the CURRENT portfolio, not its past performance.
  benchmark    the same hypothetical series against a benchmark index on common dates: cumulative returns, excess, beta,
               correlation, tracking error, relative drawdown.
  performance  ACTUAL history, only when the paper trade log reconciles exactly with the current holdings, average costs
               and a non-negative cash path (see reconcile()). Otherwise unavailable, with the reason.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np

import chart_data
import logging_utils
import config
import market_data
import screener

log = logging_utils.get_logger("portfolio_analytics")

TRADING_DAYS = config.TRADING_DAYS_PER_YEAR          # 252
MIN_OBS = 60                                         # minimum aligned daily returns for any risk statistic
MAX_HOLDINGS = 30                                    # holdings priced and analysed per request
MAX_TRADE_ROWS = 20000                               # trade-log rows considered (the newest)
CACHE_TTL_SECONDS = 60
THRESHOLDS = {"largest_position_pct": 25.0, "top3_pct": 60.0, "hhi": 0.25, "cash_pct_high": 80.0}
BENCH_BY_MARKET = {"IN": "^NSEI", "US": "^GSPC"}
_now = lambda: datetime.now(timezone.utc)            # replaced by tests

_cache_lock = threading.Lock()
_CACHE: "OrderedDict[str, tuple]" = OrderedDict()
_inflight: Dict[str, threading.Event] = {}


class AnalyticsError(ValueError):
    """Invalid request (400)."""


# --------------------------------------------------------------------------------------------------------- inputs
def read_paper_state() -> Tuple[Optional[dict], Optional[str]]:
    """(state, problem). Parses the paper portfolio file WITHOUT creating or changing it."""
    from trading.brokers.paper_broker import PaperStateError, _parse_state, _read_bytes
    path = config.PAPER_PORTFOLIO_PATH
    raw = _read_bytes(path)
    if raw is None:
        return None, "No paper portfolio has been created yet."
    try:
        return _parse_state(raw, path), None
    except PaperStateError:
        return None, "The paper portfolio file could not be read; analytics are unavailable until it is repaired or reset."


def _fingerprint() -> str:
    """Identifies the inputs that change the analytics (portfolio bytes, trade-log size/mtime), never their contents."""
    h = hashlib.sha256()
    for p in (config.PAPER_PORTFOLIO_PATH, config.TRADE_LOG_PATH):
        try:
            st = os.stat(p)
            h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
            if p == config.PAPER_PORTFOLIO_PATH:
                with open(p, "rb") as f:
                    h.update(f.read(200_000))
        except OSError:
            h.update(b"-")
    return h.hexdigest()[:24]


def _market(inst) -> str:
    if inst.exchange in ("NSE", "BSE"):
        return "IN"
    if inst.exchange == "US/UNSPECIFIED":
        return "US"
    return inst.exchange


def _r(x, nd=6):
    return None if x is None or not isinstance(x, (int, float)) or not math.isfinite(x) else round(float(x), nd)


def is_usable_quote(q_dict: Optional[dict]) -> bool:
    """True when a serialized quote dict carries a finite positive price that is neither stale nor unavailable."""
    if not isinstance(q_dict, dict):
        return False
    px = q_dict.get("price")
    return (
        px is not None
        and not isinstance(px, bool)
        and isinstance(px, (int, float))
        and math.isfinite(px)
        and px > 0
        and q_dict.get("freshness") not in ("unavailable", "stale")
    )


def resolve_symbol_currency(symbol: str, q_dict: Optional[dict] = None, inst=None) -> Optional[str]:
    """Trading currency from the quote; without one, only a listing whose currency is certain. None = not known.

    London lines trade in GBp (pence), GBP or USD, and a symbol with an unlisted suffix or a pair (NESN.SW, BTC-INR)
    is not a US stock, so neither is guessed."""
    cur = q_dict.get("currency") if isinstance(q_dict, dict) else None
    if cur:
        return cur
    if inst is None:
        try:
            inst = market_data.resolve_instrument(symbol)
        except market_data.InvalidSymbol:
            return None
    if inst.exchange == "LSE":
        return None
    return inst.currency_hint or ("USD" if _market(inst) == "US" and inst.symbol.isalnum() else None)


_VALID_CURRENCY_RE = re.compile(r"^(?:[A-Z]{3}|[A-Z]{2}[a-z])$")


def normalize_currency_code(raw_cur) -> Optional[str]:
    """Return *raw_cur* if it is a valid ISO-style 3-char currency code (e.g. 'USD', 'GBP', 'GBp'), else None."""
    if not isinstance(raw_cur, str):
        return None
    s = raw_cur.strip()
    if s != raw_cur or not _VALID_CURRENCY_RE.fullmatch(s):
        return None
    return s


def verified_quote_currency(q) -> Optional[str]:
    """Extract independently confirmed currency from a Quote or quote dict (never inferred from symbol hints)."""
    if q is None:
        return None
    if isinstance(q, dict):
        cur = q.get("currency")
        flags = q.get("quality_flags") or ()
    else:
        cur = getattr(q, "currency", None)
        flags = getattr(q, "quality_flags", None) or ()
    if "currency_inferred_from_hint" in flags or "currency_omitted_by_provider" in flags:
        return None
    return normalize_currency_code(cur)


def _excluded_buy_symbols(target_symbol: str, target_yahoo_symbol: str) -> set[str]:
    return {s for s in (target_yahoo_symbol, target_symbol) if s}


def _same_holding(sym: str, excluded: set[str], target_yahoo_symbol: str) -> bool:
    if sym in excluded:
        return True
    try:
        return market_data.resolve_instrument(sym).yahoo_symbol == target_yahoo_symbol
    except market_data.InvalidSymbol:
        return False


def fetch_held_quote_currencies(
    holdings: dict,
    target_yahoo_symbol: str,
    svc=None,
    *,
    target_symbol: str = "",
) -> dict[str, dict]:
    """Fetch quotes for non-target held positions outside any broker transaction lock."""
    if svc is None:
        svc = market_data.get_service()
    excluded = _excluded_buy_symbols(target_symbol, target_yahoo_symbol)
    held_quotes: dict[str, dict] = {}
    for sym, qheld in holdings.items():
        if qheld > 0 and not _same_holding(sym, excluded, target_yahoo_symbol):
            try:
                held_quotes[sym] = svc.get_quote(sym).to_dict()
            except Exception as exc:  # noqa: BLE001 - no quote: currency resolves without one, or stays unknown
                log.warning("no quote for a holding; its currency may stay unknown (%s)", type(exc).__name__)
    return held_quotes


def paper_buy_currency_conflict(
    target_symbol: str,
    target_yahoo_symbol: str,
    target_ccy: Optional[str],
    holdings: dict,
    held_quotes: dict[str, dict],
    *,
    require_target_currency: bool = True,
) -> Optional[tuple[str, str]]:
    """Return (error_code, message) if a paper BUY cannot verify target currency or would mix holding currencies."""
    valid_target_ccy = normalize_currency_code(target_ccy)
    excluded = _excluded_buy_symbols(target_symbol, target_yahoo_symbol)
    others = {
        sym: resolve_symbol_currency(sym, held_quotes.get(sym))
        for sym, qheld in holdings.items()
        if qheld > 0 and not _same_holding(sym, excluded, target_yahoo_symbol)
    }
    if require_target_currency and not valid_target_ccy:
        msg = (f"Cannot buy {target_yahoo_symbol}: quote currency could not be confirmed "
               "(omitted or unverified by provider).")
        return ("unknown_currency", msg)
    if not others:
        return None
    held_ccys = sorted({c for c in others.values() if c})
    unknown = [sym for sym, c in others.items() if not c]
    mixed = bool(valid_target_ccy) and any(c != valid_target_ccy for c in held_ccys)
    if mixed or unknown or not valid_target_ccy:
        if mixed or not unknown:
            msg = (f"Cannot buy {target_yahoo_symbol} ({valid_target_ccy or 'unknown currency'}) while holding "
                   f"{', '.join(held_ccys)} positions without FX conversion.")
        else:
            msg = (f"Cannot buy {target_yahoo_symbol}: the currency of {', '.join(unknown[:10])} could not be "
                   "confirmed (no quote right now), so the order might mix currencies. Try again later.")
        return ("mixed_currency" if mixed else "unknown_currency", msg)
    return None


# --------------------------------------------------------------------------------------------------------- holdings
def holdings_snapshot(state: dict, svc) -> dict:
    """Positions valued at their latest usable quote. Exact: quantities, average cost, cost basis (from the paper state).
    Market-dependent: price, market value, unrealised P&L, day change (labelled with the quote's freshness)."""
    held = [(s, float(q)) for s, q in state["holdings"].items() if float(q) > 0]
    held.sort(key=lambda x: -(x[1] * float(state["avg_price"].get(x[0], 0.0))))
    analysed, skipped = held[:MAX_HOLDINGS], held[MAX_HOLDINGS:]

    def quote(sym):
        try:
            return svc.get_quote(sym).to_dict()
        except Exception as e:  # noqa: BLE001 - one bad symbol must not break the page
            return {"price": None, "freshness": "unavailable", "error": chart_data.safe_error_message(e)}
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="pf-quote") as ex:
        quotes = list(ex.map(lambda x: quote(x[0]), analysed))
    rows = []
    for (sym, qty), q in zip(analysed, quotes):
        try:
            inst = market_data.resolve_instrument(sym)
            exch, mkt, tz = inst.exchange, _market(inst), inst.timezone
            currency = resolve_symbol_currency(sym, q, inst=inst)
        except market_data.InvalidSymbol:
            inst, exch, mkt, tz, currency = None, None, None, None, None
        avg = float(state["avg_price"].get(sym, 0.0)) or None
        usable = is_usable_quote(q)
        px = float(q["price"]) if usable else None
        prev = q.get("prev_close") if usable and q.get("prev_close") and q["prev_close"] > 0 else None
        mv = qty * px if px is not None else None
        cb = qty * avg if avg is not None else None
        rows.append({"symbol": sym, "exchange": exch, "market": mkt, "currency": currency, "timezone": tz,
                     "quantity": qty, "avg_cost": _r(avg), "cost_basis": _r(cb, 2), "price": _r(px),
                     "market_value": _r(mv, 2), "unrealized_pnl": _r(mv - cb, 2) if mv is not None and cb is not None else None,
                     "unrealized_pct": _r((px / avg - 1) * 100, 3) if px and avg else None,
                     "day_change": _r(qty * (px - prev), 2) if px is not None and prev else None,
                     "day_change_pct": _r((px / prev - 1) * 100, 3) if px is not None and prev else None,
                     "quote": {"freshness": q.get("freshness"), "source_ts": q.get("source_ts"), "provider": q.get("provider"),
                               "from_cache": q.get("from_cache"), "error": None if usable else (q.get("error") or "No usable quote.")}})
    return {"rows": rows, "not_analysed": [s for s, _ in skipped]}


def totals(state: dict, rows: List[dict], not_analysed: List[str]) -> dict:
    cash = float(state["cash"])
    currencies = sorted({r["currency"] or "unknown" for r in rows})
    unpriced = [r["symbol"] for r in rows if r["market_value"] is None]
    reason = None
    if not_analysed:
        reason = f"{len(not_analysed)} holding(s) beyond the {MAX_HOLDINGS}-holding analysis limit are not priced."
    elif unpriced:
        reason = "No usable quote for: " + ", ".join(unpriced[:10]) + ". Totals would understate the portfolio, so they are not shown."
    elif len(currencies) > 1:
        reason = ("Holdings are in more than one currency (" + ", ".join(currencies) + ") and this workstation does not "
                  "convert currencies, so they cannot be added up.")
    elif currencies == ["unknown"]:
        reason = "The quote provider did not report a currency for the holdings."
    ok = reason is None
    invested = sum(r["market_value"] for r in rows) if ok else None
    cost = sum(r["cost_basis"] or 0 for r in rows) if all(r["cost_basis"] is not None for r in rows) else None
    day = sum(r["day_change"] for r in rows) if ok and all(r["day_change"] is not None for r in rows) else None
    fresh = sorted({r["quote"]["freshness"] for r in rows if r["quote"]["freshness"]})
    return {"available": ok, "reason": reason, "currency": currencies[0] if ok and rows else None, "cash": _r(cash, 2),
            "invested_value": _r(invested, 2), "equity": _r(cash + invested, 2) if ok else (_r(cash, 2) if not rows else None),
            "cost_basis": _r(cost, 2), "unrealized_pnl": _r(invested - cost, 2) if ok and cost is not None else None,
            "unrealized_pct": _r((invested / cost - 1) * 100, 3) if ok and cost else None,
            "day_change": _r(day, 2), "day_change_pct": _r(day / (cash + invested - day) * 100, 3) if day is not None and (cash + invested - day) > 0 else None,
            "holdings_count": len(rows) + len(not_analysed), "quote_freshness": fresh,
            "cash_currency_note": "Paper cash has no currency of its own; it is counted in the holdings' currency."}


# --------------------------------------------------------------------------------------------------------- allocation
def allocation(rows: List[dict], tot: dict) -> dict:
    if not tot["available"]:
        return {"available": False, "reason": tot["reason"]}
    equity, invested = tot["equity"], tot["invested_value"]
    if not equity or equity <= 0:
        return {"available": False, "reason": "Portfolio equity is zero or negative; weights are undefined."}
    pos = [{"symbol": r["symbol"], "market": r["market"], "exchange": r["exchange"], "market_value": r["market_value"],
            "weight_pct": _r(r["market_value"] / equity * 100, 3),
            "weight_of_invested_pct": _r(r["market_value"] / invested * 100, 3) if invested else None} for r in rows]
    pos.sort(key=lambda p: -p["market_value"])
    w = np.array([p["market_value"] / invested for p in pos]) if invested else np.array([])
    hhi = float(np.sum(w ** 2)) if len(w) else None
    by = lambda key: [{"name": k, "value": _r(v, 2), "weight_pct": _r(v / equity * 100, 3)} for k, v in sorted(
        _group(pos, key).items(), key=lambda kv: -kv[1])]
    conc = {"largest_pct": pos[0]["weight_pct"] if pos else None,
            "largest_symbol": pos[0]["symbol"] if pos else None,
            "top3_pct": _r(sum(p["market_value"] for p in pos[:3]) / equity * 100, 3) if pos else None,
            "top5_pct": _r(sum(p["market_value"] for p in pos[:5]) / equity * 100, 3) if pos else None,
            "hhi": _r(hhi, 4), "effective_holdings": _r(1 / hhi, 2) if hhi else None,
            "cash_pct": _r(tot["cash"] / equity * 100, 3)}
    warn = []
    if conc["largest_pct"] is not None and conc["largest_pct"] > THRESHOLDS["largest_position_pct"]:
        warn.append({"id": "largest_position", "text": f"{conc['largest_symbol']} is {conc['largest_pct']:.1f}% of equity "
                     f"(threshold {THRESHOLDS['largest_position_pct']:.0f}%)."})
    if len(pos) > 3 and conc["top3_pct"] > THRESHOLDS["top3_pct"]:
        warn.append({"id": "top3", "text": f"The three largest holdings are {conc['top3_pct']:.1f}% of equity "
                     f"(threshold {THRESHOLDS['top3_pct']:.0f}%)."})
    if hhi is not None and len(pos) > 1 and hhi > THRESHOLDS["hhi"]:
        warn.append({"id": "hhi", "text": f"Holdings concentration HHI {hhi:.2f} (about {1 / hhi:.1f} equally sized "
                     f"positions); threshold {THRESHOLDS['hhi']:.2f}."})
    if len(pos) == 1:
        warn.append({"id": "single_holding", "text": "The invested part of the portfolio is a single holding."})
    if conc["cash_pct"] is not None and conc["cash_pct"] > THRESHOLDS["cash_pct_high"] and pos:
        warn.append({"id": "cash_high", "text": f"Cash is {conc['cash_pct']:.1f}% of equity; portfolio-level risk figures "
                     f"are dominated by cash (which earns 0 here)."})
    return {"available": True, "positions": pos, "by_market": by("market"), "by_exchange": by("exchange"),
            "concentration": conc, "warnings": warn, "thresholds": THRESHOLDS,
            "sector": {"available": False, "reason": "Sector data is not available from the market-data provider used "
                       "here; nothing is inferred."}}


def _group(pos, key):
    g = defaultdict(float)
    for p in pos:
        g[p[key] or "unknown"] += p["market_value"]
    return g


# --------------------------------------------------------------------------------------------------------- history
def load_histories(symbols: List[str], svc, now) -> Tuple[Dict[str, List[dict]], Dict[str, str], dict]:
    """Completed daily bars (1y) per symbol through the screener's shared cache and download budget."""
    budget = screener.FetchBudget(len(symbols) + 1, "analysis", "Reload")
    out, problems = {}, {}

    def one(sym):
        got = screener.load_completed_bars(svc, sym, budget, as_of=None, now=now)
        return sym, got
    with ThreadPoolExecutor(max_workers=config.SCREENER_CONCURRENCY, thread_name_prefix="pf-hist") as ex:
        for sym, got in ex.map(one, symbols):
            if got["status"] == "ok":
                out[sym] = got["bars"]
            else:
                problems[sym] = f"{got['status'].replace('_', ' ')}: {got['reason']}"
    return out, problems, {"downloads": budget.fetches, "cache_hits": budget.cache_hits}


def align(histories: Dict[str, List[dict]], symbols: List[str]) -> Tuple[List[str], np.ndarray]:
    """Close prices on the dates EVERY symbol traded (inner join on exchange-local dates). Returns computed from these
    aligned prices span the same interval for every asset, so a holiday in one market is never mixed with a trading day
    in another; nothing is forward-filled."""
    maps = [{b["t"]: b["c"] for b in histories[s]} for s in symbols]
    dates = sorted(set.intersection(*(set(m) for m in maps))) if maps else []
    prices = np.array([[m[d] for m in maps] for d in dates], float) if dates else np.zeros((0, len(symbols)))
    return dates, prices


def simple_returns(prices: np.ndarray) -> np.ndarray:
    return prices[1:] / prices[:-1] - 1


def drawdown_stats(returns: np.ndarray, dates: List[str]) -> dict:
    """Wealth W_0 = 1, W_t = prod(1 + r). Drawdown_t = W_t / max(W_0..W_t) - 1. `dates` has len(returns) + 1 entries
    (dates[0] is the base date). Duration = the longest run of consecutive observations below a previous peak."""
    w = np.concatenate([[1.0], np.cumprod(1 + returns)])
    peak = np.maximum.accumulate(w)
    dd = w / peak - 1
    trough = int(np.argmin(dd))
    peak_i = int(np.argmax(w[:trough + 1])) if trough > 0 else 0
    rec = next((j for j in range(trough + 1, len(w)) if w[j] >= w[peak_i]), None) if dd[trough] < -1e-12 else None
    longest = run = 0
    for x in dd:
        run = run + 1 if x < -1e-12 else 0
        longest = max(longest, run)
    return {"max_drawdown_pct": _r(dd[trough] * 100, 3), "peak_date": dates[peak_i], "trough_date": dates[trough],
            "recovery_date": dates[rec] if rec is not None else None,
            "recovered": bool(rec is not None or dd[trough] >= -1e-12),
            "longest_drawdown_days": longest, "current_drawdown_pct": _r(dd[-1] * 100, 3),
            "series": [{"t": d, "drawdown_pct": _r(x * 100, 4)} for d, x in zip(dates, dd)]}


def risk_stats(r: np.ndarray, rf_annual_pct: float) -> dict:
    """Annualised from daily simple returns with 252 trading days. Volatility: sample standard deviation (ddof=1) x
    sqrt(252). Downside deviation: sqrt(mean(min(r, 0)^2)) x sqrt(252) (target return 0). Sharpe: (mean(r) - rf/252) /
    std(r) x sqrt(252), with rf the stated annual risk-free rate; undefined when volatility is 0."""
    n = len(r)
    sd = float(np.std(r, ddof=1))
    down = float(np.sqrt(np.mean(np.minimum(r, 0.0) ** 2)))
    rf_d = rf_annual_pct / 100 / TRADING_DAYS
    return {"observations": n, "mean_daily_return_pct": _r(float(np.mean(r)) * 100, 5),
            "annualized_return_pct": _r((float(np.prod(1 + r)) ** (TRADING_DAYS / n) - 1) * 100, 3),
            "annualized_volatility_pct": _r(sd * math.sqrt(TRADING_DAYS) * 100, 3),
            "downside_deviation_pct": _r(down * math.sqrt(TRADING_DAYS) * 100, 3),
            "sharpe": _r((float(np.mean(r)) - rf_d) / sd * math.sqrt(TRADING_DAYS), 3) if sd > 1e-12 else None,
            "sharpe_note": None if sd > 1e-12 else "Volatility is zero; the Sharpe ratio is undefined.",
            "cumulative_return_pct": _r((float(np.prod(1 + r)) - 1) * 100, 3)}


def beta_stats(rp: np.ndarray, rb: np.ndarray) -> dict:
    """Beta = cov(rp, rb) / var(rb) (both ddof=1); correlation = Pearson; tracking error = std(rp - rb, ddof=1) x
    sqrt(252). Undefined when the benchmark has zero variance."""
    vb = float(np.var(rb, ddof=1))
    if vb <= 1e-18:
        return {"beta": None, "correlation": None, "tracking_error_pct": None, "note": "The benchmark did not move."}
    cov = float(np.cov(rp, rb, ddof=1)[0, 1])
    sp = float(np.std(rp, ddof=1))
    return {"beta": _r(cov / vb, 3), "correlation": _r(cov / (sp * math.sqrt(vb)), 3) if sp > 1e-12 else None,
            "tracking_error_pct": _r(float(np.std(rp - rb, ddof=1)) * math.sqrt(TRADING_DAYS) * 100, 3), "note": None}


def risk_contributions(R: np.ndarray, w: np.ndarray) -> Tuple[Optional[float], Optional[np.ndarray]]:
    """Euler decomposition: sigma_p = sqrt(w' S w) with S the annualised sample covariance (ddof=1);
    RC_i = w_i (S w)_i / sigma_p; sum(RC) = sigma_p. Returns (sigma_p, RC) or (None, None) when sigma_p = 0."""
    S = np.cov(R, rowvar=False, ddof=1) * TRADING_DAYS
    S = np.atleast_2d(S)
    var = float(w @ S @ w)
    if var <= 1e-18:
        return None, None
    sig = math.sqrt(var)
    return sig, w * (S @ w) / sig


def hypothetical_risk(rows, tot, histories, problems, rf) -> dict:
    """Risk of TODAY'S portfolio: current equity weights (cash earning 0) applied to each holding's trailing daily
    returns, rebalanced daily. Not the portfolio's past performance."""
    if not rows:
        return {"available": False, "reason": "The portfolio holds no positions (all cash): there is no market risk to measure."}
    if not tot["available"]:
        return {"available": False, "reason": tot["reason"]}
    missing = [r["symbol"] for r in rows if r["symbol"] not in histories]
    if missing:
        return {"available": False, "reason": "No usable daily history for " + ", ".join(missing[:10]) + ".",
                "problems": {k: problems[k] for k in missing if k in problems}}
    syms = [r["symbol"] for r in rows]
    dates, P = align(histories, syms)
    if len(dates) < MIN_OBS + 1:
        return {"available": False, "reason": f"Only {max(0, len(dates) - 1)} daily returns are available on dates "
                f"common to every holding; at least {MIN_OBS} are needed.", "observations": max(0, len(dates) - 1)}
    R = simple_returns(P)
    w = np.array([r["market_value"] / tot["equity"] for r in rows])
    rp = R @ w
    stats = risk_stats(rp, rf)
    dd = drawdown_stats(rp, dates)
    sig, rc = risk_contributions(R, w)
    per = []
    for j, r in enumerate(rows):
        a = R[:, j]
        sd = float(np.std(a, ddof=1))
        per.append({"symbol": r["symbol"], "weight_pct": _r(w[j] * 100, 3),
                    "annualized_volatility_pct": _r(sd * math.sqrt(TRADING_DAYS) * 100, 3),
                    "downside_deviation_pct": _r(float(np.sqrt(np.mean(np.minimum(a, 0) ** 2))) * math.sqrt(TRADING_DAYS) * 100, 3),
                    "max_drawdown_pct": drawdown_stats(a, dates)["max_drawdown_pct"],
                    "risk_contribution_pct": _r(rc[j] / sig * 100, 3) if rc is not None else None})
    corr = None
    if len(syms) > 1:
        with np.errstate(invalid="ignore", divide="ignore"):
            C = np.corrcoef(R, rowvar=False)
        corr = {"symbols": syms, "matrix": [[_r(x, 3) for x in row] for row in C]}
    return {"available": True, "method": "today's weights x trailing completed daily returns, rebalanced daily",
            "window": {"start": dates[0], "end": dates[-1], "observations": len(R)}, "rf_annual_pct": rf,
            **stats, "drawdown": dd, "portfolio_volatility_check_pct": _r(sig * 100, 3) if sig else None,
            "holdings": per, "correlation": corr,
            "equity_curve": [{"t": d, "value": _r(v, 6)} for d, v in zip(dates, np.concatenate([[1.0], np.cumprod(1 + rp)]))],
            "_rp": rp, "_dates": dates}


def benchmark_compare(series_r: np.ndarray, series_dates: List[str], bench_sym: str, bench_bars, label: str) -> dict:
    """Portfolio and benchmark compared on common dates only (inner join): cumulative returns from the first common date,
    excess return, beta, correlation, tracking error and the drawdown of the relative wealth (portfolio / benchmark)."""
    if not bench_bars:
        return {"available": False, "reason": f"No usable daily history for the benchmark {bench_sym}."}
    pw = dict(zip(series_dates, np.concatenate([[1.0], np.cumprod(1 + series_r)])))
    bm = {b["t"]: b["c"] for b in bench_bars}
    common = sorted(set(pw) & set(bm))
    if len(common) < MIN_OBS + 1:
        return {"available": False, "reason": f"Only {max(0, len(common) - 1)} common daily returns with {bench_sym}; "
                f"at least {MIN_OBS} are needed."}
    pv = np.array([pw[d] for d in common])
    bv = np.array([bm[d] for d in common])
    rp, rb = simple_returns(pv[:, None])[:, 0], simple_returns(bv[:, None])[:, 0]
    wp, wb = pv / pv[0], bv / bv[0]
    rel = wp / wb
    rel_r = rel[1:] / rel[:-1] - 1
    return {"available": True, "benchmark": bench_sym, "label": label, "window": {"start": common[0], "end": common[-1],
            "observations": len(rp)}, "portfolio_return_pct": _r((wp[-1] - 1) * 100, 3),
            "benchmark_return_pct": _r((wb[-1] - 1) * 100, 3), "excess_return_pct_points": _r((wp[-1] - wb[-1]) * 100, 3),
            **beta_stats(rp, rb), "relative_max_drawdown_pct": drawdown_stats(rel_r, common)["max_drawdown_pct"],
            "series": [{"t": d, "portfolio_pct": _r((a - 1) * 100, 4), "benchmark_pct": _r((b - 1) * 100, 4)}
                       for d, a, b in zip(common, wp, wb)],
            "caveats": ["Index levels exclude dividends while holdings use dividend-adjusted closes, which favours the "
                        "portfolio by roughly the dividend yield.", "No currency conversion is applied.",
                        "Only dates on which both the portfolio's holdings and the benchmark traded are used."]}


# --------------------------------------------------------------------------------------------------------- actual history
def _logged_fee(row: dict, side: str, qty: int, px: float) -> float:
    """The trading cost inside a filled row's order_value (see trade_log); 0 for rows written before costs existed."""
    try:
        fee = (float(row["order_value"]) - qty * px) * (1 if side == "BUY" else -1)
    except (KeyError, TypeError, ValueError):
        return 0.0
    rounding = 0.005 + 0.00005 * qty + 1e-6             # the log keeps 2 decimals of the value and 4 of the price
    return fee if rounding < fee < qty * px else 0.0


def reconcile(state: dict, trades: List[dict]) -> dict:
    """Rebuild the paper portfolio's history from the trade log -- only if it provably matches the current state.

    Only filled paper BUY/SELL rows are used. Resets are not logged, so the history before the last moment the portfolio
    could have been empty is unknowable; the window is therefore the SHORTEST suffix of fills that, replayed from no
    holdings, reproduces the current quantities exactly. It is accepted only if, in addition, (a) the replayed average
    costs (average-cost method, as the paper broker uses) equal the stored ones, and (b) the cash implied at the window
    start (current cash + buys - sells) never goes negative while replaying. Start equity = that implied cash. There are
    no deposits or withdrawals inside the window (the paper broker has none), so the equity path is self-financing."""
    fills = []
    for row in trades[-MAX_TRADE_ROWS:]:
        if (row.get("mode") or "").lower() != "paper" or (row.get("status") or "").upper() != "FILLED":
            continue
        act = (row.get("action") or "").upper()
        try:
            qty, px = int(float(row["quantity"])), float(row["current_price"])
            day = datetime.fromisoformat(row["timestamp"]).date().isoformat()
        except (KeyError, TypeError, ValueError):
            return {"status": "inconsistent", "reason": "A filled paper trade in the log could not be read."}
        if act not in ("BUY", "SELL") or qty <= 0 or not math.isfinite(px) or px <= 0:
            return {"status": "inconsistent", "reason": "A filled paper trade in the log has an invalid side, quantity or price."}
        fills.append({"date": day, "ticker": row.get("ticker", ""), "side": act, "qty": qty, "price": px,
                      "fee": _logged_fee(row, act, qty, px)})
    held = {s: float(q) for s, q in state["holdings"].items() if float(q) > 0}
    if not fills:
        return {"status": "no_trades", "reason": "The trade log has no filled paper trades."}
    if not held:
        return {"status": "flat", "reason": "The portfolio holds no positions now, so its past round trips cannot be "
                "attributed reliably (a reset may have happened in between)."}
    net, start = defaultdict(float), None
    for k in range(len(fills) - 1, -1, -1):
        f = fills[k]
        net[f["ticker"]] += f["qty"] if f["side"] == "BUY" else -f["qty"]
        if {s: q for s, q in net.items() if abs(q) > 1e-9} == held:
            start = k
            break
    if start is None:
        return {"status": "inconsistent", "reason": "The filled paper trades in the log do not add up to the current "
                "holdings (the log may be incomplete, or trades were made through another portfolio file)."}
    window = fills[start:]
    cash0 = float(state["cash"]) + sum(f["qty"] * f["price"] * (1 if f["side"] == "BUY" else -1) + f["fee"] for f in window)
    cash, hold, avg, realized = cash0, defaultdict(float), {}, 0.0
    tol_cash = 1e-3 * max(1.0, cash0) + 0.01 * len(window)       # the log stores prices to 4 decimals
    for f in window:
        v = f["qty"] * f["price"]
        cash -= f["fee"]
        if f["side"] == "BUY":
            h0 = hold[f["ticker"]]
            avg[f["ticker"]] = (h0 * avg.get(f["ticker"], 0.0) + v) / (h0 + f["qty"])
            hold[f["ticker"]] = h0 + f["qty"]
            cash -= v
        else:
            if hold[f["ticker"]] < f["qty"] - 1e-9:
                return {"status": "inconsistent", "reason": "Replaying the log would sell more than was held."}
            realized += (f["price"] - avg[f["ticker"]]) * f["qty"]
            hold[f["ticker"]] -= f["qty"]
            cash += v
            if hold[f["ticker"]] <= 1e-9:
                hold.pop(f["ticker"]); avg.pop(f["ticker"], None)
        if cash < -tol_cash:
            return {"status": "inconsistent", "reason": "Replaying the log implies negative cash, so an unrecorded "
                    "deposit or reset must have happened."}
    for s, a in state["avg_price"].items():
        if s in held and abs(avg.get(s, -1) - float(a)) > 1e-3 + 1e-6 * abs(float(a)):
            return {"status": "inconsistent", "reason": f"The average cost of {s} rebuilt from the log does not match the "
                    "paper portfolio."}
    costs = sum(f["fee"] for f in window)
    return {"status": "reconciled", "start_cash": cash0, "fills": window, "realized_pnl": realized - costs, "costs_paid": costs,
            "first_date": window[0]["date"], "trades": len(window)}


def actual_performance(rec: dict, histories: Dict[str, List[dict]], tot: dict, rf: float) -> dict:
    """Daily equity E_d = cash_d + sum(qty_d x close_d) on dates where every symbol held at the end of d has a completed
    close; E_start = implied start cash (all cash before the first fill). Fills are applied at the end of their (local)
    trade date. With no external cash flows, r_d = E_d / E_prev - 1 is the time-weighted return."""
    if rec["status"] != "reconciled":
        return {"available": False, "status": rec["status"], "reason": rec["reason"]}
    syms = sorted({f["ticker"] for f in rec["fills"]})
    missing = [s for s in syms if s not in histories]
    if missing:
        return {"available": False, "status": "no_prices", "reason": "No usable daily history for " + ", ".join(missing[:10]) + "."}
    closes = {s: {b["t"]: b["c"] for b in histories[s]} for s in syms}
    days = sorted({d for s in syms for d in closes[s] if d >= rec["first_date"]})
    cash, hold, i, fills = rec["start_cash"], defaultdict(float), 0, rec["fills"]
    pts, skipped = [(None, rec["start_cash"])], 0
    for d in days:
        while i < len(fills) and fills[i]["date"] <= d:
            f = fills[i]
            sgn = 1 if f["side"] == "BUY" else -1
            hold[f["ticker"]] += sgn * f["qty"]
            cash -= sgn * f["qty"] * f["price"] + f["fee"]
            i += 1
        if any(q > 1e-9 and d not in closes[s] for s, q in hold.items()):
            skipped += 1
            continue
        pts.append((d, cash + sum(q * closes[s][d] for s, q in hold.items() if q > 1e-9)))
    if len(pts) < 3:
        return {"available": False, "status": "short_history", "reason": "Fewer than two valuation dates since the first trade."}
    vals = np.array([v for _, v in pts])
    # The first point is the implied cash just before the first fill; it is labelled, not dated, so it can never be
    # matched to a benchmark close.
    dates = ["before first trade"] + [d for d, _ in pts[1:]]
    r = vals[1:] / vals[:-1] - 1
    monthly = defaultdict(lambda: 1.0)
    for d, x in zip(dates[1:], r):
        monthly[d[:7]] *= 1 + x
    out = {"available": True, "status": "reconciled", "method": "time-weighted daily returns of the reconstructed paper "
           "equity (no external cash flows inside the window)", "window": {"start": rec["first_date"], "end": dates[-1],
           "observations": len(r), "skipped_dates": skipped}, "trades": rec["trades"], "start_equity": _r(rec["start_cash"], 2),
           "realized_pnl": _r(rec["realized_pnl"], 2), "costs_paid": _r(rec["costs_paid"], 2),
           "cumulative_return_pct": _r((vals[-1] / vals[0] - 1) * 100, 3),
           "equity_curve": [{"t": d, "value": _r(v, 2)} for d, v in zip(dates, vals)],
           "monthly_returns": [{"month": k, "return_pct": _r((v - 1) * 100, 3)} for k, v in sorted(monthly.items())],
           "drawdown": drawdown_stats(r, dates)}
    if tot["available"] and tot["equity"] is not None:
        out["total_pnl_now"] = _r(tot["equity"] - rec["start_cash"], 2)
        out["unrealized_pnl_now"] = tot["unrealized_pnl"]
        out["return_since_start_now_pct"] = _r((tot["equity"] / rec["start_cash"] - 1) * 100, 3) if rec["start_cash"] > 0 else None
    out["risk"] = risk_stats(r, rf) if len(r) >= MIN_OBS else {"available": False, "reason": f"{len(r)} daily returns; "
                                                                f"at least {MIN_OBS} are needed for volatility and Sharpe."}
    out["_r"], out["_dates"] = r, dates
    return out


# --------------------------------------------------------------------------------------------------------- assembly
def parse_params(args) -> dict:
    allowed = {"benchmark", "rf"}
    extra = set(args) - allowed
    if extra:
        raise AnalyticsError(f"Unknown parameter: {sorted(extra)[0][:24]}.")
    bench = (args.get("benchmark") or "auto").strip()
    presets = {s for s, _ in chart_data.BENCHMARKS}
    if bench not in presets and bench not in ("auto", "none"):
        raise AnalyticsError("benchmark must be auto, none or one of: " + ", ".join(sorted(presets)) + ".")
    raw = args.get("rf")
    rf = config.PORTFOLIO_RISK_FREE_RATE_ANNUAL_PCT
    if raw not in (None, ""):
        try:
            rf = float(raw)
        except ValueError:
            raise AnalyticsError("rf must be a number (annual %, e.g. 6.5).") from None
    if not math.isfinite(rf) or not 0 <= rf <= 20:
        raise AnalyticsError("rf must be between 0 and 20 (annual %).")
    return {"benchmark": bench, "rf": rf}


def build(params: dict, *, svc=None, now: Optional[datetime] = None) -> dict:
    svc = svc or market_data.get_service()
    now = now or _now()
    t0 = time.monotonic()
    state, problem = read_paper_state()
    base = {"kind": "PAPER (simulated) portfolio", "generated_at": now.replace(microsecond=0).isoformat(),
            "read_only": True, "rf_annual_pct": params["rf"], "trading_days_per_year": TRADING_DAYS, "min_observations": MIN_OBS,
            "disclaimer": "Descriptive analytics of a simulated portfolio. Not investment advice and not a forecast."}
    if state is None:
        return {**base, "available": False, "reason": problem}
    snap = holdings_snapshot(state, svc)
    rows = snap["rows"]
    tot = totals(state, rows, snap["not_analysed"])
    alloc = allocation(rows, tot)
    from trading.trade_log import read_all_trades
    try:
        trades = read_all_trades()
        rec = reconcile(state, trades)
    except (OSError, ValueError):
        rec = {"status": "log_unavailable", "reason": "The trade log could not be read."}
    markets = sorted({r["market"] for r in rows if r["market"]})
    bench = params["benchmark"]
    if bench == "auto":
        bench = BENCH_BY_MARKET.get(markets[0]) if len(markets) == 1 else None
    bench_label = dict(chart_data.BENCHMARKS).get(bench) if bench and bench != "none" else None
    # Histories are downloaded only when something can use them: the hypothetical risk needs every holding priced in one
    # currency; actual performance needs a reconciled trade log. Otherwise nothing is downloaded.
    syms = [r["symbol"] for r in rows] if (rows and tot["available"]) else []
    if rec["status"] == "reconciled":
        seen = set(syms)
        for t in sorted({f["ticker"] for f in rec["fills"]}):
            if t not in seen and len(syms) < MAX_HOLDINGS:
                seen.add(t)
                syms.append(t)
    fetch = syms + ([bench] if bench_label and syms else [])
    hist, problems, io = load_histories(fetch, svc, now) if fetch else ({}, {}, {"downloads": 0, "cache_hits": 0})
    risk = hypothetical_risk(rows, tot, hist, problems, params["rf"])
    if not bench_label:
        bench_out = {"available": False, "reason": "Choose a benchmark: the holdings trade in more than one market." if
                     params["benchmark"] == "auto" and len(markets) > 1 else ("No benchmark selected." if params["benchmark"] == "none"
                     else "No holdings to compare.")}
    elif risk.get("available"):
        bench_out = benchmark_compare(risk["_rp"], risk["_dates"], bench, hist.get(bench), bench_label)
    else:
        bench_out = {"available": False, "reason": "Needs the portfolio risk series first: " + risk["reason"]}
    perf = actual_performance(rec, hist, tot, params["rf"])
    if perf.get("available") and bench_label and hist.get(bench):
        perf["benchmark"] = benchmark_compare(perf["_r"], perf["_dates"], bench, hist.get(bench), bench_label)
    for d in (risk, perf):
        for k in [k for k in d if k.startswith("_")]:
            d.pop(k)
    data_bars = sorted({hist[s][-1]["t"] for s in hist}) if hist else []
    return {**base, "available": True, "holdings": rows, "not_analysed": snap["not_analysed"], "totals": tot,
            "allocation": alloc, "risk": risk, "benchmark": bench_out, "benchmark_choice": params["benchmark"],
            "benchmark_used": bench if bench_label else None, "performance": perf,
            "data": {"history_provider": "yahoo", "timeframe": "1d", "lookback": screener.LOOKBACK,
                     "bar_basis": "completed daily bars (a bar still trading is excluded)", "freshness": "historical",
                     "latest_bars": data_bars[-1:] if data_bars else [], "history_problems": problems,
                     "downloads": io["downloads"], "cache_hits": io["cache_hits"]},
            "duration_ms": round((time.monotonic() - t0) * 1000, 1)}


def get_analytics(params: dict, *, svc=None, now: Optional[datetime] = None) -> dict:
    """build() with a short cache and request de-duplication: identical requests within CACHE_TTL_SECONDS (same
    portfolio and trade-log fingerprint, benchmark, rf and day) share one computation."""
    now = now or _now()
    key = json.dumps([_fingerprint(), params["benchmark"], params["rf"], now.date().isoformat()])
    while True:
        with _cache_lock:
            hit = _CACHE.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_TTL_SECONDS:
                return {**hit[1], "from_cache": True}
            ev = _inflight.get(key)
            if ev is None:
                ev = _inflight[key] = threading.Event()
                leader = True
            else:
                leader = False
        if not leader:
            ev.wait(120)
            continue
        try:
            out = build(params, svc=svc, now=now)
            with _cache_lock:
                _CACHE[key] = (time.monotonic(), out)
                while len(_CACHE) > 16:
                    _CACHE.popitem(last=False)
            return {**out, "from_cache": False}
        finally:
            with _cache_lock:
                _inflight.pop(key, None)
            ev.set()
