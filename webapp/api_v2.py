"""
webapp/api_v2.py -- JSON API used by the workstation UI.

Security model
  * GET routes are read-only. They never return a secret (only booleans like "key configured").
  * Every state-changing route (POST) requires the session-bound token in the `X-CSRF-Token` header
    AND, if the browser sent an Origin header, that origin must match this host.
  * Expensive routes are rate limited per client IP (config.WEBAPP_EXPENSIVE_RPM).
  * No route here can place a LIVE order. Paper orders only, priced from a freshly retrieved quote.
  * Provider/upstream error text is always passed through security.redact and truncated.
"""
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from functools import wraps

from flask import Blueprint, current_app, g, jsonify, request, session
from itsdangerous import BadSignature, URLSafeTimedSerializer

import config
import security
import data_loader
import market_data
import indicators
import chart_data
import screener
import screener_presets
import alerts
import watchlists
import workstation_backup
import portfolio_backup
import forecast_service
import news_feed
import research
import provider_verification
import perf
import runtime_telemetry
import logging_utils
from ai_integrations import providers

bp = Blueprint("api_v2", __name__, url_prefix="/api/v2")
_log = logging_utils.get_logger("api_v2")
API_VERSION = "17.0"
MAX_JSON_NESTING_DEPTH = 64
_JSON_STRUCT_OR_QUOTE_RE = re.compile(r'["\[\]{}]')
# A csrf_token sent in a JSON body (fallback when there is no X-CSRF-Token header) is only looked for in bodies up to
# this size. The CSRF check runs before authentication and before rate limiting, so without this cap an anonymous
# client could make every request pay a full depth scan + parse of up to MAX_CONTENT_LENGTH bytes. Larger bodies must
# send the header (the workstation UI always does); otherwise the token is treated as missing (403 csrf).
CSRF_BODY_TOKEN_MAX_BYTES = 16 * 1024


def _exceeds_json_depth(text: str, max_depth: int = MAX_JSON_NESTING_DEPTH) -> bool:
    """Iterative O(N) scan returning True if structural []/{} nesting exceeds max_depth."""
    depth = 0
    pos = 0
    n = len(text)
    while pos < n:
        m = _JSON_STRUCT_OR_QUOTE_RE.search(text, pos)
        if m is None:
            return False
        ch = m.group(0)
        if ch == '"':
            cur = m.end()
            while True:
                q = text.find('"', cur)
                if q == -1:
                    return False
                bs = 0
                k = q - 1
                while k >= cur and text[k] == "\\":
                    bs += 1
                    k -= 1
                if (bs & 1) == 0:
                    pos = q + 1
                    break
                cur = q + 1
        elif ch in ("[", "{"):
            depth += 1
            if depth > max_depth:
                return True
            pos = m.end()
        else:
            if depth > 0:
                depth -= 1
            pos = m.end()
    return False


def safe_parse_json_bytes(raw: bytes, *, max_depth: int = MAX_JSON_NESTING_DEPTH):
    """Parse JSON bytes with iterative depth bounds; raises ValueError on bad, over-deep, or undecodable JSON."""
    if not raw or not raw.strip():
        raise ValueError("Empty JSON body.")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("Request body is not valid UTF-8 JSON.") from exc
    if _exceeds_json_depth(text, max_depth=max_depth):
        raise ValueError(f"JSON nesting depth exceeds maximum of {max_depth}.")
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Request body must be valid JSON.") from exc


def safe_request_json(*, silent: bool = True, max_depth: int = MAX_JSON_NESTING_DEPTH, max_bytes: int = None):
    """Depth-bounded replacement for request.get_json preventing RecursionError 500s.

    With max_bytes, a body larger than that is never decoded or scanned: None when silent, else ValueError."""
    if not request.is_json:
        return None
    if max_bytes is not None and (request.content_length or 0) > max_bytes:
        if silent:
            return None
        raise ValueError("Request body too large.")
    raw = request.get_data()
    if max_bytes is not None and len(raw) > max_bytes:   # chunked bodies carry no Content-Length
        if silent:
            return None
        raise ValueError("Request body too large.")
    if not raw or not raw.strip():
        return None
    try:
        return safe_parse_json_bytes(raw, max_depth=max_depth)
    except ValueError:
        if silent:
            return None
        raise

_hits = defaultdict(deque)
_hits_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="quotes")


@bp.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _err(code, message, status):
    return jsonify({"error": code, "message": security.redact(message)}), status


def csrf_token():
    t = session.get("csrf_token")
    if not t:
        t = secrets.token_hex(32)
        session["csrf_token"] = t
    return t


def state_changing(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        from webapp import app as webapp_app
        if webapp_app._has_valid_api_key():
            return fn(*a, **kw)
        sent = request.headers.get("X-CSRF-Token", "") or request.headers.get("X-CSRFToken", "")
        if not sent:
            body = safe_request_json(silent=True, max_bytes=CSRF_BODY_TOKEN_MAX_BYTES)
            if isinstance(body, dict):
                raw_tok = body.get("csrf_token", "")
                sent = raw_tok if isinstance(raw_tok, str) else ""
            if not sent and request.form:
                sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token")
        if not expected or not sent or not secrets.compare_digest(sent.encode("utf-8", "surrogatepass"), expected.encode()):
            return _err("csrf", "Missing or invalid CSRF token. Reload the page.", 403)
        origin = request.headers.get("Origin")
        if origin and not webapp_app.is_origin_allowed(origin, request.host, webapp_app.site_scheme()):
            return _err("csrf", "Cross-origin request refused.", 403)
        return fn(*a, **kw)
    return wrapper


_last_limiter_prune = 0.0


def prune_rate_limits(now: float = None) -> int:
    """
    Remove expired timestamps from all tracking deques, and delete dictionary keys
    whose deques become empty. Preserves active request history.
    Returns the number of empty entries pruned from _hits.
    """
    now = now if now is not None else time.monotonic()
    with _hits_lock:
        to_delete = []
        for k, deque_obj in list(_hits.items()):
            while deque_obj and now - deque_obj[0] > 60:
                deque_obj.popleft()
            if not deque_obj:
                to_delete.append(k)
        for k in to_delete:
            _hits.pop(k, None)
        return len(to_delete)


def check_rate(bucket: str, limit: int = None, who: str = None):
    """Sliding 60 s window per (`who` or client IP, bucket). Returns a 429 response, or None if allowed.
    `limit` overrides config.WEBAPP_EXPENSIVE_RPM for cheap-but-writing routes (watchlist edits)."""
    global _last_limiter_prune
    ip, now = who or request.remote_addr or "?", time.monotonic()
    with _hits_lock:
        # Opportunistic eviction: prune empty keys if table grows (>100) or 30s elapsed
        if now - _last_limiter_prune > 30.0 or len(_hits) > 100:
            _last_limiter_prune = now
            to_delete = []
            for k, deque_obj in list(_hits.items()):
                while deque_obj and now - deque_obj[0] > 60:
                    deque_obj.popleft()
                if not deque_obj and k != (ip, bucket):
                    to_delete.append(k)
            for k in to_delete:
                _hits.pop(k, None)

        q = _hits[(ip, bucket)]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= (config.WEBAPP_EXPENSIVE_RPM if limit is None else limit):
            retry = max(1, int(60 - (now - q[0])))
            r = jsonify({"error": "rate_limited", "message": f"Too many requests. Retry in {retry}s."})
            r.status_code, r.headers["Retry-After"] = 429, str(retry)
            return r
        q.append(now)
    return None


# Behind Vercel every visitor can reach the server from the same address, so a stranger's wrong passwords would use up the
# owner's sign-in limit. A browser that has signed in before holds a signed cookie and gets a limit of its own.
_DEVICE_COOKIE, _DEVICE_MAX_AGE = "known_device", 180 * 86400


def _known_device() -> str | None:
    try:
        return "device:" + _device_signer().loads(request.cookies.get(_DEVICE_COOKIE, ""), max_age=_DEVICE_MAX_AGE)
    except BadSignature:
        return None


def _device_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="known-device")


def check_login_rate():
    return check_rate("auth:login", who=_known_device())


def remember_device(response):
    """Call only after a correct password."""
    response.set_cookie(_DEVICE_COOKIE, _device_signer().dumps(secrets.token_urlsafe(16)), max_age=_DEVICE_MAX_AGE,
                        httponly=True, samesite="Lax", secure=current_app.config["SESSION_COOKIE_SECURE"])
    return response


