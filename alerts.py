"""
alerts.py -- read-only watchlist condition alerts on COMPLETED daily bars (Sprint 4).

An alert is (symbol, condition, frequency). Nothing here can place, modify or read orders, portfolios or broker state;
"triggered" only records an entry in the alert history and shows it in the UI.

Evaluation (no background loop)
  * Alerts are evaluated only when asked: POST /api/v2/alerts/evaluate (the Alerts page asks when the last run is more
    than 15 minutes old, or when you press Evaluate now). An operator may call the same endpoint from an external
    scheduler. Runs are jobs on the screener's single worker (one run or scan at a time), deduplicated, rate limited
    and refused when the previous full run finished less than ALERTS_MIN_EVAL_INTERVAL_SECONDS ago.
  * Data: screener.load_completed_bars -- the same daily cache, download budget (ALERTS_MAX_FETCHES per run),
    process-wide download limit, rate-limit stop and still-forming-bar exclusion as the screener. One download per
    symbol, shared by all of that symbol's alerts.
  * Each NEW completed bar since the alert's last evaluated bar is checked in order (at most CATCH_UP_BARS, so a gap of
    a few days between runs does not miss a cross). The first run for an alert checks only the newest completed bar.

Trigger policy (no spam)
  * At most one trigger per alert per completed bar (`last_triggered_bar`), so re-running on the same bar never
    re-triggers.
  * Level conditions (price/RSI above or below, volume vs average) are edge-triggered: after a trigger they re-arm only
    when the condition is FALSE on a later completed bar. Crossing / breakout conditions are events on a single bar.
  * frequency "once": the first trigger moves the alert to `triggered`; it is not evaluated again until re-armed.
    frequency "repeat": it stays active and can trigger again under the rules above.

Status: paused (disabled) > expired (past expires_at) > invalid (condition no longer valid, or the provider rejects the
symbol) > triggered > insufficient_data (last evaluation had too little data) > active.
"""
from __future__ import annotations

import hashlib
import math
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np

import config
import forecast_service
import indicators
import json_store
import market_data
import screener
import watchlists

VERSION = 1
NOTE_MAX = 200
CATCH_UP_BARS = 10
_ID_RE = re.compile(r"^al_[a-z0-9]{1,24}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FREQUENCIES = ("once", "repeat")
_now = lambda: datetime.now(timezone.utc)          # replaced by tests

AlertError = json_store.StoreError

# type -> (kind, {param: (bounds or choices)}, label template). Bounds mirror the screener/chart limits.
_PRICE = (0.0, 1e7)
CONDITIONS: Dict[str, dict] = {
    "price_above": {"kind": "level", "params": {"threshold": _PRICE}, "label": "Close above {threshold:g}"},
    "price_below": {"kind": "level", "params": {"threshold": _PRICE}, "label": "Close below {threshold:g}"},
    "price_cross_above": {"kind": "event", "params": {"threshold": _PRICE}, "label": "Close crosses above {threshold:g}"},
    "price_cross_below": {"kind": "event", "params": {"threshold": _PRICE}, "label": "Close crosses below {threshold:g}"},
    "rsi_above": {"kind": "level", "params": {"period": (2, 100), "threshold": (0.0, 100.0)}, "label": "RSI {period} above {threshold:g}"},
    "rsi_below": {"kind": "level", "params": {"period": (2, 100), "threshold": (0.0, 100.0)}, "label": "RSI {period} below {threshold:g}"},
    "sma_cross": {"kind": "event", "params": {"fast": (2, 200), "slow": (2, 200), "direction": ("up", "down")},
                  "label": "SMA {fast} crosses {direction_word} SMA {slow}"},
    "ema_cross": {"kind": "event", "params": {"fast": (2, 200), "slow": (2, 200), "direction": ("up", "down")},
                  "label": "EMA {fast} crosses {direction_word} EMA {slow}"},
    "price_cross_sma": {"kind": "event", "params": {"period": (2, 200), "direction": ("up", "down")},
                        "label": "Close crosses {direction_word} SMA {period}"},
    "price_cross_ema": {"kind": "event", "params": {"period": (2, 200), "direction": ("up", "down")},
                        "label": "Close crosses {direction_word} EMA {period}"},
    "bb_breakout": {"kind": "event", "params": {"period": (5, 100), "k": (0.5, 4.0), "side": ("upper", "lower")},
                    "label": "Close breaks {side_word} Bollinger({period}, {k:g})"},
    "volume_vs_avg": {"kind": "level", "params": {"period": (5, 100), "multiple": (0.1, 100.0)},
                      "label": "Volume ≥ {multiple:g}× its {period}-bar average"},
}
_INT_PARAMS = {"period", "fast", "slow"}


def catalog() -> dict:
    return {"conditions": {k: {"kind": v["kind"], "params": {p: list(b) for p, b in v["params"].items()}}
                           for k, v in CONDITIONS.items()},
            "frequencies": list(FREQUENCIES), "timeframe": "1d", "bar_basis": "completed daily bars",
            "catch_up_bars": CATCH_UP_BARS}


def describe(cond: dict) -> str:
    spec = CONDITIONS[cond["type"]]
    words = {"direction_word": {"up": "above", "down": "below"}.get(cond.get("direction"), ""),
             "side_word": {"upper": "above the upper", "lower": "below the lower"}.get(cond.get("side"), "")}
    return spec["label"].format(**cond, **words)


# --------------------------------------------------------------------------------------------- validation
def normalize_condition(cond) -> dict:
    if not isinstance(cond, dict):
        raise AlertError("condition must be an object.", "invalid_condition")
    ctype = cond.get("type")
    if ctype not in CONDITIONS:
        raise AlertError(f"condition.type must be one of: {', '.join(CONDITIONS)}.", "invalid_condition")
    spec = CONDITIONS[ctype]["params"]
    extra = set(cond) - set(spec) - {"type"}
    if extra:
        raise AlertError(f"Unknown condition field for {ctype}: {sorted(extra)[0][:24]}.", "invalid_condition")
    out = {"type": ctype}
    for p, b in spec.items():
        v = cond.get(p)
        if isinstance(b[0], str):
            if v not in b:
                raise AlertError(f"{p} must be one of: {', '.join(b)}.", "invalid_condition")
            out[p] = v
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise AlertError(f"{p} must be a number.", "invalid_condition")
        if p in _INT_PARAMS:
            if isinstance(v, float) and not v.is_integer():
                raise AlertError(f"{p} must be a whole number.", "invalid_condition")
            v = int(v)
        else:
            v = float(v)
        lo, hi = b
        if v < lo or v > hi or (p == "threshold" and ctype.startswith("price") and v <= 0):
            raise AlertError(f"{p} must be between {lo:g} and {hi:g}" + (" and above 0." if p == "threshold" and ctype.startswith("price") else "."),
                             "invalid_condition")
        out[p] = v
    if "fast" in out and out["fast"] >= out["slow"]:
        raise AlertError("The fast period must be shorter than the slow period.", "invalid_condition")
    return out


def _expiry(v) -> Optional[str]:
    if v in (None, ""):
        return None
    if not isinstance(v, str) or not _DATE_RE.match(v):
        raise AlertError("expires_at must be a date like 2026-12-31.", "invalid_input")
    try:
        d = date.fromisoformat(v)
    except ValueError:
        raise AlertError("expires_at is not a valid calendar date.", "invalid_input") from None
    today = _now().date()
    if d < today:
        raise AlertError("expires_at cannot be in the past.", "invalid_input")
    if (d - today).days > 366:
        raise AlertError("expires_at must be within one year.", "invalid_input")
    return v


def _note(v) -> str:
    if v is None:
        return ""
    if not isinstance(v, str):
        raise AlertError("note must be text.", "invalid_input")
    v = " ".join(v.split())
    if len(v) > NOTE_MAX:
        raise AlertError(f"Notes are at most {NOTE_MAX} characters.", "invalid_input")
    if any(ord(ch) < 32 for ch in v):
        raise AlertError("Notes cannot contain control characters.", "invalid_input")
    return v


def _frequency(v) -> str:
    v = "once" if v is None else v
    if v not in FREQUENCIES:
        raise AlertError("frequency must be 'once' or 'repeat'.", "invalid_input")
    return v


# --------------------------------------------------------------------------------------------- condition maths
def series_for(cond: dict, bars: List[dict]) -> dict:
    """Indicator arrays needed by `cond`, computed once over all bars (each value uses bars up to its own index)."""
    c = np.array([b["c"] for b in bars], float)
    t = cond["type"]
    s = {"c": c}
    if t.startswith("rsi"):
        s["rsi"] = indicators.rsi(c, cond["period"])
    elif t == "sma_cross":
        s["fast"], s["slow"] = indicators.sma_strict(c, cond["fast"]), indicators.sma_strict(c, cond["slow"])
    elif t == "ema_cross":
        s["fast"], s["slow"] = indicators.ema_seeded(c, cond["fast"]), indicators.ema_seeded(c, cond["slow"])
    elif t == "price_cross_sma":
        s["ma"] = indicators.sma_strict(c, cond["period"])
    elif t == "price_cross_ema":
        s["ma"] = indicators.ema_seeded(c, cond["period"])
    elif t == "bb_breakout":
        lo, mid, up = indicators.bollinger(c, cond["period"], cond["k"])
        s["band"] = up if cond["side"] == "upper" else lo
    elif t == "volume_vs_avg":
        s["v"] = np.array([np.nan if b.get("v") is None else b["v"] for b in bars], float)
    return s


def _fin(*xs) -> bool:
    return all(x is not None and np.isfinite(x) for x in xs)


def check_at(cond: dict, s: dict, i: int) -> Tuple[Optional[bool], dict]:
    """(state, values) of `cond` at bar index i. state None = not computable (insufficient history / missing data)."""
    t, c = cond["type"], s["c"]
    if i < 0 or i >= len(c):
        return None, {}
    if t in ("price_above", "price_below"):
        T = cond["threshold"]
        return bool(c[i] > T if t == "price_above" else c[i] < T), {"close": float(c[i]), "threshold": T}
    if t in ("price_cross_above", "price_cross_below"):
        if i < 1:
            return None, {"close": float(c[i])}
        T, p, q = cond["threshold"], c[i - 1], c[i]
        hit = (p <= T < q) if t == "price_cross_above" else (p >= T > q)
        return bool(hit), {"close": float(q), "prev_close": float(p), "threshold": T}
    if t in ("rsi_above", "rsi_below"):
        r = s["rsi"][i]
        if not _fin(r):
            return None, {}
        return bool(r > cond["threshold"] if t == "rsi_above" else r < cond["threshold"]), {"rsi": float(r), "threshold": cond["threshold"]}
    if t in ("sma_cross", "ema_cross"):
        if i < 1:
            return None, {}
        f0, s0, f1, s1 = s["fast"][i - 1], s["slow"][i - 1], s["fast"][i], s["slow"][i]
        if not _fin(f0, s0, f1, s1):
            return None, {}
        hit = (f0 <= s0 and f1 > s1) if cond["direction"] == "up" else (f0 >= s0 and f1 < s1)
        return bool(hit), {"fast": float(f1), "slow": float(s1)}
    if t in ("price_cross_sma", "price_cross_ema"):
        if i < 1:
            return None, {}
        m0, m1, p, q = s["ma"][i - 1], s["ma"][i], c[i - 1], c[i]
        if not _fin(m0, m1):
            return None, {}
        hit = (p <= m0 and q > m1) if cond["direction"] == "up" else (p >= m0 and q < m1)
        return bool(hit), {"close": float(q), "average": float(m1)}
    if t == "bb_breakout":
        if i < 1:
            return None, {}
        b0, b1, p, q = s["band"][i - 1], s["band"][i], c[i - 1], c[i]
        if not _fin(b0, b1):
            return None, {}
        hit = (p <= b0 and q > b1) if cond["side"] == "upper" else (p >= b0 and q < b1)
        return bool(hit), {"close": float(q), "band": float(b1)}
    if t == "volume_vs_avg":
        n, v = cond["period"], s["v"]
        if i < n:
            return None, {}
        prior, cur = v[i - n:i], v[i]
        if not np.all(np.isfinite(prior)) or not np.isfinite(cur):
            return None, {}
        avg = float(prior.mean())
        if avg <= 0:
            return None, {"volume": float(cur)}
        return bool(cur >= cond["multiple"] * avg), {"volume": float(cur), "average_volume": avg,
                                                     "ratio": float(cur / avg)}
    return None, {}


def step(alert: dict, bars: List[dict]) -> Tuple[dict, List[dict]]:
    """Apply the trigger policy to the completed bars not yet evaluated for `alert`. Pure: returns (field updates,
    triggers). `bars` must already exclude the still-forming bar."""
    cond, kind = alert["condition"], CONDITIONS[alert["condition"]["type"]]["kind"]
    s = series_for(cond, bars)
    last = alert.get("last_data_bar")
    if last:
        todo = [i for i, b in enumerate(bars) if b["t"] > last][-CATCH_UP_BARS:]
    else:
        todo = [len(bars) - 1]
    if not todo:                       # no completed bar since the last evaluation: nothing changes (no re-trigger)
        return {}, []
    upd = {"armed": alert.get("armed", True), "fired": alert.get("fired", False)}
    triggers = []
    state = values = None
    for i in todo:
        bar = bars[i]["t"]
        state, values = check_at(cond, s, i)
        if state is None:
            continue
        if kind == "level" and not state:
            upd["armed"] = True
        if not state:
            continue
        if bar == alert.get("last_triggered_bar") or upd["fired"]:
            continue
        if kind == "level" and not upd["armed"]:
            continue
        triggers.append({"bar": bar, "values": values})
        upd["armed"] = False if kind == "level" else upd["armed"]
        if alert["frequency"] == "once":
            upd["fired"] = True
            break
    upd["last_data_bar"] = bars[todo[-1]]["t"] if not triggers or alert["frequency"] != "once" else triggers[-1]["bar"]
    upd["last_state"] = None if state is None else bool(state)
    upd["last_values"] = values or {}
    upd["last_result"] = "ok" if state is not None else "insufficient_data"
    upd["last_reason"] = None if state is not None else f"Not enough history ({len(bars)} completed bars) for {describe(cond)}."
    if triggers:
        upd["last_triggered_bar"] = triggers[-1]["bar"]
    return upd, triggers


# --------------------------------------------------------------------------------------------- document
_ALERT_KEYS = {"id", "symbol", "condition", "frequency", "note", "enabled", "expires_at", "created_at", "updated_at",
               "revision", "armed", "fired", "last_evaluated_at", "last_data_bar", "last_result", "last_reason",
               "last_state", "last_values", "last_triggered_at", "last_triggered_bar", "trigger_count"}


def _fresh_doc() -> dict:
    return {"version": VERSION, "revision": 0, "alerts": [], "history": [], "last_run": None}


def _validate_doc(doc) -> Optional[str]:
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        return "unexpected document structure or version"
    if set(doc) != {"version", "revision", "alerts", "history", "last_run"}:
        return "unexpected fields"
    rev, items, hist = doc["revision"], doc["alerts"], doc["history"]
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0 or not isinstance(items, list) or not isinstance(hist, list):
        return "missing revision, alerts or history"
    if len(items) > max(config.ALERTS_MAX, 1) * 2 or len(hist) > max(config.ALERTS_HISTORY_MAX, 1) * 2:
        return "too many alerts or history entries"
    ids = set()
    for a in items:
        if not isinstance(a, dict) or set(a) != _ALERT_KEYS:
            return "an alert has unexpected fields"
        if not isinstance(a["id"], str) or not _ID_RE.match(a["id"]) or a["id"] in ids:
            return "invalid or duplicate alert id"
        if not isinstance(a["symbol"], str) or not isinstance(a["condition"], dict) or a["frequency"] not in FREQUENCIES:
            return "invalid alert definition"
        if not isinstance(a["enabled"], bool) or not isinstance(a["revision"], int) or isinstance(a["revision"], bool):
            return "invalid alert state"
        if not isinstance(a["note"], str) or len(a["note"]) > NOTE_MAX * 2:
            return "invalid alert note"
        if a["expires_at"] is not None and (not isinstance(a["expires_at"], str) or not _DATE_RE.match(a["expires_at"])):
            return "invalid alert expiry"
        for k in ("armed", "fired"):
            if not isinstance(a[k], bool):
                return "invalid alert state"
        if not isinstance(a["trigger_count"], int) or isinstance(a["trigger_count"], bool) or not isinstance(a["last_values"], dict):
            return "invalid alert state"
        for k in ("last_data_bar", "last_triggered_bar"):
            if a[k] is not None and (not isinstance(a[k], str) or not _DATE_RE.match(a[k])):
                return "invalid alert bar date"
        ids.add(a["id"])
    for h in hist:
        if not isinstance(h, dict) or not isinstance(h.get("alert_id"), str) or not isinstance(h.get("bar"), str):
            return "invalid history entry"
    if doc["last_run"] is not None and not isinstance(doc["last_run"], dict):
        return "invalid last run"
    return None


_STORE = json_store.JsonDocStore("alerts", lambda: config.ALERTS_PATH, _fresh_doc, _validate_doc,
                                 legacy_path=lambda: config.ALERTS_LEGACY_PATH or None)


def _definition_ok(a: dict) -> Optional[str]:
    """None if the stored symbol and condition are valid under today's rules, else why not."""
    try:
        if watchlists.canonical_symbol(a["symbol"]) != a["symbol"]:
            return "The stored symbol is not in canonical form."
        if normalize_condition(a["condition"]) != a["condition"]:
            return "The stored condition is not valid under the current rules."
    except json_store.StoreError as e:
        return str(e)
    return None


def status_of(a: dict, today: Optional[date] = None) -> str:
    today = today or _now().date()
    if not a["enabled"]:
        return "paused"
    if a["expires_at"]:
        try:
            if date.fromisoformat(a["expires_at"]) < today:
                return "expired"
        except ValueError:
            return "invalid"
    if _definition_ok(a) or a["last_result"] == "invalid_symbol":
        return "invalid"
    if a["fired"] or (a["frequency"] == "repeat" and a["last_triggered_bar"] and a["last_triggered_bar"] == a["last_data_bar"]):
        return "triggered"
    if a["last_result"] in ("insufficient_data", "no_data"):
        return "insufficient_data"
    return "active"


def _public(a: dict) -> dict:
    problem = _definition_ok(a)
    try:
        inst = market_data.resolve_instrument(a["symbol"])
        exch, tz = inst.exchange, inst.timezone
    except market_data.InvalidSymbol:
        exch = tz = None
    try:
        desc = describe(a["condition"]) if not problem else "Invalid condition"
    except (KeyError, ValueError, TypeError):
        desc = "Invalid condition"
    out = {k: a[k] for k in sorted(_ALERT_KEYS - {"armed", "last_state"})}
    out.update(status=status_of(a), description=desc, kind=CONDITIONS.get(a["condition"].get("type"), {}).get("kind"),
               exchange=exch, timezone=tz, problem=problem)
    return out


def limits() -> dict:
    return {"max_alerts": config.ALERTS_MAX, "max_per_symbol": config.ALERTS_MAX_PER_SYMBOL, "note_max_length": NOTE_MAX,
            "max_fetches_per_run": config.ALERTS_MAX_FETCHES, "history_max": config.ALERTS_HISTORY_MAX,
            "min_eval_interval_seconds": config.ALERTS_MIN_EVAL_INTERVAL_SECONDS}


def _find(doc, aid) -> dict:
    if isinstance(aid, str) and _ID_RE.match(aid):
        for a in doc["alerts"]:
            if a["id"] == aid:
                return a
    raise json_store.NotFound("Unknown alert.")


def _check_rev(a, expected):
    if expected is not None and expected != a["revision"]:
        raise json_store.Conflict("This alert was changed elsewhere (another tab, or an evaluation just finished). "
                                  "Reload and try again.", "stale_revision")


def _dupe(doc, sym, cond, skip=None):
    for a in doc["alerts"]:
        if a["id"] != skip and a["symbol"] == sym and a["condition"] == cond:
            raise json_store.Conflict(f"An alert for {sym} with the same condition already exists.", "duplicate_alert")


def _reset_eval(a: dict):
    a.update(armed=True, fired=False, last_evaluated_at=None, last_data_bar=None, last_result=None, last_reason=None,
             last_state=None, last_values={}, last_triggered_bar=None)


# --------------------------------------------------------------------------------------------- operations
def list_all(history_limit: int = 100) -> dict:
    doc = _STORE.load()
    hist = doc["history"][-max(0, min(history_limit, config.ALERTS_HISTORY_MAX)):] if history_limit else []
    return {"alerts": [_public(a) for a in doc["alerts"]], "history": list(reversed(hist)), "last_run": doc["last_run"],
            "revision": doc["revision"], "limits": limits(), "catalog": catalog(), "durability": json_store.durability()}


def get(aid) -> dict:
    return _public(_find(_STORE.load(), aid))


def create(symbol, condition, frequency=None, note=None, expires_at=None, enabled=True) -> dict:
    sym, cond = watchlists.canonical_symbol(symbol), normalize_condition(condition)
    freq, note, exp = _frequency(frequency), _note(note), _expiry(expires_at)
    if not isinstance(enabled, bool):
        raise AlertError("enabled must be true or false.", "invalid_input")

    def op(doc):
        if len(doc["alerts"]) >= config.ALERTS_MAX:
            raise AlertError(f"At most {config.ALERTS_MAX} alerts.", "limit_reached")
        if sum(1 for a in doc["alerts"] if a["symbol"] == sym) >= config.ALERTS_MAX_PER_SYMBOL:
            raise AlertError(f"At most {config.ALERTS_MAX_PER_SYMBOL} alerts per symbol.", "limit_reached")
        _dupe(doc, sym, cond)
        ids = {a["id"] for a in doc["alerts"]}
        aid = "al_" + secrets.token_hex(5)
        while aid in ids:
            aid = "al_" + secrets.token_hex(5)
        now = json_store.now_iso()
        a = {"id": aid, "symbol": sym, "condition": cond, "frequency": freq, "note": note, "enabled": enabled,
             "expires_at": exp, "created_at": now, "updated_at": now, "revision": 0, "last_triggered_at": None,
             "trigger_count": 0}
        _reset_eval(a)
        doc["alerts"].append(a)
        return a
    a, _ = _STORE.mutate(op)
    return _public(a)


_UPDATABLE = {"condition", "frequency", "note", "enabled", "expires_at"}


def update(aid, changes: dict, revision=None) -> dict:
    """Edit. A new condition (or symbol-independent frequency change) resets the evaluation state; enable/disable and
    notes do not."""
    if not isinstance(changes, dict) or not changes or set(changes) - _UPDATABLE:
        raise AlertError("Send at least one of: condition, frequency, note, enabled, expires_at.", "invalid_input")
    norm = {}
    if "condition" in changes:
        norm["condition"] = normalize_condition(changes["condition"])
    if "frequency" in changes:
        norm["frequency"] = _frequency(changes["frequency"])
    if "note" in changes:
        norm["note"] = _note(changes["note"])
    if "expires_at" in changes:
        norm["expires_at"] = _expiry(changes["expires_at"])
    if "enabled" in changes:
        if not isinstance(changes["enabled"], bool):
            raise AlertError("enabled must be true or false.", "invalid_input")
        norm["enabled"] = changes["enabled"]
    revision = json_store.revision_arg(revision)

    def op(doc):
        a = _find(doc, aid)
        _check_rev(a, revision)
        if "condition" in norm and norm["condition"] != a["condition"]:
            _dupe(doc, a["symbol"], norm["condition"], skip=aid)
            a["condition"] = norm["condition"]
            _reset_eval(a)
        if "frequency" in norm and norm["frequency"] != a["frequency"]:
            a["frequency"] = norm["frequency"]
            a["fired"] = False
        for k in ("note", "expires_at", "enabled"):
            if k in norm:
                a[k] = norm[k]
        a["revision"] += 1
        a["updated_at"] = json_store.now_iso()
        return a
    a, _ = _STORE.mutate(op)
    return _public(a)


def rearm(aid, revision=None) -> dict:
    revision = json_store.revision_arg(revision)

    def op(doc):
        a = _find(doc, aid)
        _check_rev(a, revision)
        a["fired"], a["armed"] = False, True
        a["revision"] += 1
        a["updated_at"] = json_store.now_iso()
        return a
    a, _ = _STORE.mutate(op)
    return _public(a)


def delete(aid, revision=None) -> dict:
    """Removes the alert definition. Its past triggers stay in the history (with symbol and description)."""
    revision = json_store.revision_arg(revision)

    def op(doc):
        a = _find(doc, aid)
        _check_rev(a, revision)
        doc["alerts"] = [x for x in doc["alerts"] if x["id"] != aid]
        return {"deleted": aid}
    out, _ = _STORE.mutate(op)
    return out


def clear_history() -> dict:
    def op(doc):
        n = len(doc["history"])
        doc["history"] = []
        return {"cleared": n}
    out, _ = _STORE.mutate(op)
    return out


def recover() -> dict:
    doc, restored, aside = _STORE.recover()
    return {"alerts": [_public(a) for a in doc["alerts"]], "recovered_from": restored, "preserved_as": aside}


# --------------------------------------------------------------------------------------------- evaluation
def run_evaluation(ids: Optional[List[str]] = None, *, svc=None, job: Optional[dict] = None,
                   now: Optional[datetime] = None) -> dict:
    """Evaluate enabled, unexpired, valid, not-yet-fired alerts (optionally only `ids`). Bounded like a scan. Results
    are applied only to alerts that were not edited while the run was in progress (revision check)."""
    svc = svc or market_data.get_service()
    now = now or _now()
    t0 = time.monotonic()
    snap = _STORE.load()
    wanted = set(ids) if ids else None
    todo = [a for a in snap["alerts"] if (wanted is None or a["id"] in wanted) and status_of(a, now.date())
            not in ("paused", "expired", "invalid") and not a["fired"]]
    by_sym: Dict[str, List[dict]] = {}
    for a in todo:
        by_sym.setdefault(a["symbol"], []).append(a)
    syms = list(by_sym)
    budget = screener.FetchBudget(config.ALERTS_MAX_FETCHES, "evaluation", "Evaluate again")
    deadline = t0 + config.SCREENER_SCAN_DEADLINE_SECONDS
    lock = threading.Lock()
    results: Dict[str, Tuple[dict, List[dict], str]] = {}     # alert id -> (updates, triggers, symbol status)
    state = {"done": 0, "cancelled": False}

    def cancelled() -> bool:
        if job is None:
            return False
        with forecast_service._lock:
            return bool(job.get("cancel"))

    def progress():
        if job is not None:
            with forecast_service._lock:
                job["progress"] = {"total": len(syms), "done": state["done"], "provider_requests": budget.fetches,
                                   "cache_hits": budget.cache_hits, "alerts": len(todo)}

    def one(sym: str):
        if cancelled():
            with lock:
                state["cancelled"] = True
            got = {"status": "skipped", "reason": "Evaluation cancelled before this symbol.", "extra": {}}
        else:
            got = screener.load_completed_bars(svc, sym, budget, as_of=None, now=now, deadline=deadline)
        for a in by_sym[sym]:
            if got["status"] == "ok":
                upd, trig = step(a, got["bars"])
                upd["data_retrieved_ts"] = got["extra"].get("retrieved_ts")
                results[a["id"]] = (upd, trig, "ok")
            else:
                st = got["status"]
                upd = {"last_result": "no_data" if st == "insufficient_data" else st, "last_reason": got["reason"]}
                results[a["id"]] = (upd, [], st)
        with lock:
            state["done"] += 1
        progress()

    progress()
    with ThreadPoolExecutor(max_workers=config.SCREENER_CONCURRENCY, thread_name_prefix="alerts-sym") as ex:
        list(ex.map(one, syms))

    stamp = now.replace(microsecond=0).isoformat()
    snap_rev = {a["id"]: a["revision"] for a in todo}
    summary = {"triggered": 0, "evaluated": 0, "insufficient_data": 0, "skipped": 0, "errors": 0, "changed_meanwhile": 0}

    def apply(doc):
        by_id = {a["id"]: a for a in doc["alerts"]}
        for aid, (upd, trig, st) in results.items():
            a = by_id.get(aid)
            if a is None or a["revision"] != snap_rev[aid]:
                summary["changed_meanwhile"] += 1          # edited or deleted during the run: result discarded
                continue
            if st == "skipped":
                summary["skipped"] += 1
                a["last_reason"] = upd["last_reason"]      # keep its previous result; just say why it was not checked
                continue
            upd = dict(upd)
            upd.pop("data_retrieved_ts", None)
            a.update(upd)
            a["last_evaluated_at"] = stamp
            if st != "ok":
                summary["errors"] += 1
                continue
            summary["evaluated"] += 1
            if upd.get("last_result") == "insufficient_data":
                summary["insufficient_data"] += 1
            for t in trig:
                a["trigger_count"] += 1
                a["last_triggered_at"] = stamp
                summary["triggered"] += 1
                doc["history"].append({"id": "ah_" + secrets.token_hex(5), "alert_id": aid, "symbol": a["symbol"],
                                       "description": describe(a["condition"]), "bar": t["bar"], "triggered_at": stamp,
                                       "values": {k: round(v, 6) if isinstance(v, float) else v for k, v in t["values"].items()},
                                       "timezone": market_data.resolve_instrument(a["symbol"]).timezone})
        overflow = len(doc["history"]) - config.ALERTS_HISTORY_MAX
        if overflow > 0:
            del doc["history"][:overflow]
        doc["last_run"] = {"at": stamp, "status": "cancelled" if state["cancelled"] else
                           ("partial" if summary["skipped"] or budget.rate_limited else "complete"),
                           "scope": "selected" if wanted else "all", "alerts": len(todo), "symbols": len(syms),
                           "provider_requests": budget.fetches, "cache_hits": budget.cache_hits,
                           "duration_ms": round((time.monotonic() - t0) * 1000, 1), **summary}
        return doc["last_run"]
    last_run, _ = _STORE.mutate(apply)
    return last_run


_last_full_run = {"at": 0.0}
_eval_lock = threading.Lock()


def submit_evaluation(ids: Optional[List[str]] = None, *, svc=None) -> dict:
    """Queue an evaluation on the screener worker. Identical in-flight requests share a job; a full run requested
    sooner than ALERTS_MIN_EVAL_INTERVAL_SECONDS after the previous one finished is refused (409 evaluated_recently)."""
    if ids is not None:
        if not isinstance(ids, list) or not ids or len(ids) > config.ALERTS_MAX or not all(isinstance(i, str) and _ID_RE.match(i) for i in ids):
            raise AlertError("ids must be a non-empty list of alert ids.", "invalid_input")
        ids = sorted(set(ids))
    else:
        with _eval_lock:
            wait = config.ALERTS_MIN_EVAL_INTERVAL_SECONDS - (time.monotonic() - _last_full_run["at"])
        if _last_full_run["at"] and wait > 0:
            raise json_store.Conflict(f"Alerts were evaluated moments ago; daily bars cannot have changed. Try again in "
                                      f"{max(1, int(wait))}s.", "evaluated_recently")
    key = "alerts|" + (hashlib.sha256(",".join(ids).encode()).hexdigest()[:16] if ids else "all")

    def fn(job):
        out = run_evaluation(ids, svc=svc, job=job)
        if ids is None:
            with _eval_lock:
                _last_full_run["at"] = time.monotonic()
        if out["status"] == "cancelled":
            with forecast_service._lock:
                job["result_key"] = "alerts"
            raise forecast_service.Cancelled()
        return "alerts"
    return forecast_service.submit_task("alerts", key, fn, executor=screener._SCAN_EXEC)