def rate_limited(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        return check_rate(fn.__name__) or fn(*a, **kw)
    return wrapper


def _symbol(body: dict = None):
    if "symbol" in request.args and (request.args.get("symbol") or "").strip():
        raw = request.args.get("symbol", "")
    elif body is not None:
        raw = _opt_str(body, "symbol", "")
    elif request.method in ("GET", "HEAD") and not request.content_length:
        raw = ""
    else:
        raw = _opt_str(_json_body(), "symbol", "")
    s = raw.strip()
    try:
        return s, market_data.resolve_instrument(s)
    except market_data.InvalidSymbol as e:
        raise _Bad(str(e))


class _Bad(Exception):
    pass


@bp.errorhandler(_Bad)
def _bad(e):
    return _err("invalid_input", str(e), 400)


@bp.errorhandler(ValueError)
def _val(e):
    return _err("invalid_input", str(e), 400)


@bp.errorhandler(OverflowError)
def _overflow(e):
    return _err("invalid_input", "A number in the request is too large.", 400)


@bp.errorhandler(Exception)
def _unexpected(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return _err(e.name.lower().replace(" ", "_"), e.description or e.name, e.code)
    _log.exception("api_v2 error request_id=%s", g.get("request_id"))                 # project logger: redaction filter covers the traceback
    return _err("internal_error", "Unexpected server error. See server logs.", 500)


# ---------------------------------------------------------------- meta / health
@bp.get("/meta")
def meta():
    live_ok = bool(config.ENABLE_LIVE_TRADING)
    fc_ok = config.is_forecasting_enabled()
    ai_cfg = sum(1 for p in providers.get_registry().statuses() if p.get("state") != "missing_key")
    news_cfg = len(news_feed.configured_feeds())
    return jsonify({"api_version": API_VERSION, "csrf_token": csrf_token(),
                    "trading": {"default_mode": "paper", "live_trading_enabled_in_env": live_ok,
                                "live_orders_via_this_api": False},
                    "limits": {"freshness_live_max_age_seconds": config.LIVE_MAX_AGE_SECONDS,
                               "quote_ttl_seconds": config.QUOTE_TTL_SECONDS},
                    "forecasting": {"enabled": fc_ok, "local_only_in_production": True,
                                    "reason": None if fc_ok else config.FORECASTING_DISABLED_MESSAGE},
                    "features": {"ai_configured_count": ai_cfg, "news_feeds_configured": news_cfg,
                                 "broker_feeds_allowed": config.is_broker_market_data_allowed(),
                                 "cosmic_enabled": config.is_cosmic_enabled()},
                    "server_time_utc": market_data.datetime.now(market_data.timezone.utc).isoformat()})


def _safe_runtime_snapshot() -> dict:
    try:
        return runtime_telemetry.get_runtime_snapshot()
    except Exception:
        return {
            "kind": "process_point_in_time_snapshot",
            "read_only": True,
            "scope": "responding_process_only",
            "memory_rss_mb": None,
            "memory_available": False,
            "memory_source": "unavailable",
            "process_uptime_seconds": None,
            "limitations": runtime_telemetry._LIMITATIONS,
        }


@bp.get("/health")
def health():
    import checkpoints
    ai = providers.get_registry().statuses()
    jobs = forecast_service.recent_jobs(10)
    return jsonify({"market_data": market_data.get_service().health(), "ai": ai, "performance": perf.snapshot(),
                    "runtime": _safe_runtime_snapshot(),
                    "jobs": [{k: v for k, v in j.items() if not k.startswith("_")} for j in jobs],
                    "checkpoints": checkpoints.list_checkpoints(),
                    "forecast_cache_entries": len(forecast_service._RESULTS),
                    "news_feeds_configured": len(news_feed.configured_feeds()),
                    "verification": {**provider_verification.load(),
                                     "note": "Written only by `python scripts/verify_providers.py` on the machine that ran it. "
                                             "If empty, NOTHING has been verified against a real provider."}})


# ---------------------------------------------------------------- market data
@bp.get("/quote")
def quote():
    raw, _ = _symbol()
    force = request.args.get("force") == "1"
    return jsonify(market_data.get_service().get_quote(raw, force=force).to_dict())


@bp.get("/quotes")
def quotes():
    syms = [s for s in (request.args.get("symbols", "")).split(",") if s.strip()][:12]
    if not syms:
        raise _Bad("symbols is required (comma separated, max 12)")
    svc = market_data.get_service()
    def one(s):
        try:
            return svc.get_quote(s.strip()).to_dict()
        except market_data.InvalidSymbol as e:
            return {"symbol": s, "freshness": "unavailable", "error": str(e)}
    return jsonify({"quotes": list(_pool.map(one, syms))})


@bp.get("/history")
def history():
    raw, _ = _symbol()
    period = request.args.get("period", "1y")
    try:
        h = market_data.get_service().get_history(raw, period)
    except market_data.ProviderError as e:
        return _err("data_unavailable", str(e), 502)
    except market_data.RateLimited as e:
        return _err("rate_limited", str(e), 429)
    ind = indicators.compute(h["bars"])
    return jsonify({**h, "indicators": ind})


# ---------------------------------------------------------------- interactive chart (read-only)
@bp.get("/chart/capabilities")
def chart_capabilities():
    return jsonify(chart_data.capabilities())


def _chart_errors(fn):
    """Maps chart/provider failures to JSON. Only GET routes use this: nothing here can trade or write state."""
    @wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except chart_data.ChartRequestError as e:
            return _err("invalid_input", str(e), 400)
        except market_data.InvalidSymbol as e:
            return _err("invalid_input", str(e), 400)
        except market_data.RateLimited as e:
            return _err("rate_limited", chart_data.safe_error_message(e), 429)
        except market_data.ProviderError as e:
            return _err("data_unavailable", chart_data.safe_error_message(e), 502)
    return wrapper


def _chart_args():
    if len(request.args) > 12 or len(request.query_string or b"") > 600:
        raise chart_data.ChartRequestError("Too many or too long query parameters.")
    raw, _ = _symbol()
    tf, rng = chart_data.resolve_timeframe(request.args.get("timeframe"), request.args.get("range"))
    return raw, tf, rng


@bp.get("/chart")
@_chart_errors
def chart():
    raw, tf, rng = _chart_args()
    spec = chart_data.parse_indicator_spec(request.args)
    return jsonify(chart_data.build_chart(raw, tf, rng, spec))


@bp.get("/chart/compare")
@_chart_errors
def chart_compare():
    raw, tf, rng = _chart_args()
    bench = (request.args.get("benchmark") or "").strip()
    if not bench:
        raise chart_data.ChartRequestError("benchmark is required, for example ^NSEI.")
    return jsonify(chart_data.build_comparison(raw, bench, tf, rng))


# ---------------------------------------------------------------- watchlists (Sprint 3; persisted server-side)
WATCHLIST_WRITE_RPM = 120          # per client IP; edits are cheap but each one rewrites the file
_MAX_JSON_BYTES = 16 * 1024


def _json_body(allowed: set = None, max_bytes: int = _MAX_JSON_BYTES) -> dict:
    from flask import current_app
    max_app = current_app.config.get("MAX_CONTENT_LENGTH")
    cl = request.content_length or 0
    if max_app and cl > max_app:
        request.get_data()  # defer to Flask MAX_CONTENT_LENGTH (413 RequestEntityTooLarge)
    if cl > max_bytes:
        raise _Bad("Request body too large.")
    raw = request.get_data()
    if len(raw) > max_bytes:
        raise _Bad("Request body too large.")
    if not raw.strip():
        body = {}
    else:
        if not request.is_json:
            raise _Bad("Request body must be valid JSON.")
        try:
            body = safe_parse_json_bytes(raw)
        except ValueError:
            raise _Bad("Request body must be valid JSON.")
    if not isinstance(body, dict):
        raise _Bad("The request body must be a JSON object.")
    if allowed is not None:
        extra = set(body) - allowed
        if extra:
            raise _Bad(f"Unknown field: {sorted(extra)[0][:24]}.")
    return body


def _opt_str(body: dict, field: str, default: str = "") -> str:
    val = body.get(field)
    if val is None:
        return default
    if not isinstance(val, str):
        raise _Bad(f"{field} must be a string.")
    return val


def _strict_int(value, field: str) -> int:
    if isinstance(value, (bool, float)) or not isinstance(value, (int, str)):
        raise _Bad(f"{field} must be a whole number")
    if isinstance(value, str):
        s = value.strip()
        if not s or not re.fullmatch(r"[+-]?\d+", s):
            raise _Bad(f"{field} must be a whole number")
        return int(s)
    return value


def _strict_bool(body: dict, field: str, default: bool = False) -> bool:
    if field not in body or body[field] is None:
        return default
    val = body[field]
    if not isinstance(val, bool):
        raise _Bad(f"{field} must be a boolean.")
    return val


def _revision_param(value):
    if value is None or value == "":
        return None
    if isinstance(value, str):
        if not value.isascii() or not value.isdigit() or len(value) > 12:
            raise _Bad("revision must be a non-negative integer.")
        return int(value)
    return value                    # watchlists validates the type of a JSON value


def _wl_route(write: bool = False, bucket: str = "watchlist_write"):
    """Maps store errors (watchlists, presets, alerts, backup: json_store.StoreError) to their status; write routes are
    additionally rate limited, one bucket per store."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if write:
                limited = check_rate(bucket, WATCHLIST_WRITE_RPM)
                if limited:
                    return limited
            try:
                return fn(*a, **kw)
            except watchlists.WatchlistError as e:
                return _err(e.code, str(e), e.status)
        return wrapper
    return deco


@bp.get("/watchlists")
@_wl_route()
def watchlists_list():
    return jsonify(watchlists.list_all())


@bp.post("/watchlists")
@state_changing
@_wl_route(write=True)
def watchlists_create():
    return jsonify(watchlists.create(_json_body({"name"}).get("name"))), 201


@bp.post("/watchlists/recover")
@state_changing
@_wl_route(write=True)
def watchlists_recover():
    _json_body(set())
    return jsonify(watchlists.recover())


@bp.get("/watchlists/<wid>")
@_wl_route()
def watchlists_get(wid):
    return jsonify(watchlists.get(wid))


@bp.put("/watchlists/<wid>")
@state_changing
@_wl_route(write=True)
def watchlists_rename(wid):
    body = _json_body({"name", "revision"})
    return jsonify(watchlists.rename(wid, body.get("name"), _revision_param(body.get("revision"))))


@bp.delete("/watchlists/<wid>")
@state_changing
@_wl_route(write=True)
def watchlists_delete(wid):
    return jsonify(watchlists.delete(wid, _revision_param(request.args.get("revision"))))


@bp.post("/watchlists/<wid>/default")
@state_changing
@_wl_route(write=True)
def watchlists_set_default(wid):
    _json_body(set())
    return jsonify(watchlists.set_default(wid))


@bp.post("/watchlists/<wid>/symbols")
@state_changing
@_wl_route(write=True)
def watchlists_add_symbol(wid):
    body = _json_body({"symbol", "revision"})
    return jsonify(watchlists.add_symbol(wid, body.get("symbol"), _revision_param(body.get("revision")))), 201


@bp.delete("/watchlists/<wid>/symbols/<symbol>")
@state_changing
@_wl_route(write=True)
def watchlists_remove_symbol(wid, symbol):
    return jsonify(watchlists.remove_symbol(wid, symbol, _revision_param(request.args.get("revision"))))


# ---------------------------------------------------------------- screener (Sprint 3; read-only market data)
@bp.get("/screener/capabilities")
def screener_capabilities():
    return jsonify(screener.capabilities())


@bp.post("/screener/scan")
@state_changing             # not a state change, but it can trigger provider downloads: same-origin + CSRF required
@rate_limited
@_wl_route()
def screener_scan():
    try:
        req = screener.resolve_request(_json_body())
    except screener.ScreenerError as e:
        return _err("invalid_input", str(e), 400)
    job = screener.submit_scan(req)
    return jsonify({**_job_json(job), "universe_size": len(req["symbols"])}), 202


@bp.get("/screener/result")
def screener_result():
    res = screener.get_result(request.args.get("key", ""))
    if not res:
        return _err("not_found", "No stored scan for this key (results expire after 15 minutes). Scan again.", 404)
    return jsonify(res)


@bp.get("/screener/result.csv")
def screener_result_csv():
    """The stored scan result as CSV, generated in memory (no server-side file). Same key and lifetime as /result."""
    res = screener.get_result(request.args.get("key", ""))
    if not res:
        return _err("not_found", "No stored scan for this key (results expire after 15 minutes). Scan again.", 404)
    data, name = screener.to_csv(res)
    from flask import Response
    return Response(data, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- screener presets (Sprint 4)
_PRESET_WRITE = {"write": True, "bucket": "preset_write"}


@bp.get("/screener/presets")
@_wl_route()
def presets_list():
    return jsonify(screener_presets.list_all())


@bp.post("/screener/presets")
@state_changing
@_wl_route(**_PRESET_WRITE)
def presets_create():
    body = _json_body({"name", "config"})
    return jsonify(screener_presets.create(body.get("name"), body.get("config"))), 201


@bp.post("/screener/presets/recover")
@state_changing
@_wl_route(**_PRESET_WRITE)
def presets_recover():
    _json_body(set())
    return jsonify(screener_presets.recover())


@bp.get("/screener/presets/<pid>")
@_wl_route()
def presets_get(pid):
    return jsonify(screener_presets.get(pid))


@bp.put("/screener/presets/<pid>")
@state_changing
@_wl_route(**_PRESET_WRITE)
def presets_update(pid):
    body = _json_body({"name", "config", "revision"})
    return jsonify(screener_presets.update(pid, name=body.get("name"), cfg=body.get("config"),
                                           revision=_revision_param(body.get("revision"))))


@bp.delete("/screener/presets/<pid>")
@state_changing
@_wl_route(**_PRESET_WRITE)
def presets_delete(pid):
    return jsonify(screener_presets.delete(pid, _revision_param(request.args.get("revision"))))


@bp.post("/screener/presets/<pid>/duplicate")
@state_changing
@_wl_route(**_PRESET_WRITE)
def presets_duplicate(pid):
    return jsonify(screener_presets.duplicate(pid, _json_body({"name"}).get("name"))), 201


# ---------------------------------------------------------------- watchlist alerts (Sprint 4; read-only, never trades)
_ALERT_WRITE = {"write": True, "bucket": "alert_write"}


@bp.get("/alerts")
@_wl_route()
def alerts_list():
    raw = request.args.get("history", "100")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 4:
        raise _Bad("history must be a number of entries (0-500).")
    return jsonify(alerts.list_all(int(raw)))


@bp.post("/alerts")
@state_changing
@_wl_route(**_ALERT_WRITE)
def alerts_create():
    b = _json_body({"symbol", "condition", "frequency", "note", "expires_at", "enabled"})
    return jsonify(alerts.create(b.get("symbol"), b.get("condition"), b.get("frequency"), b.get("note"),
                                 b.get("expires_at"), b.get("enabled", True))), 201


@bp.post("/alerts/evaluate")
@state_changing             # reads market data only, but can trigger provider downloads: same-origin + CSRF required
@rate_limited
@_wl_route()
def alerts_evaluate():
    body = _json_body({"ids"})
    job = alerts.submit_evaluation(body.get("ids"))
    return jsonify(_job_json(job)), 202


@bp.delete("/alerts/history")
@state_changing
@_wl_route(**_ALERT_WRITE)
def alerts_clear_history():
    return jsonify(alerts.clear_history())


@bp.post("/alerts/recover")
@state_changing
@_wl_route(**_ALERT_WRITE)
def alerts_recover():
    _json_body(set())
    return jsonify(alerts.recover())


@bp.get("/alerts/<aid>")
@_wl_route()
def alerts_get(aid):
    return jsonify(alerts.get(aid))


@bp.put("/alerts/<aid>")
@state_changing
@_wl_route(**_ALERT_WRITE)
def alerts_update(aid):
    body = _json_body({"condition", "frequency", "note", "enabled", "expires_at", "revision"})
    rev = _revision_param(body.pop("revision", None))
    return jsonify(alerts.update(aid, body, rev))


@bp.delete("/alerts/<aid>")
@state_changing
@_wl_route(**_ALERT_WRITE)
def alerts_delete(aid):
    return jsonify(alerts.delete(aid, _revision_param(request.args.get("revision"))))


@bp.post("/alerts/<aid>/rearm")
@state_changing
@_wl_route(**_ALERT_WRITE)
def alerts_rearm(aid):
    return jsonify(alerts.rearm(aid, _revision_param(_json_body({"revision"}).get("revision"))))


# ---------------------------------------------------------------- workstation storage & backup (Sprint 4 & Sprint 7 v2)
_BACKUP_MAX_BYTES = portfolio_backup.MAX_BACKUP_BYTES


@bp.get("/workstation/storage")
@_wl_route()
def workstation_storage():
    return jsonify(portfolio_backup.storage_status())


@bp.get("/workstation/backup")
@_wl_route()
def workstation_backup_download():
    import json as _json
    from flask import Response
    if set(request.args) - {"scope"}:
        return _err("invalid_input", "Unsupported query parameter for backup download.", 400)
    scope = (request.args.get("scope") or "full").strip().lower()
    if scope not in ("full", "v1", "trading"):
        return _err("invalid_input", "scope must be one of: full, v1, trading.", 400)
    if scope == "v1":
        payload = workstation_backup.export()
        prefix = "workstation-backup"
    elif scope == "trading":
        payload = portfolio_backup.export(include_workstation=False, include_trading=True)
        prefix = "workstation-trading-backup"
    else:
        payload = portfolio_backup.export(include_workstation=True, include_trading=True)
        prefix = "workstation-backup"
    data = _json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    day = json_store_day()
    hdrs = {"Content-Disposition": f'attachment; filename="{prefix}-{day}.json"',
            "X-Content-Type-Options": "nosniff"}
    if payload.get("warnings"):
        warn_hdr = "; ".join(str(w) for w in payload["warnings"]).replace("\r", " ").replace("\n", " ")
        hdrs["X-Backup-Warning"] = security.redact(warn_hdr[:500])
    return Response(data, mimetype="application/json", headers=hdrs)


def json_store_day() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@bp.post("/workstation/restore")
@state_changing
@_wl_route(write=True, bucket="backup_restore")
def workstation_restore():
    request.max_content_length = _BACKUP_MAX_BYTES      # this route only; the app-wide request cap applies elsewhere
    body = _json_body({"backup", "replace", "delete_absent"}, max_bytes=_BACKUP_MAX_BYTES)
    delete_absent = body.get("delete_absent", False)
    if not isinstance(delete_absent, bool):
        raise _Bad("delete_absent must be a boolean.")
    res = portfolio_backup.restore(body.get("backup"), body.get("replace"), delete_absent=delete_absent)
    status = 207 if isinstance(res, dict) and res.get("partial") is True else 200
    return jsonify(res), status


# ---------------------------------------------------------------- research workspace (Sprint 6; never trades)
# Notes, theses and snapshots are the user's own records (research_store, local JSON document). Fundamentals and
# technical context are read-only provider data. Nothing here constructs a broker, places an order or touches the
# paper portfolio.
_RESEARCH_WRITE = {"write": True, "bucket": "research_write"}
_NOTE_MAX_BODY = 64 * 1024
_THESIS_MAX_BODY = 240 * 1024


def _research_data(fn):
    """Provider-backed research reads: provider failures mapped to JSON (rate limits are applied inside the routes,
    only when a request can reach the provider)."""
    @wraps(fn)
    def wrapper(*a, **kw):
        if len(request.query_string or b"") > 300:
            return _err("invalid_input", "Query string too long.", 400)
        try:
            return fn(*a, **kw)
        except market_data.InvalidSymbol as e:
            return _err("invalid_input", str(e), 400)
        except watchlists.WatchlistError as e:
            return _err(e.code, str(e), e.status)
        except market_data.RateLimited as e:
            return _err("rate_limited", chart_data.safe_error_message(e), 429)
        except market_data.ProviderError as e:
            return _err("data_unavailable", chart_data.safe_error_message(e), 502)
    return wrapper


def _research_symbol() -> str:
    import research_store
    return research_store.symbol_arg(request.args.get("symbol", ""))


def _int_arg(name: str, default: int, lo: int, hi: int) -> int:
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 5 or not lo <= int(raw) <= hi:
        raise _Bad(f"{name} must be a whole number from {lo} to {hi}.")
    return int(raw)


@bp.get("/research/capabilities")
@_wl_route()
def research_capabilities():
    import json_store
    import research_store
    import research_workspace
    return jsonify({"limits": research_store.limits(), "technical_rules": research_workspace.RULES,
                    "compare_max_symbols": config.RESEARCH_COMPARE_MAX_SYMBOLS,
                    "fundamentals_cache_seconds": config.FUNDAMENTALS_TTL_SECONDS,
                    "storage": {"durability": json_store.durability(), "store": research_store._STORE.status()},
                    "disclaimer": "Research tools for your own analysis. Nothing here is a recommendation, a forecast "
                                  "or an order; the system never judges a thesis right or wrong."})


@bp.get("/research/fundamentals")
@_research_data
def research_fundamentals():
    import fundamentals
    sym = _research_symbol()
    force = request.args.get("refresh") == "1"
    hit = None if force else fundamentals.cached(sym)
    if hit is not None:
        return jsonify(hit)
    limited = check_rate("research_data")
    if limited:
        return limited
    return jsonify(fundamentals.get(sym, force=force))


@bp.get("/research/technical")
@_research_data
def research_technical():
    import research_workspace
    sym = _research_symbol()
    if not market_data.get_service().candles_cached(sym, screener.TIMEFRAME.yahoo_interval, screener.LOOKBACK):
        limited = check_rate("research_data")
        if limited:
            return limited
    return jsonify(research_workspace.technical(sym))


@bp.get("/research/summary")
@_wl_route()
def research_summary():
    import research_workspace
    raw = request.args.get("symbols", "")
    if len(raw) > 1500:
        raise _Bad("symbols is too long.")
    return jsonify(research_workspace.summary([s for s in raw.split(",") if s.strip()]))


@bp.get("/research/compare")
@_research_data
def research_compare():
    import research_workspace
    syms = research_workspace.parse_compare_symbols(request.args.get("symbols", ""))
    limited = check_rate("research_compare", max(1, config.WEBAPP_EXPENSIVE_RPM // 2))
    if limited:
        return limited
    return jsonify(research_workspace.compare(syms))


@bp.get("/research/notes")
@_wl_route()
def research_notes_list():
    import research_store
    return jsonify(research_store.list_notes(request.args.get("symbol") or None, request.args.get("q"),
                                             _int_arg("limit", 200, 1, 500)))


@bp.post("/research/notes")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_notes_create():
    import research_store
    b = _json_body({"symbol", "title", "body", "tags"}, max_bytes=_NOTE_MAX_BODY)
    return jsonify(research_store.create_note(b.get("symbol"), b.get("title"), b.get("body"), b.get("tags"))), 201


@bp.get("/research/notes/<nid>")
@_wl_route()
def research_notes_get(nid):
    import research_store
    return jsonify(research_store.get_note(nid, versions=request.args.get("versions") == "1"))


@bp.put("/research/notes/<nid>")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_notes_update(nid):
    import research_store
    b = _json_body({"title", "body", "tags", "revision"}, max_bytes=_NOTE_MAX_BODY)
    rev = _revision_param(b.pop("revision", None))
    return jsonify(research_store.update_note(nid, b, rev))


@bp.delete("/research/notes/<nid>")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_notes_delete(nid):
    import research_store
    return jsonify(research_store.delete_note(nid, _revision_param(request.args.get("revision"))))


@bp.get("/research/theses")
@_wl_route()
def research_theses_list():
    import research_store
    return jsonify(research_store.list_theses(request.args.get("symbol") or None))


@bp.post("/research/theses")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_theses_create():
    import research_store
    b = _json_body({"symbol"} | set(research_store.THESIS_FIELDS), max_bytes=_THESIS_MAX_BODY)
    sym = b.pop("symbol", None)
    return jsonify(research_store.create_thesis(sym, b)), 201


@bp.get("/research/theses/<tid>")
@_wl_route()
def research_theses_get(tid):
    import research_store
    return jsonify(research_store.get_thesis(tid))


@bp.put("/research/theses/<tid>")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_theses_update(tid):
    import research_store
    b = _json_body(set(research_store.THESIS_FIELDS) | {"revision"}, max_bytes=_THESIS_MAX_BODY)
    rev = _revision_param(b.pop("revision", None))
    return jsonify(research_store.update_thesis(tid, b, rev))


@bp.delete("/research/theses/<tid>")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_theses_delete(tid):
    import research_store
    return jsonify(research_store.delete_thesis(tid, _revision_param(request.args.get("revision"))))


@bp.get("/research/history")
@_wl_route()
def research_history():
    import research_store
    return jsonify(research_store.history(request.args.get("symbol", ""), _int_arg("limit", 300, 1, 1000)))


@bp.post("/research/snapshots")
@state_changing
@_research_data
@_wl_route(**_RESEARCH_WRITE)
def research_snapshot_create():
    import research_workspace
    b = _json_body({"symbol", "label"})
    limited = check_rate("research_data")
    if limited:
        return limited
    return jsonify(research_workspace.save_snapshot(b.get("symbol"), b.get("label"))), 201


@bp.get("/research/snapshots/<sid>")
@_wl_route()
def research_snapshot_get(sid):
    import research_store
    return jsonify(research_store.get_snapshot(sid))


@bp.delete("/research/snapshots/<sid>")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_snapshot_delete(sid):
    import research_store
    return jsonify(research_store.delete_snapshot(sid))


@bp.get("/research/export.md")
@_wl_route()
def research_export():
    import re as _re
    from flask import Response
    import research_store
    raw = request.args.get("symbol") or None
    sym = research_store.symbol_arg(raw) if raw else None
    text = research_store.export_markdown(sym)
    name = "research-" + (_re.sub(r"[^A-Za-z0-9_-]", "_", sym) if sym else "all") + f"-{json_store_day()}.md"
    return Response(text.encode("utf-8"), mimetype="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "X-Content-Type-Options": "nosniff"})


@bp.post("/research/recover")
@state_changing
@_wl_route(**_RESEARCH_WRITE)
def research_recover():
    import research_store
    _json_body(set())
    return jsonify(research_store.recover())


@bp.get("/news")
def news():
    raw, inst = _symbol()
    return jsonify(news_feed.get_news(inst.yahoo_symbol))


# ---------------------------------------------------------------- forecast jobs
def _job_json(job):
    j = forecast_service.public_job(job)
    return {k: v for k, v in j.items() if not k.startswith("_")}


@bp.post("/forecast")
@state_changing
@rate_limited
def forecast_submit():
    if not config.is_forecasting_enabled():
        return _err("forecasting_disabled_in_production", config.FORECASTING_DISABLED_MESSAGE, 503)
    body = _json_body()
    raw = _opt_str(body, "symbol", "").strip()
    period = _opt_str(body, "period", "2y")
    market_data.resolve_instrument(raw)
    try:
        job = forecast_service.submit_forecast(raw, period, body.get("epochs"),
                                               walk_forward=_strict_bool(body, "walk_forward", False))
    except market_data.ProviderError as e:
        return _err("data_unavailable", str(e), 502)
    except market_data.RateLimited as e:
        return _err("rate_limited", str(e), 429)
    return jsonify(_job_json(job)), 202


@bp.get("/jobs/<job_id>")
def job_status(job_id):
    job = forecast_service.get_job(job_id)
    if not job:
        return _err("not_found", "Job was not found — if the server restarted or the job expired, run it again.", 404)
    return jsonify(_job_json(job))


@bp.post("/jobs/<job_id>/cancel")
@state_changing
def job_cancel(job_id):
    return jsonify({"cancel_requested": forecast_service.cancel_job(job_id),
                    "note": "Cancellation is checked between stages; a model fit already running finishes first."})


@bp.get("/forecast/result")
def forecast_result():
    stash = forecast_service.get_result(request.args.get("key", ""))
    if not stash:
        return _err("not_found", "No cached forecast for this key (it may have expired). Run it again.", 404)
    return jsonify({"key": request.args["key"], **stash["payload"]})


_BACKTEST_FIELDS = {
    "key",
    "model",
    "start",
    "end",
    "initial_capital",
    "transaction_cost_pct",
    "buy_threshold_pct",
    "sell_threshold_pct",
    "position_size_pct",
    "execution",
    "slippage_bps",
    "csrf_token",
}


@bp.post("/backtest")
@state_changing
@rate_limited
def backtest():
    if not config.is_forecasting_enabled():
        return _err("forecasting_disabled_in_production", config.FORECASTING_DISABLED_MESSAGE, 503)
    body = _json_body(_BACKTEST_FIELDS)
    try:
        return jsonify(forecast_service.run_backtest_job(body.get("key", ""), body))
    except LookupError as e:
        return _err("not_found", str(e), 404)


def _calibrated_execution_mode(target_type: str) -> str:
    """Matches each calibrated target horizon with its causally compatible execution timing."""
    return "next_close" if target_type == "next_close_to_close" else "next_open"


# ---------------------------------------------------------------- calibrated ensemble (Phase P1.7)
@bp.post("/forecast/calibrated")
@state_changing
@rate_limited
def forecast_calibrated():
    if not config.is_forecasting_enabled():
        return _err("forecasting_disabled_in_production", config.FORECASTING_DISABLED_MESSAGE, 503)
    body = _json_body()
    raw_val = body.get("symbol")
    if raw_val is not None and not isinstance(raw_val, str):
        return _err("invalid_symbol", "'symbol' must be a string.", 400)
    raw = (raw_val or "").strip()
    if not raw:
        return _err("invalid_symbol", "Missing 'symbol' field.", 400)
    try:
        inst = market_data.resolve_instrument(raw)
    except (market_data.InvalidSymbol, ValueError) as e:
        return _err("invalid_symbol", str(e), 400)

    period = body.get("period", "2y")
    if not isinstance(period, str) or not market_data.PERIOD_RE.fullmatch(period):
        return _err("invalid_parameter", market_data.PERIOD_HELP, 400)
    raw_ct = body.get("conviction_threshold", 0.40)
    if isinstance(raw_ct, bool):
        return _err("invalid_parameter", "conviction_threshold must be a valid float.", 400)
    try:
        conviction_threshold = float(raw_ct)
    except (TypeError, ValueError):
        return _err("invalid_parameter", "conviction_threshold must be a valid float.", 400)
    if not math.isfinite(conviction_threshold) or not (0.0 <= conviction_threshold <= 1.0):
        return _err("invalid_parameter", "conviction_threshold must be in [0, 1].", 400)

    target_type = body.get("target_type", "open_to_open")
    if target_type not in ("open_to_open", "open_to_close", "next_close_to_close", "close_to_close"):
        return _err("invalid_parameter", f"Invalid target_type: {target_type}", 400)
    exec_mode = _calibrated_execution_mode(target_type)

    try:
        svc = market_data.get_service()
        hist = svc.get_history(inst.yahoo_symbol, period)
        if not hist["bars"]:
            raise data_loader.InsufficientDataError("No price history for this symbol and period.")
        import pandas as pd
        df = pd.DataFrame(hist["bars"]).rename(
            columns={"t": "Date", "o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
        )
        df["Date"] = pd.to_datetime(df["Date"])
        df = df.set_index("Date")
        q = svc.get_quote(inst.yahoo_symbol)
        from market_session import drop_partial_bar
        df, dropped = drop_partial_bar(df, inst, q.session)

        from models.calibrated_pipeline import run_calibrated_ensemble_pipeline
        res = run_calibrated_ensemble_pipeline(
            df=df,
            ticker=inst.yahoo_symbol,
            target_type=target_type,
            conviction_threshold=conviction_threshold,
            execution_mode=exec_mode,
        )
        payload = res["forecast"]
        payload["dropped_partial_bar"] = dropped
        payload["instrument"] = inst.to_dict()
        if q.currency or inst.currency_hint:
            payload["currency"] = q.currency or inst.currency_hint
        return jsonify(payload), 200
    except market_data.ProviderError as e:
        return _err("data_unavailable", str(e), 502)
    except market_data.RateLimited as e:
        return _err("rate_limited", str(e), 429)
    except data_loader.InsufficientDataError as e:
        return _err("insufficient_data", str(e), 422)
    except Exception as e:
        _log.error("calibrated forecast failed: %s", security.redact(f"{type(e).__name__}: {e}"), exc_info=True)
        return _err("forecast_error", "Calibrated forecast failed due to an internal error.", 500)


@bp.post("/backtest/calibrated")
@state_changing
@rate_limited
def backtest_calibrated():
    if not config.is_forecasting_enabled():
        return _err("forecasting_disabled_in_production", config.FORECASTING_DISABLED_MESSAGE, 503)
    body = _json_body()
    raw_val = body.get("symbol")
    if raw_val is not None and not isinstance(raw_val, str):
        return _err("invalid_symbol", "'symbol' must be a string.", 400)
    raw = (raw_val or "").strip()
    if not raw:
        return _err("invalid_symbol", "Missing 'symbol' field.", 400)
    try:
        inst = market_data.resolve_instrument(raw)
    except (market_data.InvalidSymbol, ValueError) as e:
        return _err("invalid_symbol", str(e), 400)

    period = body.get("period", "2y")
    if not isinstance(period, str) or not market_data.PERIOD_RE.fullmatch(period):
        return _err("invalid_parameter", market_data.PERIOD_HELP, 400)
    raw_ct = body.get("conviction_threshold", 0.40)
    raw_cap = body.get("initial_capital", 100000.0)
    raw_cost = body.get("cost_bps", 5.0)
    if any(isinstance(v, bool) for v in (raw_ct, raw_cap, raw_cost)):
        return _err("invalid_parameter", "Numerical parameters (conviction_threshold, initial_capital, cost_bps) must be valid floats.", 400)
    try:
        conviction_threshold = float(raw_ct)
        initial_capital = float(raw_cap)
        cost_bps = float(raw_cost)
    except (TypeError, ValueError):
        return _err("invalid_parameter", "Numerical parameters (conviction_threshold, initial_capital, cost_bps) must be valid floats.", 400)
    if not math.isfinite(conviction_threshold) or not (0.0 <= conviction_threshold <= 1.0):
        return _err("invalid_parameter", "conviction_threshold must be a finite number in [0, 1].", 400)
    if not math.isfinite(initial_capital) or initial_capital <= 0.0:
        return _err("invalid_parameter", "initial_capital must be a positive finite number.", 400)
    if not math.isfinite(cost_bps) or cost_bps < 0.0:
        return _err("invalid_parameter", "cost_bps must be a non-negative finite number.", 400)

    target_type = body.get("target_type", "open_to_open")
    if target_type not in ("open_to_open", "open_to_close", "next_close_to_close", "close_to_close"):
        return _err("invalid_parameter", f"Invalid target_type: {target_type}", 400)
    exec_mode = _calibrated_execution_mode(target_type)

    try:
        svc = market_data.get_service()
        hist = svc.get_history(inst.yahoo_symbol, period)
        if not hist["bars"]:
            raise data_loader.InsufficientDataError("No price history for this symbol and period.")
        import pandas as pd
        df = pd.DataFrame(hist["bars"]).rename(
            columns={"t": "Date", "o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
        )
        df["Date"] = pd.to_datetime(df["Date"])
        df = df.set_index("Date")
        q = svc.get_quote(inst.yahoo_symbol)
        from market_session import drop_partial_bar
        df, dropped = drop_partial_bar(df, inst, q.session)
        if not df.index.is_monotonic_increasing or df.index.has_duplicates:
            df = df[~df.index.duplicated(keep="last")].sort_index()

        from models.calibrated_pipeline import CalibratedEnsemblePipeline
        from models.backtesting import RealisticBacktestEngine, CostModel

        pipeline = CalibratedEnsemblePipeline(
            target_type=target_type,
            execution_mode=exec_mode,
            conviction_threshold=conviction_threshold,
        )
        pipeline.fit(df, ticker=inst.yahoo_symbol)

        cost_model = CostModel(commission_bps=cost_bps, slippage_bps=2.0)
        engine = RealisticBacktestEngine(
            initial_capital=initial_capital,
            cost_model=cost_model,
            execution_mode=exec_mode,
            target_type=target_type,
        )
        dataset = data_loader.prepare_log_return_regression_data(
            df, as_dataset=True, target_type=target_type, purge_gap=pipeline.purge_gap,
            split_ratio=config.TRAIN_TEST_SPLIT,
        )
        sig = pipeline.gated_.predict(dataset.X_test)
        opens_test = (
            df.loc[dataset.entry_dates_test, "Open"].to_numpy(dtype=float)
            if "Open" in df.columns
            else dataset.base_prices_test
        )
        # Same day as the open: for two-day targets the target date is one day later than the fill.
        closes_test = df.loc[dataset.entry_dates_test, "Close"].to_numpy(dtype=float)
        dates_test = dataset.entry_dates_test

        result = engine.run(
            signals=sig,
            open_prices=opens_test,
            close_prices=closes_test,
            dates=dates_test,
            strategy_name=f"GatedConvictionEnsemble (c={conviction_threshold:.2f})",
        )
        metrics = result.metrics.to_dict()
        # RealisticBacktestEngine's equity frame has a RangeIndex with "date" / "portfolio_value" columns
        # (models/backtesting.py); checking for an "Equity" column here made equity_curve always [].
        eq_list = []
        eq_df = result.equity_curve
        if isinstance(eq_df, pd.DataFrame) and {"date", "portfolio_value"} <= set(eq_df.columns):
            eq_list = [{"date": str(d)[:10], "equity": float(v)} for d, v in zip(eq_df["date"], eq_df["portfolio_value"])]

        out = {
            "strategy_name": result.strategy_name,
            "target_type": target_type,
            "execution_mode": exec_mode,
            "initial_capital": initial_capital,
            "final_equity": metrics.get("final_equity", initial_capital),
            "net_return_pct": metrics.get("net_return_pct", 0.0),
            "gross_return_pct": metrics.get("gross_return_pct", 0.0),
            "total_friction_cost": metrics.get("total_transaction_costs", 0.0),
            "sharpe_ratio": metrics.get("sharpe_ratio"),
            "max_drawdown_pct": metrics.get("max_drawdown_pct", 0.0),
            "trade_count": metrics.get("total_trades", len(result.trades)),
            "win_rate_pct": metrics.get("win_rate_pct"),
            "profit_factor": metrics.get("profit_factor"),
            "equity_curve": eq_list,
            "risk_warning": "Simulated backtest result. Not indicative of future live returns.",
        }
        return jsonify(out), 200
    except market_data.ProviderError as e:
        return _err("data_unavailable", str(e), 502)
    except market_data.RateLimited as e:
        return _err("rate_limited", str(e), 429)
    except data_loader.InsufficientDataError as e:
        return _err("insufficient_data", str(e), 422)
    except Exception as e:
        _log.error("calibrated backtest failed: %s", security.redact(f"{type(e).__name__}: {e}"), exc_info=True)
        return _err("backtest_error", "Calibrated backtest failed due to an internal error.", 500)


_AI_SPEND_ESTIMATE_PER_CALL = 0.02
_AI_MONTHLY_SPEND_FILE = config.AI_MONTHLY_SPEND_PATH
_spend_lock = threading.Lock()
_SPEND_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
_SPEND_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.15)
# Process-local in-flight budget reservations keyed by (abspath(ledger), month_key) -> {token: cost}.
# Prevents intra-process TOCTOU races without prematurely mutating disk state on failed/cached requests.
_active_ai_reservations: dict = {}


class AISpendLedgerError(RuntimeError):
    """The AI monthly spend ledger exists but is unreadable or invalid; left untouched and fail-closed."""


def _get_current_month_key() -> str:
    return time.strftime("%Y-%m")


def _reject_nonfinite_json(token: str) -> None:
    raise ValueError(f"Non-finite JSON constant in AI spend ledger: {token}")


def _parse_budget_cap() -> float:
    raw = getattr(config, "AI_MONTHLY_BUDGET_USD", 50.0)
    if isinstance(raw, bool):
        raise AISpendLedgerError("AI_MONTHLY_BUDGET_USD must be a valid finite number.")
    try:
        cap = float(raw)
    except (TypeError, ValueError) as e:
        raise AISpendLedgerError("AI_MONTHLY_BUDGET_USD must be a valid finite number.") from e
    if not math.isfinite(cap):
        raise AISpendLedgerError("AI_MONTHLY_BUDGET_USD must be a finite number.")
    return cap


def _read_ai_spend_locked() -> dict:
    path = _AI_MONTHLY_SPEND_FILE
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise AISpendLedgerError(f"Unable to read AI spend ledger: {type(e).__name__}") from e
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_nonfinite_json)
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise AISpendLedgerError(f"AI spend ledger is corrupt: {type(e).__name__}") from e
    if not isinstance(data, dict):
        raise AISpendLedgerError("AI spend ledger must be a JSON object.")
    cleaned = {}
    for k, v in data.items():
        if not isinstance(k, str) or not _SPEND_MONTH_RE.match(k):
            raise AISpendLedgerError("AI spend ledger contains an invalid month key.")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise AISpendLedgerError("AI spend ledger contains a non-numeric amount.")
        fv = float(v)
        if not math.isfinite(fv) or fv < 0.0:
            raise AISpendLedgerError("AI spend ledger contains an invalid or negative amount.")
        cleaned[k] = fv
    return cleaned


def _atomic_write_spend_locked(path: str, data: dict) -> None:
    payload = json.dumps(data, allow_nan=False, indent=2).encode("utf-8")
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        for delay in (*_SPEND_REPLACE_RETRY_DELAYS, None):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_ai_spend_data() -> dict:
    with _spend_lock:
        return _read_ai_spend_locked()


def _get_monthly_ai_spend() -> float:
    """Read the current month's committed spend under _spend_lock."""
    month_key = _get_current_month_key()
    data = _read_ai_spend_data()
    return float(data.get(month_key, 0.0))


def _check_ai_budget(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> tuple[bool, float]:
    """
    Check if incurring `cost` would exceed the monthly AI budget (committed + pending reservations).
    Does NOT mutate or record spend. Returns (allowed: bool, effective_spend: float).
    """
    cap = _parse_budget_cap()
    if cap <= 0:
        return True, 0.0
    month_key = _get_current_month_key()
    bucket_key = (os.path.abspath(_AI_MONTHLY_SPEND_FILE), month_key)
    with _spend_lock:
        committed = float(_read_ai_spend_locked().get(month_key, 0.0))
        pending = sum(_active_ai_reservations.get(bucket_key, {}).values())
        effective = round(committed + pending, 4)
        if committed + pending + cost > cap:
            return False, effective
        return True, effective


def _reserve_ai_budget(cost=_AI_SPEND_ESTIMATE_PER_CALL):
    """
    Atomically check and reserve `cost` under _spend_lock so concurrent callers cannot oversubscribe.
    Note: process-local synchronization only (multi-worker WSGI deployments do not share reservations).
    Returns (allowed: bool, effective_spend: float, reservation_handle).
    """
    cap = _parse_budget_cap()
    if cap <= 0:
        return True, 0.0, None
    month_key = _get_current_month_key()
    bucket_key = (os.path.abspath(_AI_MONTHLY_SPEND_FILE), month_key)
    with _spend_lock:
        committed = float(_read_ai_spend_locked().get(month_key, 0.0))
        bucket = _active_ai_reservations.get(bucket_key, {})
        pending = sum(bucket.values())
        effective = round(committed + pending, 4)
        if committed + pending + cost > cap:
            return False, effective, None
        token = secrets.token_hex(12)
        _active_ai_reservations.setdefault(bucket_key, {})[token] = float(cost)
        return True, effective, (bucket_key, token)


def _release_ai_reservation_locked(reservation) -> None:
    if not reservation:
        return
    bucket_key, token = reservation
    bucket = _active_ai_reservations.get(bucket_key)
    if bucket:
        bucket.pop(token, None)
        if not bucket:
            _active_ai_reservations.pop(bucket_key, None)


def _release_ai_reservation(reservation) -> None:
    if not reservation:
        return
    with _spend_lock:
        _release_ai_reservation_locked(reservation)


def _commit_ai_spend(reservation, cost=_AI_SPEND_ESTIMATE_PER_CALL) -> float:
    """Atomically release `reservation` (if held) and persist `cost` under _spend_lock."""
    month_key = _get_current_month_key()
    with _spend_lock:
        if reservation:
            bucket_key, token = reservation
            bucket = _active_ai_reservations.get(bucket_key, {})
            if token not in bucket:
                return float(_read_ai_spend_locked().get(month_key, 0.0))
            _release_ai_reservation_locked(reservation)
        data = _read_ai_spend_locked()
        current = float(data.get(month_key, 0.0))
        if cost <= 0:
            return current
        new_spend = round(current + float(cost), 4)
        data[month_key] = new_spend
        _atomic_write_spend_locked(_AI_MONTHLY_SPEND_FILE, data)
        return new_spend


def _record_ai_spend(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> float:
    """
    Atomically record billable spend to the persistent monthly tracking ledger.
    Note: Thread-safe within process via _spend_lock. Multi-worker WSGI deployments do not share
    in-process locks; writes still use atomic temp-file replacement.
    """
    return _commit_ai_spend(None, cost)


def _check_and_record_ai_spend(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> tuple[bool, float]:
    """Combined atomic check-and-record helper under _spend_lock."""
    cap = _parse_budget_cap()
    if cap <= 0:
        return True, 0.0
    month_key = _get_current_month_key()
    bucket_key = (os.path.abspath(_AI_MONTHLY_SPEND_FILE), month_key)
    with _spend_lock:
        data = _read_ai_spend_locked()
        committed = float(data.get(month_key, 0.0))
        pending = sum(_active_ai_reservations.get(bucket_key, {}).values())
        if committed + pending + cost > cap:
            return False, round(committed + pending, 4)
        new_spend = round(committed + float(cost), 4)
        data[month_key] = new_spend
        _atomic_write_spend_locked(_AI_MONTHLY_SPEND_FILE, data)
        return True, new_spend


# ---------------------------------------------------------------- AI
@bp.get("/ai/status")
def ai_status():
    return jsonify({"providers": providers.get_registry().statuses(),
                    "note": "'verified' means a real request succeeded. A configured key alone is shown as 'untested'."})


@bp.post("/ai/test")
@state_changing
@rate_limited
def ai_test():
    body = _json_body()
    pid = _opt_str(body, "provider", "")
    p = providers.get_registry().providers.get(pid)
    if not p:
        raise _Bad("Unknown provider id.")
    return jsonify(p.test_connection())


@bp.post("/ai/research")
@state_changing
@rate_limited
def ai_research():
    body = _json_body()
    key = _opt_str(body, "key", "").strip()
    force = _strict_bool(body, "force", False)
    if not key:
        return _err("not_found", "Run a forecast first; AI commentary explains computed results only.", 404)

    stash = forecast_service.get_result(key)
    if not stash:
        return _err("not_found", "Run a forecast first; AI commentary explains computed results only.", 404)

    try:
        allowed, _current_spend, reservation = _reserve_ai_budget()
    except AISpendLedgerError as e:
        _log.error("AI spend ledger invalid: %s", security.safe_exception_text(e))
        return _err("spend_ledger_error", "AI monthly spend ledger is unreadable or invalid.", 500)
    if not allowed:
        return _err("budget_exceeded", f"AI monthly research spending limit (${config.AI_MONTHLY_BUDGET_USD:.2f}) reached.", 429)

    committed = False
    try:
        p = stash["payload"]
        inst = p["instrument"]
        svc = market_data.get_service()
        try:
            q = svc.get_quote(inst["yahoo_symbol"]).to_dict()
            n = news_feed.get_news(inst["yahoo_symbol"])
            hist = svc.get_history(inst["yahoo_symbol"], "1y")
        except market_data.RateLimited as e:
            return _err("rate_limited", security.redact(str(e)), 429)
        except market_data.ProviderError as e:
            return _err("data_unavailable", security.redact(str(e)), 502)

        pack = research.build_fact_pack(
            instrument={"symbol": inst["symbol"], "exchange": inst["exchange"]}, quote=q,
            forecast={"components": p["components"], "final_price": p["final_price"], "pct_change": p["pct_change"],
                      "as_of_bar": p["as_of_bar"], "target": p["target"]["lstm"], "interval": p["interval"]},
            evaluation={"models": p["evaluation"]["models"], "period": p["evaluation"]["period"], "n_obs": p["evaluation"]["n_obs"]},
            news=n["items"], indicators=indicators.compute(hist["bars"])["latest"])

        try:
            out = research.generate(pack, force=force)
        except Exception as e:
            _log.exception("AI research generation failed: %s", security.safe_exception_text(e))
            return _err("ai_failure", security.redact(f"AI commentary generation failed: {e}"), 502)

        # Record spend ONLY for genuine billable executions (successful, not served from cache)
        if out.get("status") == "ok" and not out.get("from_cache"):
            try:
                _commit_ai_spend(reservation)
                committed = True
            except (AISpendLedgerError, OSError) as e:
                _log.error("AI spend ledger update failed: %s", security.safe_exception_text(e))
                return _err("spend_ledger_error", "AI commentary succeeded, but spend ledger update failed cleanly.", 500)

        out["news_items"] = n["items"][:8]
        return jsonify(out)
    finally:
        if not committed:
            _release_ai_reservation(reservation)


# ---------------------------------------------------------------- paper portfolio & risk
def _broker():
    from trading.brokers.paper_broker import PaperBroker
    return PaperBroker()


def _portfolio_snapshot_context():
    """Return (broker, positions, meta) enforcing single-currency and usable-quote equity rules (V24-N2)."""
    import portfolio_analytics
    from trading.brokers.paper_broker import PaperBroker
    b = PaperBroker.read_only()
    svc = market_data.get_service()
    cash = float(b.get_available_capital())
    positions = []
    for sym, qty in b.state["holdings"].items():
        if qty <= 0:
            continue
        try:
            q = svc.get_quote(sym).to_dict()
        except Exception as e:
            q = {"price": None, "freshness": "unavailable", "source_ts": None, "provider": "unknown", "error": str(e)}
        usable = portfolio_analytics.is_usable_quote(q)
        px = float(q["price"]) if usable else None
        ccy = portfolio_analytics.resolve_symbol_currency(sym, q)
        avg = b.get_avg_entry_price(sym)
        val = qty * px if px is not None else None
        positions.append({"symbol": sym, "currency": ccy, "quantity": qty, "avg_entry": avg, "price": px,
                          "market_value": val, "unrealized_pnl": (px - avg) * qty if px and avg else None,
                          "quote_freshness": q["freshness"], "quote_source_ts": q.get("source_ts"),
                          "quote_provider": q.get("provider")})

    if not positions:
        meta = {"currency": None, "equity": cash, "equity_available": True, "incomplete": False,
                "equity_reason": None,
                "cash_currency_note": "Paper cash is unitless until a position is opened."}
        return b, positions, meta

    priced = [p for p in positions if p["market_value"] is not None]
    unpriced = [p["symbol"] for p in positions if p["market_value"] is None]
    held_ccys = sorted({p["currency"] for p in positions if p["currency"]})
    unknown_priced = [p["symbol"] for p in priced if not p["currency"]]

    if len(held_ccys) > 1:
        meta = {"currency": None, "equity": None, "equity_available": False, "incomplete": False,
                "equity_reason": ("Holdings are in more than one currency (" + ", ".join(held_ccys)
                                  + ") and this workstation does not convert currencies, so they cannot be added up."),
                "cash_currency_note": "Paper cash has no currency of its own; equity is unavailable for mixed-currency holdings."}
    elif not priced:
        meta = {"currency": held_ccys[0] if len(held_ccys) == 1 else None, "equity": None,
                "equity_available": False, "incomplete": True,
                "equity_reason": "No usable quote for held position(s): " + ", ".join(unpriced[:10]) + ".",
                "cash_currency_note": "Paper cash has no currency of its own; all holdings lack usable quotes."}
    elif unknown_priced:
        meta = {"currency": None, "equity": None, "equity_available": False, "incomplete": False,
                "equity_reason": "The quote provider did not report a currency for: " + ", ".join(unknown_priced[:10]) + ".",
                "cash_currency_note": "Paper cash has no currency of its own."}
    else:
        ccy = held_ccys[0]
        eq = cash + sum(p["market_value"] for p in priced)
        reason = (f"Partial equity in {ccy}: excluded unpriced/stale holding(s): {', '.join(unpriced[:10])}."
                  if unpriced else None)
        meta = {"currency": ccy, "equity": eq, "equity_available": True, "incomplete": bool(unpriced),
                "equity_reason": reason,
                "cash_currency_note": f"Paper cash has no currency of its own; counted in {ccy} alongside holdings."}
    return b, positions, meta


def _portfolio_snapshot():
    b, positions, meta = _portfolio_snapshot_context()
    return b, positions, meta["equity"]


@bp.get("/portfolio")
def portfolio():
    b, positions, meta = _portfolio_snapshot_context()
    equity = meta["equity"]
    from trading.trade_log import count_trades_today
    return jsonify({"kind": "PAPER (simulated) -- not a real account", "cash": b.get_available_capital(),
                    "starting_cash_config": config.PAPER_STARTING_CASH, "positions": positions,
                    "cost_pct": config.PAPER_TRANSACTION_COST_PCT,
                    "currency": meta["currency"], "equity_estimate": equity,
                    "equity_available": meta["equity_available"], "incomplete": meta["incomplete"],
                    "equity_reason": meta["equity_reason"],
                    "cash_currency_note": meta["cash_currency_note"],
                    "equity_note": meta["equity_reason"] or "Positions with no usable quote or mixed currencies are never summed.",
                    "trades_today": count_trades_today(), "retrieved_ts": market_data.datetime.now(market_data.timezone.utc).isoformat(),
                    "live_account": {"connected_via_this_ui": False,
                                     "message": "Real broker balances are not displayed here. Live orders use the separate, gated classic flow."}})


@bp.get("/portfolio/backup")
@_wl_route()
def portfolio_backup_download():
    import json as _json
    from flask import Response
    payload = portfolio_backup.export(include_workstation=False, include_trading=True)
    data = _json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    day = json_store_day()
    hdrs = {"Content-Disposition": f'attachment; filename="workstation-trading-backup-{day}.json"',
            "X-Content-Type-Options": "nosniff"}
    if payload.get("warnings"):
        warn_hdr = "; ".join(str(w) for w in payload["warnings"]).replace("\r", " ").replace("\n", " ")
        hdrs["X-Backup-Warning"] = security.redact(warn_hdr[:500])
    return Response(data, mimetype="application/json", headers=hdrs)


@bp.get("/portfolio/trade-log.csv")
@_wl_route()
def portfolio_trade_log_csv():
    from itertools import chain
    from flask import Response
    if set(request.args) - {"raw"}:
        return _err("invalid_input", "Unsupported query parameter for trade log download.", 400)
    raw_flag = (request.args.get("raw") or "").strip().lower()
    if raw_flag not in ("", "0", "1", "true", "false"):
        return _err("invalid_input", "raw must be 1/true or 0/false.", 400)
    is_raw = raw_flag in ("1", "true")
    gen = portfolio_backup.stream_trade_log_csv(raw=is_raw)
    try:
        first = next(gen, b"")
    except Exception:
        gen.close()
        raise
    day = json_store_day()
    fname = f"trade-log-raw-{day}.csv" if is_raw else f"trade-log-{day}.csv"
    return Response(chain([first], gen), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"',
                             "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- portfolio intelligence (Sprint 5; read-only)
@bp.get("/portfolio/analytics")
def portfolio_analytics_route():
    """Read-only analytics of the paper portfolio. Never creates or changes the portfolio, never places orders.
    Rate limited because a cold request can download up to 31 daily histories (holdings + benchmark)."""
    import portfolio_analytics
    if len(request.query_string or b"") > 200:
        raise _Bad("Query string too long.")
    try:
        params = portfolio_analytics.parse_params(request.args)
    except portfolio_analytics.AnalyticsError as e:
        return _err("invalid_input", str(e), 400)
    limited = check_rate("portfolio_analytics")
    if limited:
        return limited
    return jsonify(portfolio_analytics.get_analytics(params))


@bp.post("/paper/reset")
@state_changing
@rate_limited
def paper_reset():
    body = _json_body()
    raw_cash = body.get("starting_cash")
    if isinstance(raw_cash, bool):
        raise _Bad("starting_cash must be a number")
    try:
        cash = float(raw_cash)
    except (TypeError, ValueError):
        raise _Bad("starting_cash must be a number")
    if not math.isfinite(cash) or not (1 <= cash <= 1e12) or body.get("confirm") is not True:
        raise _Bad("starting_cash must be between 1 and 1e12 and confirm must be true")
    from trading.brokers.paper_broker import PaperBroker
    # One atomic replace under the portfolio lock (was: remove, then re-create -- a concurrent order could
    # re-create the old portfolio in between, or this reset could load a default-cash file instead).
    PaperBroker.reset(starting_cash=cash)
    return jsonify({"ok": True, "starting_cash": cash})


@bp.post("/paper/order")
@state_changing
@rate_limited
def paper_order():
    from trading import risk_manager, trade_log
    body = _json_body()
    raw, inst = _symbol(body)
    side = _opt_str(body, "side", "").upper()
    qty = _strict_int(body.get("quantity"), "quantity")
    if side not in ("BUY", "SELL") or qty <= 0 or body.get("confirm") is not True:
        raise _Bad("side must be BUY or SELL, quantity positive, and confirm must be true")
    import portfolio_analytics
    svc = market_data.get_service()
    held_quotes = {}      # currencies of the other holdings: fetched outside the lock, and before the fill price so it stays fresh
    if side == "BUY":
        from trading.brokers.paper_broker import PaperBroker
        held_quotes = portfolio_analytics.fetch_held_quote_currencies(
            PaperBroker.read_only().state["holdings"], inst.yahoo_symbol, svc=svc, target_symbol=raw,
        )
    q = svc.get_quote(raw, force=True)
    if side == "BUY":
        quote_err = market_data.validate_quote_for_buy(q)
        if quote_err is not None:
            px_log = q.price if isinstance(q.price, (int, float)) else 0.0
            trade_log.log_trade(ticker=inst.yahoo_symbol, action=side, mode="paper", broker="paper",
                                predicted_pct_change=0.0, current_price=px_log, predicted_price=px_log,
                                quantity=qty, order_value=qty * px_log, status="BLOCKED", message=quote_err)
            return _err("no_fresh_quote", quote_err, 409)
        target_ccy = portfolio_analytics.verified_quote_currency(q)
    else:
        if (q.price is None or not math.isfinite(q.price) or q.price <= 0
                or q.freshness in ("unavailable", "stale")
                or "served_cached_during_outage" in q.quality_flags):
            return _err("no_fresh_quote", f"No usable quote ({q.freshness}); a simulated order needs a current price. "
                        f"{q.error or ''}", 409)
        target_ccy = portfolio_analytics.resolve_symbol_currency(raw, q.to_dict(), inst=inst)
    market, price_note = market_data.fill_basis(q)      # before the fill: an error must not follow a filled order
    b = _broker()
    audit_warning = None
    # Admission is one critical section (the quotes were fetched above, outside it): daily-cap check, risk
    # validation against the CURRENT cash/holdings, fill and audit row cannot interleave with another order.
    with b.transaction():
        if side == "BUY":
            conflict = portfolio_analytics.paper_buy_currency_conflict(
                raw, inst.yahoo_symbol, target_ccy, b.state["holdings"], held_quotes,
            )
            if conflict is not None:
                code, msg = conflict
                trade_log.log_trade(ticker=inst.yahoo_symbol, action=side, mode="paper", broker="paper",
                                    predicted_pct_change=0.0, current_price=q.price, predicted_price=q.price,
                                    quantity=qty, order_value=qty * q.price, status="BLOCKED", message=msg)
                return _err(code, msg, 409)
        try:
            risk_manager.check_daily_trade_limit()
            held = b.get_position(inst.yahoo_symbol)
            if side == "BUY":
                risk_manager.check_paper_buy_limits(b, inst.yahoo_symbol, q.price, qty, held_quotes, refuse_on_exit_trigger=True)
            risk_manager.validate_order(qty, q.price, b.get_available_capital(), action=side, held_quantity=held)
        except (risk_manager.RiskLimitError, ValueError) as e:
            trade_log.log_trade(ticker=inst.yahoo_symbol, action=side, mode="paper", broker="paper",
                                predicted_pct_change=0.0, current_price=q.price, predicted_price=q.price,
                                quantity=qty, order_value=qty * q.price, status="BLOCKED", message=str(e))
            return _err("risk_blocked", str(e), 422)
        res = b.place_order(inst.yahoo_symbol, side, qty, price=q.price)
        if res["status"] == "FILLED":
            res["message"] += " " + price_note
        try:
            trade_log.log_trade(ticker=inst.yahoo_symbol, action=side, mode="paper", broker="paper",
                                predicted_pct_change=0.0, current_price=q.price, predicted_price=q.price,
                                quantity=qty, order_value=res.get("cash_moved", qty * q.price), status=res["status"],
                                broker_order_id=res["broker_order_id"], message=res["message"])
        except (OSError, ValueError) as e:
            # The order outcome stands (a fill already happened): report it truthfully instead of a 500,
            # which would invite a retry that double-executes. The gap in the audit trail is stated.
            _log.error("paper order %s but the audit-log write failed: %s", res["status"],
                       security.redact(f"{type(e).__name__}: {e}"))
            audit_warning = (f"The order result is {res['status']}, but it could not be written to the audit log "
                             f"({type(e).__name__}). Today's trade count may be understated.")
    out = {"simulated": True, "currency": target_ccy, "result": res, "price_used": q.price, "market": market,
           "quote_freshness": q.freshness, "quote_source_ts": q.source_ts, "quote_provider": q.provider}
    if audit_warning:
        out["audit_log_warning"] = audit_warning
    return jsonify(out)


@bp.get("/risk")
def risk():
    import numpy as np
    from trading.trade_log import count_trades_today
    b, positions, meta = _portfolio_snapshot_context()
    equity = meta["equity"]
    svc = market_data.get_service()
    weights_valid = equity is not None and equity > 0 and not meta["incomplete"]
    for p in positions:
        p["weight_pct"] = (p["market_value"] / equity * 100) if weights_valid and p["market_value"] is not None else None
        try:
            bars = svc.get_history(p["symbol"], "1y")["bars"]
            c = np.array([x["c"] for x in bars])
            r = np.diff(c) / c[:-1]
            dd = (c / np.maximum.accumulate(c) - 1).min()
            p["vol_annualized_pct"] = float(r.std(ddof=1) * np.sqrt(252) * 100) if len(r) > 20 else None
            p["max_drawdown_1y_pct"] = float(dd * 100)
        except Exception:  # noqa: BLE001 - risk page must still render
            p["vol_annualized_pct"] = p["max_drawdown_1y_pct"] = None
    weights = [p["weight_pct"] for p in positions if p["weight_pct"] is not None]
    largest = max(weights) if (weights_valid and weights) else None
    cash_val = b.get_available_capital()
    return jsonify({"currency": meta["currency"], "equity_estimate": equity,
                    "equity_available": meta["equity_available"], "incomplete": meta["incomplete"],
                    "equity_reason": meta["equity_reason"], "cash": cash_val,
                    "cash_weight_pct": (cash_val / equity * 100) if weights_valid else None,
                    "largest_position_pct": largest,
                    "positions": positions,
                    "limits": {"max_position_pct_of_capital": config.MAX_POSITION_PCT * 100,
                               "max_order_value": config.MAX_ORDER_VALUE, "max_trades_per_day": config.MAX_TRADES_PER_DAY,
                               "stop_loss_pct": config.STOP_LOSS_PCT or None, "take_profit_pct": config.TAKE_PROFIT_PCT or None,
                               "max_portfolio_exposure_pct": config.MAX_PORTFOLIO_EXPOSURE_PCT or None,
                               "daily_loss_limit_pct": config.DAILY_LOSS_LIMIT_PCT or None},
                    "trades_today": count_trades_today(),
                    "note": "Paper portfolio only. Volatility and drawdown are trailing 1y, from adjusted daily closes."})


@bp.get("/risk/size")
def risk_size():
    import portfolio_analytics
    from trading import risk_manager
    raw, _ = _symbol()
    try:
        risk_pct, stop_pct = float(request.args["risk_pct"]), float(request.args["stop_pct"])
    except (KeyError, ValueError):
        raise _Bad("risk_pct and stop_pct (percent numbers) are required")
    if not (math.isfinite(risk_pct) and math.isfinite(stop_pct)) or not (0 < risk_pct <= 10 and 0 < stop_pct <= 50):
        raise _Bad("risk_pct must be in (0,10] and stop_pct in (0,50]")
    q = market_data.get_service().get_quote(raw)
    if not portfolio_analytics.is_usable_quote(q.to_dict()):
        return _err("no_quote", f"No positive usable quote available ({q.price}, {q.freshness}): {q.error or ''}", 409)
    target_ccy = portfolio_analytics.resolve_symbol_currency(raw, q.to_dict())
    if not target_ccy:
        return _err("unknown_currency", f"Currency could not be determined for {raw}.", 409)
    b, positions, meta = _portfolio_snapshot_context()
    equity = meta["equity"]
    held_map = {p["symbol"]: (p.get("currency") or portfolio_analytics.resolve_symbol_currency(p["symbol"])) for p in positions}
    unknown_held = [sym for sym, ccy in held_map.items() if not ccy]
    if unknown_held:
        return _err("unknown_currency",
                    f"Currency could not be determined for held position(s): {', '.join(unknown_held[:10])}.", 409)
    held_ccys = sorted({ccy for ccy in held_map.values() if ccy})
    if len(held_ccys) > 1:
        return _err("mixed_currency", f"Holdings are in more than one currency ({', '.join(held_ccys)}) and cannot be sized together without FX conversion.", 409)
    if held_ccys and held_ccys[0] != target_ccy:
        return _err("mixed_currency", f"Cannot size {raw} ({target_ccy}) against existing {held_ccys[0]} holdings without FX conversion.", 409)
    if equity is None or meta["incomplete"]:
        return _err("equity_unavailable", "Portfolio equity is unavailable or incomplete for position sizing.", 409)
    denom = q.price * stop_pct / 100
    by_risk = int(max(0.0, equity) * risk_pct / 100 // denom) if denom > 0 else 0
    cap = risk_manager.compute_order_quantity(max(0.0, b.get_available_capital()), q.price)
    out = {"currency": target_ccy, "price": q.price, "quote_freshness": q.freshness, "equity": equity,
           "quantity_by_risk": by_risk, "quantity_cap_by_limits": cap, "suggested_quantity": max(0, min(by_risk, cap)),
           "formula": "floor(equity * risk% / (price * stop%)), then capped by MAX_POSITION_PCT / MAX_ORDER_VALUE / cash"}
    if not positions:
        out["cash_currency_note"] = f"Paper cash is unitless; sizing assumes cash is denominated in {target_ccy}."
    return jsonify(out)


# ---------------------------------------------------------------- settings (read-only)
@bp.get("/settings")
def settings():
    c = config
    broker_allowed = c.is_broker_market_data_allowed()
    return jsonify({
        "editable_in": ".env (restart required). Secrets are never shown or editable here.",
        "data": {"sources": ["yahoo (yfinance)", "upstox (NSE/BSE quotes, needs daily token)", "groww (history fallback)"],
                 "upstox_configured": bool(broker_allowed and c.UPSTOX_CLIENT_ID), "groww_configured": bool(broker_allowed and (c.GROWW_ACCESS_TOKEN or c.GROWW_API_KEY)),
                 "broker_feeds_allowed_on_host": broker_allowed,
                 "broker_feed_note": None if broker_allowed else "Upstox and Groww broker feeds are disabled on public production hosts (local-only).",
                 "quote_ttl_seconds": c.QUOTE_TTL_SECONDS, "history_ttl_seconds": c.HISTORY_TTL_SECONDS,
                 "live_max_age_seconds": c.LIVE_MAX_AGE_SECONDS},
        "models": {"lookback": c.LOOKBACK_WINDOW, "lstm_target": c.LSTM_PREDICTION_TARGET, "lstm_units": c.LSTM_UNITS,
                   "lstm_epochs": c.LSTM_EPOCHS, "train_test_split": c.TRAIN_TEST_SPLIT, "seed": c.RANDOM_SEED,
                   "ensemble_weights": c.ENSEMBLE_WEIGHTS, "llm_weight_note": c.LLM_WEIGHT_NOTE,
                   "forecasting_enabled_on_host": c.is_forecasting_enabled(),
                   "forecasting_note": "Experimental Model Lab metrics only; models have not outperformed naive baselines." if c.is_forecasting_enabled() else c.FORECASTING_DISABLED_MESSAGE},
        "risk": {"max_position_pct": c.MAX_POSITION_PCT * 100, "max_order_value": c.MAX_ORDER_VALUE,
                 "max_trades_per_day": c.MAX_TRADES_PER_DAY, "paper_starting_cash": c.PAPER_STARTING_CASH},
        "trading": {"mode": "paper", "live_trading_enabled_in_env": bool(c.ENABLE_LIVE_TRADING),
                    "live_token_configured": bool(c.WEBAPP_LIVE_TRADING_TOKEN)},
        "ai": {"providers": [{"id": p["id"], "key_env": p["key_env"], "model_env": p["model_env"],
                              "key_configured": p["state"] != "missing_key", "model": p["model"]}
                             for p in providers.get_registry().statuses()]},
        "news": {"feeds_configured": len(news_feed.configured_feeds()), "env": "NEWS_FEEDS"}})


# ---------------------------------------------------------------- authentication
@bp.get("/auth/status")
def auth_status():
    from webapp import app as webapp_app
    return jsonify({
        "auth_enabled": webapp_app._is_auth_enabled(),
        "authenticated": webapp_app._is_authenticated(),
        "user": session.get("user") if session.get("authenticated") else None,
        "csrf_token": csrf_token(),
    })


@bp.post("/auth/login")
def api_auth_login():
    from webapp import app as webapp_app
    rate_resp = check_login_rate()
    if rate_resp:
        return rate_resp
    body = _json_body()
    username = _opt_str(body, "username", "").strip()
    password = _opt_str(body, "password", "")

    configured_user = getattr(config, "WEBAPP_ADMIN_USERNAME", "admin")
    auth_ok, auth_err = webapp_app._admin_auth_state()
    if not auth_ok:
        return _err("misconfigured", auth_err, 503)

    if username == configured_user and webapp_app._verify_admin_password(password):
        session.clear()
        session["authenticated"] = True
        session["user"] = username
        session.permanent = True
        new_token = secrets.token_hex(32)
        session["csrf_token"] = new_token
        return remember_device(jsonify({"status": "ok", "authenticated": True, "user": username, "csrf_token": new_token}))
    return _err("unauthorized", "Invalid username or password.", 401)


@bp.post("/auth/logout")
def api_auth_logout():
    session.clear()
    return jsonify({"status": "ok", "authenticated": False})
