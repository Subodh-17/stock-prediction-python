"""
webapp/app.py
--------------
A Flask website for the Stock Prediction Research Workstation -- a browser
front end for exactly the same pipeline.py / trading modules the CLI
(main.py, trade.py) already uses. Nothing about the underlying prediction
or trading logic is duplicated or reimplemented here; this file only adds
routes, templates, and request/response handling on top of already-tested
code.

SECURITY NOTES (read before exposing this beyond your own machine):
  - Binds to 127.0.0.1 (localhost only) by default. This app can execute
    REAL trades only when ENABLE_LIVE_TRADING=true and live-trading token
    checks pass; authentication (WEBAPP_AUTH_ENABLED) defaults ON in production.
  - Flask's debug mode (interactive in-browser debugger) is OFF by default
    and should stay off in any environment where live trading could be
    enabled -- Werkzeug's debugger is a known code-execution risk if ever
    reachable by anyone other than you.
  - The live-trade confirmation flow never uses Python's input() (which
    would hang or crash in a web request with no attached terminal).
    Instead: /trade/confirm shows the exact order and requires typing the
    same confirmation phrase the CLI uses into a form field, plus a
    same-origin token minted for that specific page load. Both are
    validated server-side in /trade/execute before any order is placed.

Run with:
    python webapp/app.py
Then open http://127.0.0.1:5000
"""

import base64
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

import datetime
from flask import g, Flask, render_template, request, redirect, url_for, session, Response, jsonify
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import config
import logging_utils
import export_utils
import backtest as backtest_mod
from data_loader import InsufficientDataError
from data_sources.base import DataSourceError
import ensemble
from ensemble import AllModelsFailedError
from trading.trade_executor import execute_trade_decision, CONFIRMATION_PHRASE
from trading.signal_generator import generate_signal
from trading import order_ledger
from webapp.cosmic_api import bp as cosmic_bp
from webapp.api_v2 import bp as api_v2_bp, safe_request_json, CSRF_BODY_TOKEN_MAX_BYTES
import forecast_service
import perf
import portfolio_backup
import workstation_backup

log = logging_utils.get_logger("webapp")
access_log = logging_utils.get_logger("access")

app = Flask(__name__)
# `or`, not a getenv default: a BLANK value (copied from .env.example) is "" and used to leave Flask
# with no secret key, so every page returned 500.
app.secret_key = os.getenv("WEBAPP_SECRET_KEY") or secrets.token_hex(32)
# Explicit (Flask's own defaults are already reasonable, but stated
# explicitly here rather than relying on them staying that way):
# HTTPONLY blocks any client-side JS from reading the session cookie at
# all; SAMESITE=Lax blocks it being sent on cross-site requests. SECURE is
# deliberately left off -- this app binds to plain http://127.0.0.1, not
# https://, so a Secure-flagged cookie would just never be sent at all.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(getattr(config, "WEBAPP_COOKIE_SECURE", False))
app.permanent_session_lifetime = datetime.timedelta(seconds=int(getattr(config, "WEBAPP_SESSION_LIFETIME_SECONDS", 43200)))

# Request-size cap. Every route here takes a short form post or a small JSON
# body -- nothing legitimately exceeds a few kilobytes. Without a cap, a
# single large POST can make the server buffer it in memory; Flask converts
# anything over this into a 413, handled below. This application has NO
# file-upload routes at all -- there is no multipart handling anywhere -- so
# this size cap is the entirety of its upload attack surface. A test asserts
# that this stays true (tests/test_hardening.py), so adding an upload route
# later trips it and forces proper extension/size/traversal handling.
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("WEBAPP_MAX_CONTENT_LENGTH_BYTES", 256 * 1024))

if config.is_production():
    # Only the last WEBAPP_PROXY_HOPS addresses of X-Forwarded-For were written by the host's own proxies; anything before
    # them is whatever the client sent. X-Forwarded-Prefix is not trusted: neither Render nor Vercel sets it.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=config.WEBAPP_PROXY_HOPS, x_proto=1, x_host=1)


@app.after_request
def _security_headers(response):
    """
    Conservative headers appropriate for a self-contained local tool.

    Content-Security-Policy is deliberately permissive about inline styles
    and data: images -- the results page embeds its charts as
    <img src="data:image/png;base64,...">, and the templates carry inline
    style attributes, so a strict policy would visibly break the UI. It
    still blocks the things that matter here: no external script sources, no
    framing, no object embedding.
    """
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    # 'same-origin' preserves full external referrer privacy while ensuring same-origin
    # HTML <form method="POST"> submissions send a real tuple Origin instead of 'null'.
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
    )
    # Never let a browser or proxy cache a page containing prediction state
    # or a live-trade confirmation.
    response.headers.setdefault("Cache-Control", "no-store")
    if config.is_production():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


@app.errorhandler(HTTPException)
def _http_error(e):
    """API callers always get JSON; pages keep HTML."""
    if e.code is None or e.code < 400:
        return e
    if request.path.startswith("/api/"):
        resp = jsonify({"error": e.name.lower().replace(" ", "_"), "message": e.description or e.name})
        resp.status_code = e.code
        if getattr(e, "valid_methods", None):
            resp.headers["Allow"] = ", ".join(e.valid_methods)
        return resp
    message = {404: "Page not found.", 413: "That request was too large to process.",
               500: "Something went wrong on the server."}.get(e.code)
    return (render_template("error.html", message=message), e.code) if message else e


# ---------------------------------------------------------------------------
# CSRF protection.
#
# This app is session/cookie-authenticated for its browser routes (the
# live-trading gate lives in the session, per `_operator_is_authenticated`),
# which is exactly the authentication model CSRF targets: a browser that
# already holds this app's session cookie can be made to fire a same-origin
# request from an attacker-controlled page, and the cookie goes along for
# the ride automatically. SESSION_COOKIE_SAMESITE="Lax" (set above) already
# blocks cross-site POST navigations in modern browsers, but that is a
# browser-version-dependent mitigation, not a guarantee -- so every
# state-changing browser route additionally requires an explicit,
# session-bound token, checked in constant time.
#
# Every GET stays completely unaffected. The only exemptions (see
# `_enforce_csrf`) are: a valid API key (no ambient browser credential), and
# the legacy stateless compute API (/api/predict, /api/signal, /api/backtest)
# when the caller presents NO session state at all -- a cookie-less curl
# script gains nothing from a forged browser request. Once a caller holds a
# session (a CSRF token was issued or it is authenticated, which matters when
# WEBAPP_AUTH_ENABLED gates /api/* on the session) it must send the token like
# every other state-changing request. /api/v2 POSTs always require it
# (`api_v2.state_changing`). Pinned by tests/test_csrf_contract.py.
# ---------------------------------------------------------------------------
def _get_csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["csrf_token"] = token
    return token


def _same_secret(a: str, b: str) -> bool:
    """compare_digest raises TypeError on non-ASCII str, which would turn a bad credential into a 500."""
    return secrets.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


def _csrf_token_valid(submitted) -> bool:
    expected = session.get("csrf_token")
    if not expected or not submitted:
        return False
    return _same_secret(str(submitted), str(expected))


@app.context_processor
def _inject_csrf_token():
    # Makes `csrf_token()` callable from every template without each route
    # having to pass it explicitly.
    return {"csrf_token": _get_csrf_token}


def _has_valid_api_key() -> bool:
    api_key = request.headers.get("X-API-Key")
    if not api_key:
        auth_hdr = request.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            api_key = auth_hdr[7:].strip()
    cfg_key = getattr(config, "WEBAPP_API_KEY", "") or os.getenv("WEBAPP_API_KEY", "")
    if cfg_key and api_key and _same_secret(api_key, cfg_key):
        return True
    return False


def _admin_auth_state() -> tuple[bool, str]:
    """Return (configured_ok, error_message) for admin password verification."""
    pwd_hash = getattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", "") or os.getenv("WEBAPP_ADMIN_PASSWORD_HASH", "")
    plain = getattr(config, "WEBAPP_ADMIN_PASSWORD", "") or os.getenv("WEBAPP_ADMIN_PASSWORD", "")
    if pwd_hash:
        if not config.is_valid_password_hash(pwd_hash):
            log.error("WEBAPP_ADMIN_PASSWORD_HASH is malformed; refusing login (fail-closed 503).")
            return False, (
                "Authentication is misconfigured: WEBAPP_ADMIN_PASSWORD_HASH is malformed. "
                "Server access is locked (fail-closed)."
            )
        return True, ""
    if plain:
        return True, ""
    return False, (
        "Authentication is enabled, but no administrator password or password hash "
        "has been configured. Server access is locked (fail-closed)."
    )


def _verify_admin_password(candidate_password: str) -> bool:
    pwd_hash = getattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", "") or os.getenv("WEBAPP_ADMIN_PASSWORD_HASH", "")
    if pwd_hash:
        try:
            return check_password_hash(pwd_hash, candidate_password)
        except Exception:
            return False
    plain = getattr(config, "WEBAPP_ADMIN_PASSWORD", "") or os.getenv("WEBAPP_ADMIN_PASSWORD", "")
    if plain:
        return _same_secret(candidate_password, plain)
    return False


def _is_auth_enabled() -> bool:
    return config.is_auth_enabled_in_env()


def _is_authenticated() -> bool:
    if not _is_auth_enabled():
        return True
    if _has_valid_api_key():
        return True
    return bool(session.get("authenticated"))


def _extract_csrf_token() -> str:
    hdr = request.headers.get("X-CSRF-Token") or request.headers.get("X-CSRFToken")
    if hdr:
        return hdr
    if request.form and "csrf_token" in request.form:
        return request.form.get("csrf_token")
    # Capped: this runs before auth and rate limiting, so a large body is never scanned just to look for a token.
    json_data = safe_request_json(silent=True, max_bytes=CSRF_BODY_TOKEN_MAX_BYTES)
    if isinstance(json_data, dict) and "csrf_token" in json_data:
        raw_tok = json_data.get("csrf_token")
        return raw_tok if isinstance(raw_tok, str) else ""
    return ""


_AUTH_EXEMPT_ROUTES = (
    "/login",
    "/logout",
    "/api/v2/auth/login",
    "/api/v2/auth/logout",
    "/api/v2/auth/status",
    "/api/health",
    "/api/ready",
)


@app.before_request
def _perf_start():
    g._perf_t0 = time.perf_counter()
    given = request.headers.get("X-Request-ID", "")
    g.request_id = given if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", given) else uuid.uuid4().hex


@app.after_request
def _perf_end(resp):
    t0 = getattr(g, "_perf_t0", None)
    if t0 is not None and request.endpoint and request.endpoint != "static":
        ms = (time.perf_counter() - t0) * 1000
        perf.record(f"http.{request.endpoint}", ms)
        # Path only: a query string or body can hold private values. %r stops a crafted path from faking a log line.
        access_log.info("%s %r %s %.0fms request_id=%s", request.method, request.path, resp.status_code, ms, g.request_id)
    if getattr(g, "request_id", None):
        resp.headers["X-Request-ID"] = g.request_id
    return resp


@app.before_request
def _throttle_expensive_legacy():
    """Legacy endpoints that train models (/predict, /api/predict, /api/backtest, ...) used to be unthrottled and,
    for /api/*, unauthenticated. They now share the per-IP limiter used by /api/v2."""
    if request.method == "POST" and not request.path.startswith("/api/v2") and (
            request.path.startswith("/api/") or request.path in ("/predict", "/backtest")):
        from webapp.api_v2 import check_rate
        return check_rate("legacy:" + request.path)
    return None


def _effective_port(scheme: str, port):
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _origin_parts(value: str):
    """(scheme, host, port) with the default port filled in, or None unless `value` is exactly scheme://host[:port]."""
    try:
        u = urlparse(value.strip())
        port = u.port
    except ValueError:
        return None
    host = (u.hostname or "").lower().rstrip(".")
    if (u.scheme not in ("http", "https") or not host or u.username is not None or u.password is not None
            or u.path not in ("", "/") or u.params or u.query or u.fragment):
        return None
    return u.scheme, host, _effective_port(u.scheme, port)


def _cors_origin_match(origin: str, host: str, scheme: str = None) -> str:
    """'exact', 'wildcard' (a bare "*", never given credentials) or '' for *origin*. It must have the scheme, host and port
    of the request itself or of an entry in CORS_ALLOWED_ORIGINS; an entry without a scheme means https."""
    if not origin:
        return "exact"
    got = _origin_parts(origin)
    if got is None:
        return ""
    if got == _origin_parts(f"{scheme or got[0]}://{(host or '').strip()}"):
        return "exact"
    star = False
    for entry in os.getenv("CORS_ALLOWED_ORIGINS", "").split(","):
        entry = entry.strip()
        if entry == "*":
            star = True
            continue
        want = _origin_parts(entry if "://" in entry else f"https://{entry}")
        if want is None:
            continue
        if got == want:
            return "exact"
        # Subdomain wildcards are an explicit opt-in ("https://*.example.com"). No implicit vercel.app rule.
        if want[1].startswith("*.") and (got[0], got[2]) == (want[0], want[2]) and (
                got[1].endswith(want[1][1:]) or got[1] == want[1][2:]):
            return "exact"
    return "wildcard" if star else ""


def is_origin_allowed(origin: str, host: str, scheme: str = None) -> bool:
    return bool(_cors_origin_match(origin, host, scheme))


def site_scheme() -> str:
    """Production is reached over https only (the host redirects http), whatever the proxy headers say."""
    return "https" if config.is_production() else request.scheme


@app.before_request
def _handle_cors_preflight():
    if request.method == "OPTIONS":
        origin = request.headers.get("Origin")
        match = _cors_origin_match(origin, request.host, site_scheme()) if origin else ""
        if match:
            res = Response(status=204)
            res.headers["Access-Control-Allow-Origin"] = origin if match == "exact" else "*"
            if match == "exact":
                res.headers["Access-Control-Allow-Credentials"] = "true"
            res.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRF-Token, X-CSRFToken, Authorization"
            res.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            res.headers["Access-Control-Max-Age"] = "86400"
            return res


@app.after_request
def _add_cors_headers(response):
    response.vary.add("Origin")
    origin = request.headers.get("Origin")
    match = _cors_origin_match(origin, request.host, site_scheme()) if origin else ""
    if match:
        response.headers["Access-Control-Allow-Origin"] = origin if match == "exact" else "*"
        if match == "exact":
            response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRF-Token, X-CSRFToken, Authorization"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


@app.before_request
def _enforce_csrf():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    # Cross-origin protection: reject mismatching Origin on state-changing requests
    origin = request.headers.get("Origin")
    if origin and not is_origin_allowed(origin, request.host, site_scheme()):
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "csrf", "message": "Cross-origin request refused."}), 403
        return render_template("error.html", message="Cross-origin request refused."), 403

    # Programmatic API client using a valid API key has no ambient browser session to exploit
    if _has_valid_api_key():
        return None

    # Let _enforce_auth() return 401/redirect first for unauthenticated callers on protected endpoints
    if _is_auth_enabled() and request.path not in _AUTH_EXEMPT_ROUTES and not request.path.startswith("/static/") and not _is_authenticated():
        return None

    # Legacy stateless compute API called without any session cookie / ambient state
    if request.path in ("/api/predict", "/api/signal", "/api/backtest"):
        if not session.get("csrf_token") and not session.get("authenticated"):
            return None

    submitted = _extract_csrf_token()
    if not _csrf_token_valid(submitted):
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "csrf", "message": "Missing or invalid CSRF token."}), 403
        return render_template(
            "error.html",
            message="Your session expired or this form was submitted from somewhere "
                    "unexpected, so it was rejected for your protection. Go back and "
                    "resubmit the form.",
        ), 403
    return None


@app.before_request
def _enforce_auth():
    if not _is_auth_enabled():
        return None
    if request.path.startswith("/static/"):
        return None
    if request.path in _AUTH_EXEMPT_ROUTES:
        return None

    if not _is_authenticated():
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "unauthorized", "message": "Authentication required. Please log in or provide a valid API key."}), 401
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
    return None


# ---------------------------------------------------------------------------
# In-memory result store.
# This is a local, single-user tool (same trust model as the CLI it wraps),
# so a simple in-process dict keyed by a UUID in the session cookie is
# enough -- no database needed. Capped so a long-running dev server doesn't
# grow unbounded if left open for many predictions.
# ---------------------------------------------------------------------------
_RESULTS_CACHE = {}
_MAX_CACHE_ENTRIES = 20


_RESULTS_LOCK = threading.Lock()


def _store_result(payload: dict) -> str:
    result_id = uuid.uuid4().hex
    with _RESULTS_LOCK:         # written from the background worker, read/evicted from request threads
        _RESULTS_CACHE[result_id] = payload
        if len(_RESULTS_CACHE) > _MAX_CACHE_ENTRIES:
            oldest_key = min(_RESULTS_CACHE, key=lambda k: _RESULTS_CACHE[k]["created_at"])
            del _RESULTS_CACHE[oldest_key]
    return result_id


def _get_cached_result():
    result_id = session.get("result_id")
    if not result_id:
        return None
    with _RESULTS_LOCK:
        return _RESULTS_CACHE.get(result_id)


# ---------------------------------------------------------------------------
# Live-trading authentication.
#
# Everything else in this app is read-only analysis, so it keeps the CLI's
# trust model (localhost, single user). The live-trading routes are the one
# exception: they can move real money, so they require a shared secret that
# only the operator knows, on top of every gate that was already there
# (ENABLE_LIVE_TRADING in .env, the per-page session token, and the typed
# confirmation phrase).
#
# FAIL-CLOSED: with no WEBAPP_LIVE_TRADING_TOKEN configured -- the default --
# the live routes refuse outright. Live trading over HTTP therefore takes
# two independent, deliberate operator actions (ENABLE_LIVE_TRADING=true AND
# setting a token), neither of which any request to this app can perform.
#
# This is deliberately the smallest thing that actually holds rather than a
# full user/session/password system: adding real accounts would mean a user
# store, password hashing, and a login flow, which is a much larger change
# to a single-user local tool than the risk warrants. The tradeoff and its
# limits are documented in README.md's "Live trading safeguards" section.
# ---------------------------------------------------------------------------
def _live_trading_auth_state() -> tuple:
    """
    Returns (is_available, reason_if_not). `is_available` is True only when
    live trading is both enabled AND protected by an adequately long shared
    secret. The reason string is safe to show a user -- it never contains
    the token or any part of it.
    """
    if not config.ENABLE_LIVE_TRADING:
        return False, ("Live trading is disabled. Set ENABLE_LIVE_TRADING=true in your "
                       ".env file to enable it -- this is a deliberate step separate "
                       "from anything in this web form, by design.")
    token = config.WEBAPP_LIVE_TRADING_TOKEN
    if not token:
        return False, ("Live trading is enabled in .env but no WEBAPP_LIVE_TRADING_TOKEN "
                       "is set, so the live-trading routes are refusing to run. Set a "
                       "long random value for WEBAPP_LIVE_TRADING_TOKEN in .env and "
                       "restart the server.")
    if len(token) < config.WEBAPP_LIVE_TRADING_TOKEN_MIN_LENGTH:
        return False, (f"WEBAPP_LIVE_TRADING_TOKEN is shorter than the required "
                       f"{config.WEBAPP_LIVE_TRADING_TOKEN_MIN_LENGTH} characters, so it "
                       f"isn't providing meaningful protection. Live trading is refused "
                       f"until it is replaced with a longer random value.")
    return True, None


def _operator_is_authenticated() -> bool:
    """
    True when this session has already presented the correct shared secret.
    The secret itself is never stored in the session -- only the fact that
    it was verified.
    """
    return bool(session.get("live_trading_authenticated"))


def _check_operator_secret(submitted: str) -> bool:
    """
    Constant-time comparison of a submitted secret against the configured
    one. secrets.compare_digest avoids leaking how many leading characters
    matched via response timing.
    """
    expected = config.WEBAPP_LIVE_TRADING_TOKEN
    if not expected or not submitted:
        return False
    return _same_secret(str(submitted), str(expected))


# ---------------------------------------------------------------------------
# Live-order confirmations (server-side, single use, expiring).
#
# The confirmation that /trade issues used to live only in Flask's signed COOKIE session. Popping it there
# changes only the cookie in the response, so a resubmission carrying the earlier cookie (a double-click, a
# second tab, a "resend form?" after a timeout) presented a still-valid token and could place a second real
# order; it also never expired, survived a wrong-phrase cancellation, and executed whatever prediction the
# session showed at submit time rather than the one that was confirmed.
#
# Now the session holds only an opaque handle. This process keeps the authoritative record:
#   * bound to the browser session that requested it and to the exact order intent shown on the
#     confirmation page (result id, ticker, side, broker, reference price);
#   * valid for LIVE_CONFIRMATION_TTL_SECONDS and for ONE submission: claiming it is a single atomic
#     step under a lock, so two concurrent submissions cannot both pass;
#   * a newer confirmation from the same session supersedes any older one;
#   * it carries the idempotency key the order is submitted under (trading/order_ledger.py), so a replayed
#     confirmation reports the recorded outcome instead of submitting again.
# Records are in memory: a server restart invalidates outstanding confirmations (the user starts again),
# which is the safe direction. One worker process is assumed, as for the rest of the app.
# ---------------------------------------------------------------------------
_LIVE_CONFIRMATIONS = {}
_LIVE_CONFIRM_LOCK = threading.Lock()
_MAX_LIVE_CONFIRMATIONS = 200


def _live_clock() -> float:
    return time.time()


def _live_session_id() -> str:
    sid = session.get("live_session_id")
    if not sid:
        sid = secrets.token_hex(16)
        session["live_session_id"] = sid
    return sid


def _issue_live_confirmation(result_id: str, cached: dict, broker_name: str) -> str:
    now = _live_clock()
    ttl = config.LIVE_CONFIRMATION_TTL_SECONDS
    sid = _live_session_id()
    fe = cached["final_ensemble"]
    intent = {"result_id": result_id, "ticker": cached["ticker"], "action": generate_signal(fe)["action"],
              "broker": broker_name, "reference_price": float(fe["current_price"])}
    token = secrets.token_urlsafe(32)
    with _LIVE_CONFIRM_LOCK:
        for t, rec in list(_LIVE_CONFIRMATIONS.items()):
            if now - rec["issued_at"] > 2 * ttl:
                del _LIVE_CONFIRMATIONS[t]                      # long past use; replays now get the generic 403
            elif rec["session"] == sid and rec["state"] == "issued":
                rec["state"] = "superseded"
        _LIVE_CONFIRMATIONS[token] = {"session": sid, "intent": intent, "issued_at": now, "state": "issued",
                                      "idempotency_key": order_ledger.new_key()}
        while len(_LIVE_CONFIRMATIONS) > _MAX_LIVE_CONFIRMATIONS:
            del _LIVE_CONFIRMATIONS[min(_LIVE_CONFIRMATIONS, key=lambda t: _LIVE_CONFIRMATIONS[t]["issued_at"])]
    return token


def _live_confirmation_status(token, claim_as: str = None):
    """("ok"|"invalid"|"expired"|"superseded"|"used"|"cancelled", record copy or None).

    With `claim_as` ("used" or "cancelled"), a valid confirmation is consumed in the same locked step.
    """
    if not token:
        return "invalid", None
    now = _live_clock()
    sid = session.get("live_session_id")
    with _LIVE_CONFIRM_LOCK:
        rec = _LIVE_CONFIRMATIONS.get(str(token))
        if rec is None or not sid or not secrets.compare_digest(rec["session"], sid):
            return "invalid", None
        if rec["state"] == "issued" and now - rec["issued_at"] > config.LIVE_CONFIRMATION_TTL_SECONDS:
            rec["state"] = "expired"
        status = "ok" if rec["state"] == "issued" else rec["state"]
        if status == "ok" and claim_as:
            rec["state"] = claim_as
            rec["claimed_at"] = now
        return status, dict(rec, intent=dict(rec["intent"]))


def _live_confirmation_refusal(status: str, rec):
    """The page for a confirmation that cannot be used. Nothing is submitted on any of these paths."""
    if status == "expired":
        minutes = max(1, config.LIVE_CONFIRMATION_TTL_SECONDS // 60)
        return render_template("error.html", message=f"This live-trade confirmation has expired (it is valid for "
                                                     f"{minutes} minute(s)). No order was submitted. Start again "
                                                     f"from the results page."), 403
    if status == "superseded":
        return render_template("error.html", message="This confirmation was replaced by a newer one from this "
                                                     "session. No order was submitted for it."), 403
    if status in ("used", "cancelled"):
        if status == "cancelled":
            detail = "It was cancelled, so no order was submitted."
        else:
            try:
                order = order_ledger.get(rec["idempotency_key"])
            except order_ledger.LedgerError:
                order = None
            if order is None:
                detail = "No new order was submitted."
            else:
                detail = (f"The order it confirmed is recorded as {order['effective_state']}"
                          + (f" (broker order id {order['broker_order_id']})" if order.get("broker_order_id") else "")
                          + ". No new order was submitted.")
                if order["effective_state"] in (order_ledger.UNKNOWN, order_ledger.PENDING):
                    detail += " Check your broker account before trying again."
        return render_template("error.html", message=f"This confirmation was already used. {detail}"), 409
    return render_template("error.html", message="This confirmation link has expired or was already used. "
                                                 "Go back and try again."), 403


def _build_votes(result: dict) -> list:
    """
    Builds the data for the "vote strip" -- each model's individual
    direction, using the exact same threshold rule signal_generator.py uses
    for the final call, so the individual votes and the final badge are
    always consistent with each other.
    """
    final = result["final_ensemble"]
    current_price = final["current_price"]
    components = final["component_predictions"]
    votes = []

    def direction_for(predicted_price):
        pct = (predicted_price - current_price) / current_price * 100
        if pct >= config.BUY_THRESHOLD_PCT:
            return "BUY", pct
        elif pct <= config.SELL_THRESHOLD_PCT:
            return "SELL", pct
        return "HOLD", pct

    if "linear_regression" in components:
        d, pct = direction_for(components["linear_regression"])
        votes.append({"name": "Linear Reg.", "direction": d, "pct_change": pct})
    if "lstm" in components:
        d, pct = direction_for(components["lstm"])
        votes.append({"name": "LSTM", "direction": d, "pct_change": pct})

    direction_map = {"up": "BUY", "down": "SELL", "flat": "HOLD"}
    for r in result["llm_results"]:
        if r.get("error") is None:
            raw_direction = (r["direction"] or "").lower()
            votes.append({
                "name": r["provider"],
                "direction": direction_map.get(raw_direction, "HOLD"),
                "pct_change": r["estimated_pct_change"],
            })
        else:
            votes.append({"name": r["provider"], "direction": "N/A", "pct_change": None})

    return votes


def _build_export_rows(result: dict) -> list:
    """
    Merges the LR and LSTM test-set (date, actual, predicted) series into
    one row-per-date table for CSV/PDF export. LR and LSTM use different
    windowing schemes so their test sets don't start on the same date or
    share the same length (documented in visualize.py) -- this merges by
    date string and leaves a blank where only one model has a value for
    that day, rather than forcing a shared index that would misalign them.
    """
    lr_rows = {
        str(d)[:10]: {"actual": float(a), "lr_predicted": float(p)}
        for d, a, p in zip(result["lr_dates_test"], result["y_test"], result["lr_eval"]["predictions"])
    }
    lstm_rows = {
        str(d)[:10]: float(p)
        for d, p in zip(result["lstm_dates_test"], result["lstm_eval"]["predictions"])
    }
    all_dates = sorted(set(lr_rows) | set(lstm_rows))

    rows = []
    for d in all_dates:
        lr_entry = lr_rows.get(d, {})
        rows.append({
            "date": d,
            "actual": lr_entry.get("actual"),
            "lr_predicted": lr_entry.get("lr_predicted"),
            "lstm_predicted": lstm_rows.get(d),
        })
    return rows


def _fig_to_base64(plot_fn, *args, **kwargs) -> str:
    """
    Calls one of visualize.py's existing save-to-path chart functions
    against a throwaway temp file, then reads it back as a base64 string
    for direct embedding in HTML (<img src="data:image/png;base64,...">).
    Keeps visualize.py itself untouched -- this is purely an adapter.

    Uses tempfile.mkstemp() (not a hand-built "/tmp/..." path) so the OS
    picks the actual temp directory (honors $TMPDIR, portable off Linux)
    and creates the file atomically/exclusively itself -- no window where a
    predictable path could be pre-created by something else first.
    """
    fd, tmp_path = tempfile.mkstemp(prefix="webapp_chart_", suffix=".png")
    os.close(fd)
    try:
        plot_fn(*args, save_path=tmp_path, **kwargs)
        with open(tmp_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        return encoded
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
app.register_blueprint(api_v2_bp)
app.register_blueprint(cosmic_bp)


def _local_target(target) -> str:
    """The page to open after sign-in: a path on this site, or the home page. Browsers drop tabs and newlines and read
    a backslash as a slash, so "/\t/evil.example" would leave the site if only "//" were refused."""
    return target if target and re.fullmatch(r"/(?!/)[^\\\x00-\x1f\x7f]*", target) else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if _is_authenticated() and session.get("authenticated"):
            return redirect(_local_target(request.args.get("next")))
        return render_template(
            "login.html",
            default_user=getattr(config, "WEBAPP_ADMIN_USERNAME", "admin"),
            next_url=request.args.get("next", ""),
        )

    from webapp.api_v2 import check_login_rate, remember_device
    rate_resp = check_login_rate()
    if rate_resp:
        return rate_resp

    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    next_url = request.form.get("next") or request.args.get("next") or url_for("index")

    configured_user = getattr(config, "WEBAPP_ADMIN_USERNAME", "admin")
    auth_ok, error_msg = _admin_auth_state()
    if not auth_ok:
        if request.is_json:
            return jsonify({"error": "misconfigured", "message": error_msg}), 503
        return render_template("login.html", error=error_msg, default_user=username, next_url=next_url), 503

    if username == configured_user and _verify_admin_password(password):
        session.clear()
        session["authenticated"] = True
        session["user"] = username
        session.permanent = True
        session["csrf_token"] = secrets.token_hex(32)

        if request.is_json:
            return remember_device(jsonify({"status": "ok", "authenticated": True, "user": username, "csrf_token": session["csrf_token"]}))
        return remember_device(redirect(_local_target(next_url)))

    error_msg = "Invalid username or password."
    if request.is_json:
        return jsonify({"error": "unauthorized", "message": error_msg}), 401
    return render_template("login.html", error=error_msg, default_user=username, next_url=next_url), 401


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    if request.is_json or request.path.startswith("/api/"):
        return jsonify({"status": "ok", "authenticated": False})
    return redirect(url_for("login"))


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "workstation.html",
        default_ticker=config.TICKER,
        default_period=config.PERIOD,
        default_epochs=config.LSTM_EPOCHS,
        default_source=config.DATA_SOURCE,
    )


def _compute_legacy_predict(p: dict) -> str:
    """The expensive part of /predict. Runs on the background worker, NOT in the web request. Raises TaskError with
    the same user-facing messages/status codes the synchronous version returned."""
    ticker, run_backtest = p["ticker"], p["run_backtest"]
    try:
        import pipeline   # loads scikit-learn, so only when a forecast is run
        result = pipeline.run_pipeline(
            ticker=ticker, period=p["period"], epochs=p["epochs"],
            source=p["source"], skip_llm=p["skip_llm"], verbose=False,
            walk_forward=p["walk_forward"],
            ensemble_weighting_mode="dynamic" if p["dynamic_weights"] else None,
            for_backtest=run_backtest,
        )
    except InsufficientDataError as e:
        raise forecast_service.TaskError(str(e), 400)
    except DataSourceError as e:
        raise forecast_service.TaskError(str(e), 400)
    except AllModelsFailedError as e:
        raise forecast_service.TaskError(str(e), 422)
    except Exception:
        # Deliberately generic: an unexpected exception could contain internals (paths, broker/API text). The real
        # exception is logged server-side.
        log.exception("Unexpected error in /predict")
        raise forecast_service.TaskError("Something went wrong while generating this prediction. Please try again.", 500)

    backtest_results = None
    if run_backtest:
        backtest_results = {}
        for model_name in ("lr", "lstm", "ensemble"):
            try:
                bt = backtest_mod.backtest_from_pipeline_result(result, model=model_name)
                backtest_results[model_name] = bt.to_dict()
            except ValueError:
                pass  # not enough overlapping data for this model -- skip it quietly

    import visualize   # loads matplotlib
    chart_comparison = _fig_to_base64(
        visualize.plot_model_comparison,
        result["lr_dates_test"], result["y_test"], result["lr_eval"]["predictions"],
        result["lstm_dates_test"], result["lstm_eval"]["predictions"], ticker=ticker,
    )
    chart_panel = None
    if result["llm_results"]:
        chart_panel = _fig_to_base64(visualize.plot_llm_panel_votes, result["llm_results"])
    chart_ensemble = _fig_to_base64(visualize.plot_final_ensemble, result["final_ensemble"], ticker=ticker)

    votes = _build_votes(result)
    final_signal = generate_signal(result["final_ensemble"])
    export_rows = _build_export_rows(result)

    evaluation_data = None
    try:
        import evaluation
        ev = evaluation.build_evaluation(result)
        evaluation_data = {k: v for k, v in ev.items() if k != "_frame"}
    except Exception as e:
        log.warning("Could not build out-of-sample baseline evaluation: %s", e)

    payload = {
        "created_at": time.time(),
        "ticker": ticker,
        "resolved_ticker": result.get("resolved_ticker"),
        "dropped_open_session_bar": result.get("dropped_open_session_bar"),
        "final_ensemble": result["final_ensemble"],
        "final_signal": final_signal,
        "votes": votes,
        "lr_eval": {k: v for k, v in result["lr_eval"].items() if k != "predictions"},
        "lstm_eval": {k: v for k, v in result["lstm_eval"].items()
                      if k not in ("predictions", "predictions_scaled", "actual",
                                   "actual_return", "predicted_return")},
        "evaluation": evaluation_data,
        "model_label": ensemble.model_label(result["final_ensemble"].get("weights_used") or {}),
        "llm_results": result["llm_results"],
        "llm_panel_summary": result["llm_panel_summary"],
        "walk_forward_lr": result.get("walk_forward_lr"),
        "walk_forward_lstm": result.get("walk_forward_lstm"),
        "confidence": result.get("confidence"),
        "data_quality": result.get("data_quality"),
        "run_metadata": result.get("run_metadata"),
        "backtest": backtest_results,
        "charts": {"comparison": chart_comparison, "panel": chart_panel, "ensemble": chart_ensemble},
        "export_rows": export_rows,
    }
    return _store_result(payload)


def _claim_predict_job(job: dict):
    """Turn a FINISHED job into the classic response. Only a job that actually succeeded can set the session's result
    id -- a failed/cancelled job never leaves a previous forecast on screen as if it were the new one."""
    status = job["status"]
    if status == "done":
        session["result_id"] = job["result_key"]
        return redirect(url_for("results"))
    session.pop("result_id", None)      # a failed/cancelled request must not leave an OLDER forecast showing as current
    if status == "cancelled":
        return render_template("error.html", message="This prediction was cancelled."), 409
    return render_template("error.html", message=job.get("error") or "The prediction failed."), int(job.get("http_status") or 500)


# One rule for every route that takes a ticker (letters/digits plus . - : & = and optional leading ^; up to 24 characters)
_TICKER_OK = re.compile(r"^\^?[A-Z0-9][A-Z0-9.\-:&=]{0,23}$")


@app.route("/predict", methods=["POST"])
def predict():
    if not config.is_forecasting_enabled():
        return render_template("error.html", message=config.FORECASTING_DISABLED_MESSAGE), 503
    ticker = request.form.get("ticker", "").strip().upper()
    if not ticker:
        return render_template("error.html", message="Please enter a ticker symbol."), 400
    if not _TICKER_OK.match(ticker):
        return render_template("error.html", message="That is not a valid ticker symbol. Use letters, digits and . - : & = "
                                                      "(optionally starting with ^), up to 24 characters."), 400
    epochs, _, err_msg = _parse_epochs(request.form.get("epochs"))
    if err_msg:
        return render_template("error.html", message=err_msg), 400
    period, _, err_msg = _parse_period(request.form.get("period"))
    if err_msg:
        return render_template("error.html", message=err_msg), 400
    source, _, err_msg = _parse_source(request.form.get("source"))
    if err_msg:
        return render_template("error.html", message=err_msg), 400
    params = {
        "ticker": ticker, "period": period, "source": source, "epochs": epochs,
        "skip_llm": request.form.get("skip_llm") == "on", "walk_forward": request.form.get("walk_forward") == "on",
        "dynamic_weights": request.form.get("dynamic_weights") == "on", "run_backtest": request.form.get("run_backtest") == "on",
    }
    if source in ("upstox", "groww") and not config.is_broker_market_data_allowed():
        return render_template("error.html", message=f"Data source '{source}' is disabled on public production hosts (local-only)."), 403
    # Identical in-flight requests share ONE job. The wait is bounded: if the work is not finished almost at once
    # (real LSTM training is not), the client gets 202 + a job id immediately and polls a real status endpoint.
    job = forecast_service.submit_task("legacy_predict", "legacy_predict|" + json.dumps(params, sort_keys=True),
                                       lambda j: _compute_legacy_predict(params))
    want_async = request.form.get("async") == "1"        # sent by the HTML forms: never hold a web worker
    if not want_async and forecast_service.wait_for(job, config.LEGACY_PREDICT_WAIT_SECONDS):
        return _claim_predict_job(job)
    return render_template("predict_wait.html", job_id=job["id"], timeout=int(config.JOB_TIMEOUT_SECONDS), ticker=ticker), 202


@app.route("/predict/claim/<job_id>", methods=["GET"])
def predict_claim(job_id):
    job = forecast_service.get_job(job_id)
    if not job or job.get("kind") != "legacy_predict":
        return render_template("error.html", message="Unknown or expired prediction job."), 404
    if job["status"] not in ("done", "failed", "cancelled"):
        return render_template("error.html", message="This prediction is still running."), 409
    return _claim_predict_job(job)


@app.route("/results", methods=["GET"])
def results():
    cached = _get_cached_result()
    if cached is None:
        return redirect(url_for("index"))
    live_available, live_reason = _live_trading_auth_state()
    return render_template(
        "results.html", r=cached,
        # Reflects the FULL gate (enabled in .env AND protected by an
        # adequately long operator secret), not just ENABLE_LIVE_TRADING --
        # otherwise the page would offer a live-trade form that can only
        # ever 401, which reads as a bug rather than as the safety control
        # it actually is.
        enable_live_trading=live_available,
        live_trading_blocked_reason=None if live_available else live_reason,
        live_trading_configured=config.ENABLE_LIVE_TRADING,
    )


@app.route("/export/csv", methods=["GET"])
def export_csv():
    cached = _get_cached_result()
    if cached is None:
        return redirect(url_for("index"))
    csv_text = export_utils.build_csv(cached)
    filename = f"{cached['ticker']}_prediction.csv"
    return Response(
        csv_text, mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/export/pdf", methods=["GET"])
def export_pdf():
    cached = _get_cached_result()
    if cached is None:
        return redirect(url_for("index"))
    try:
        pdf_bytes = export_utils.build_pdf(cached)
    except Exception:
        log.exception("PDF export failed")
        return render_template("error.html", message="Could not generate the PDF report."), 500
    filename = f"{cached['ticker']}_prediction.pdf"
    return Response(
        pdf_bytes, mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/trade", methods=["POST"])
def trade():
    cached = _get_cached_result()
    if cached is None:
        return redirect(url_for("index"))

    mode = request.form.get("mode", "paper")
    broker_name = request.form.get("broker", "paper")

    if mode == "live":
        # Never execute directly from this route -- always go through the
        # confirmation step first, regardless of what the form claims.
        available, reason = _live_trading_auth_state()
        if not available:
            return render_template("error.html", message=reason), 403
        if broker_name not in ("upstox", "groww"):
            return render_template("error.html",
                                    message="Live mode requires choosing Upstox or Groww as the broker."), 400
        # The operator secret is checked here, at the START of the live
        # flow, so an unauthenticated request never even reaches the
        # confirmation page that names the order.
        if not _operator_is_authenticated():
            if not _check_operator_secret(request.form.get("operator_secret", "")):
                return render_template(
                    "error.html",
                    message="Live trading requires the operator secret configured on this "
                            "server. Enter it in the live-trade form to continue.",
                ), 401
            session["live_trading_authenticated"] = True
        token = _issue_live_confirmation(session.get("result_id"), cached, broker_name)
        session["live_trade_token"] = token             # an opaque handle; the record is server-side
        session["live_trade_broker"] = broker_name
        return redirect(url_for("trade_confirm"))

    outcome = execute_trade_decision(
        ticker=cached["ticker"], final_ensemble=cached["final_ensemble"],
        mode="paper", broker_name="paper", auto_confirm=True, verbose=False, data_ticker=cached.get("resolved_ticker"),
    )
    return render_template("trade_result.html", outcome=outcome, ticker=cached["ticker"], mode="paper")


def _bound_result(rec: dict):
    """The prediction a confirmation was issued for (not whatever the session shows now)."""
    with _RESULTS_LOCK:
        bound = _RESULTS_CACHE.get(rec["intent"]["result_id"])
    if bound is None or bound.get("ticker") != rec["intent"]["ticker"]:
        return None
    return bound


@app.route("/trade/confirm", methods=["GET"])
def trade_confirm():
    cached = _get_cached_result()
    token = session.get("live_trade_token")
    broker_name = session.get("live_trade_broker")
    if cached is None or not token or not broker_name:
        return redirect(url_for("index"))
    available, reason = _live_trading_auth_state()
    if not available:
        return render_template("error.html", message=reason), 403
    if not _operator_is_authenticated():
        return render_template(
            "error.html",
            message="Not authenticated for live trading. Start again from the results "
                    "page and enter the operator secret.",
        ), 401
    status, rec = _live_confirmation_status(token)
    if status != "ok":
        return _live_confirmation_refusal(status, rec)
    bound = _bound_result(rec)
    if bound is None:
        return render_template("error.html", message="The prediction this confirmation was for is no longer "
                                                     "available. Start again from the results page."), 409
    return render_template(
        "trade_confirm.html", r=bound, token=token, broker=rec["intent"]["broker"],
        confirmation_phrase=CONFIRMATION_PHRASE,
        ttl_minutes=max(1, config.LIVE_CONFIRMATION_TTL_SECONDS // 60),
    )


@app.route("/trade/execute", methods=["POST"])
def trade_execute():
    cached = _get_cached_result()
    submitted_token = request.form.get("token", "")
    typed_phrase = request.form.get("confirmation_phrase", "")

    # Every one of these must independently hold, in this order, so a
    # missing/stale session or a resubmitted form can never slip through:
    if cached is None:
        return redirect(url_for("index"))
    available, reason = _live_trading_auth_state()
    if not available:
        return render_template("error.html", message=reason), 403
    if not _operator_is_authenticated():
        return render_template(
            "error.html",
            message="Not authenticated for live trading. Start again from the results "
                    "page and enter the operator secret.",
        ), 401
    # The server-side record is authoritative (the cookie alone can be replayed). Claiming it -- as "used",
    # or as "cancelled" for a wrong phrase -- is one atomic step, so only one submission can ever pass.
    claim_as = "used" if typed_phrase == CONFIRMATION_PHRASE else "cancelled"
    status, rec = _live_confirmation_status(submitted_token, claim_as=claim_as)
    session.pop("live_trade_token", None)
    if status != "ok":
        return _live_confirmation_refusal(status, rec)
    intent = rec["intent"]
    if claim_as == "cancelled":
        return render_template("trade_result.html", outcome={
            "executed": False,
            "reason": "Confirmation phrase did not match exactly -- order cancelled.",
        }, ticker=intent["ticker"], mode="live")

    bound = _bound_result(rec)
    if bound is None or generate_signal(bound["final_ensemble"])["action"] != intent["action"]:
        return render_template("error.html", message="The prediction this confirmation was for is no longer "
                                                     "available, so no order was submitted. Start again from "
                                                     "the results page."), 409

    outcome = execute_trade_decision(
        ticker=intent["ticker"], final_ensemble=bound["final_ensemble"],
        mode="live", broker_name=intent["broker"], auto_confirm=True, verbose=False,
        idempotency_key=rec["idempotency_key"], data_ticker=bound.get("resolved_ticker"),
    )
    return render_template("trade_result.html", outcome=outcome, ticker=intent["ticker"], mode="live")


# ---------------------------------------------------------------------------
# JSON API (Phase 8)
# ---------------------------------------------------------------------------
# Thin JSON wrappers around the exact same pipeline.py / backtest.py used by
# the HTML routes above -- no prediction/trading logic is duplicated here.
# Every route validates its inputs and converts every expected failure mode
# (bad ticker, insufficient data, data-source outage, an internal error) into
# a structured JSON error response with an appropriate status code -- never
# a raw Python traceback, and never a process crash.
_VALID_API_PERIODS = {"1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"}
_VALID_API_SOURCES = {"auto", "yfinance", "upstox", "groww"}
_VALID_API_MODELS = {"lr", "lstm", "ensemble"}


def _public_metrics(eval_dict: dict) -> dict:
    """
    Strips the bulky raw arrays out of a model's eval dict for JSON output,
    and exposes the directional-correctness metric under the unambiguous
    name `directional_accuracy_pct`.

    `accuracy_pct` is kept alongside it, unchanged, so existing API
    consumers and previously-saved report.json files keep working -- but the
    bare name "accuracy" is genuinely misleading here (it measures whether
    the predicted DIRECTION was right, not classification accuracy and not
    how close the predicted price was), so every new consumer should read
    `directional_accuracy_pct` instead.
    """
    drop = ("predictions", "predictions_scaled", "actual",
            "actual_return", "predicted_return")
    metrics = {k: v for k, v in (eval_dict or {}).items() if k not in drop}
    if "accuracy_pct" in metrics:
        metrics["directional_accuracy_pct"] = metrics["accuracy_pct"]
    return metrics


def _api_request_data() -> dict:
    """Accepts either a JSON body or form-encoded data, so /api/* is usable
    from curl -d '{"ticker":"AAPL"}' -H 'Content-Type: application/json' or
    a plain HTML form post."""
    json_body = safe_request_json(silent=True)
    if isinstance(json_body, dict):
        return json_body
    return request.form.to_dict()




def _validate_ticker(raw) -> tuple:
    """Returns (ticker, error_response_or_None)."""
    if not raw or not isinstance(raw, str) or not raw.strip():
        return None, (jsonify({"error": "invalid_ticker",
                                "message": "'ticker' is required and must be a non-empty string."}), 400)
    ticker = raw.strip().upper()
    if not _TICKER_OK.match(ticker):
        return None, (jsonify({"error": "invalid_ticker",
                                "message": "'ticker' contains characters that aren't a valid symbol."}), 400)
    return ticker, None


def _parse_period(raw) -> tuple:
    if raw is None or raw == "":
        return config.PERIOD, None, None
    if not isinstance(raw, str) or raw not in _VALID_API_PERIODS:
        return None, "invalid_period", f"'period' must be one of {sorted(_VALID_API_PERIODS)}."
    return raw, None, None


def _validate_period(raw) -> tuple:
    val, code, msg = _parse_period(raw)
    if code:
        return None, (jsonify({"error": code, "message": msg}), 400)
    return val, None


def _parse_epochs(raw) -> tuple:
    try:
        epochs = config.parse_lstm_epochs(raw, default=config.LSTM_EPOCHS, allow_empty_str=True)
    except ValueError as exc:
        msg = str(exc)
        if "whole integer" in msg:
            return None, "invalid_epochs", "'epochs' must be a whole integer."
        return None, "invalid_epochs", f"'epochs' must be between {config.MIN_LSTM_EPOCHS} and {config.MAX_LSTM_EPOCHS}."
    return epochs, None, None


def _validate_epochs(raw) -> tuple:
    val, code, msg = _parse_epochs(raw)
    if code:
        return None, (jsonify({"error": code, "message": msg}), 400)
    return val, None


def _parse_source(raw) -> tuple:
    if raw is None or raw == "":
        return config.DATA_SOURCE, None, None
    if not isinstance(raw, str) or raw not in _VALID_API_SOURCES:
        return None, "invalid_source", f"'source' must be one of {sorted(_VALID_API_SOURCES)}."
    return raw, None, None


def _validate_source(raw) -> tuple:
    val, code, msg = _parse_source(raw)
    if code:
        return None, (jsonify({"error": code, "message": msg}), 400)
    return val, None


def _run_pipeline_for_api(ticker, period, epochs, source, skip_llm, walk_forward=False,
                           ensemble_weighting_mode=None, for_backtest=False):
    """
    Shared error handling for every /api/* route that runs the pipeline:
    converts every known failure mode into a structured (response, status)
    pair, and never lets an unexpected exception escape as a raw traceback.
    Returns (result_dict_or_None, error_response_or_None).
    """
    try:
        import pipeline   # loads scikit-learn, so only when a forecast is run
        result = pipeline.run_pipeline(
            ticker=ticker, period=period, epochs=epochs, source=source,
            skip_llm=skip_llm, verbose=False, walk_forward=walk_forward,
            ensemble_weighting_mode=ensemble_weighting_mode, for_backtest=for_backtest,
        )
        return result, None
    except InsufficientDataError as e:
        return None, (jsonify({"error": "insufficient_data", "message": str(e)}), 422)
    except DataSourceError as e:
        return None, (jsonify({"error": "data_source_error", "message": str(e)}), 502)
    except AllModelsFailedError as e:
        return None, (jsonify({"error": "all_models_failed", "message": str(e)}), 422)
    except Exception:
        # Deliberately generic: never echo internal exception text (could
        # contain file paths or other internals) back to an API consumer.
        return None, (jsonify({"error": "internal_error",
                                "message": "Prediction failed unexpectedly. Check server logs."}), 500)


@app.route("/api/health", methods=["GET"])
def api_health():
    # The deployed commit (Render sets RENDER_GIT_COMMIT) lets a release prove what is live. Only a full hex SHA is
    # echoed: this endpoint is public, so it must never repeat arbitrary environment text.
    commit = os.environ.get("RENDER_GIT_COMMIT", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        commit = "unknown"
    return jsonify({"status": "ok", "service": "stock-prediction-ensemble", "commit": commit})


@app.route("/api/ready", methods=["GET"])
def api_ready():
    """Can this server do its job right now? /api/health only says the process answers. Public, so it returns yes/no per
    check and never a path or a reason. Not used as the host's health check: a restart cannot repair a damaged file."""
    dirs = sorted({os.path.dirname(os.path.abspath(p)) for p in (
        config.WATCHLIST_PATH, config.SCREENER_PRESETS_PATH, config.ALERTS_PATH, config.RESEARCH_PATH, config.COSMIC_PROFILE_PATH,
        config.PAPER_PORTFOLIO_PATH, config.TRADE_LOG_PATH, config.LIVE_ORDER_LEDGER_PATH, config.AI_MONTHLY_SPEND_PATH)})
    writable = True
    for directory in dirs:
        try:
            os.makedirs(directory, exist_ok=True)
            with tempfile.TemporaryFile(dir=directory) as f:
                f.write(b"x")
        except OSError:
            writable = False
            break
    ws_readable = all(s["readable"] for s in workstation_backup.storage_status()["stores"].values())
    tr_readable = portfolio_backup.trading_readable()
    checks = {"storage_writable": writable,
              "saved_data_readable": ws_readable and tr_readable,
              "sign_in_configured": not _is_auth_enabled() or _admin_auth_state()[0]}
    ready = all(checks.values())
    return jsonify({"status": "ready" if ready else "not_ready", "checks": checks}), 200 if ready else 503


def _pipeline_or_task_error(**kw):
    """Run the pipeline on the background worker; map every failure to a TaskError carrying the API's error code/status."""
    try:
        import pipeline   # loads scikit-learn, so only when a forecast is run
        return pipeline.run_pipeline(verbose=False, **kw)
    except InsufficientDataError as e:
        raise forecast_service.TaskError(str(e), 422, "insufficient_data")
    except DataSourceError as e:
        raise forecast_service.TaskError(str(e), 502, "data_source_error")
    except AllModelsFailedError as e:
        raise forecast_service.TaskError(str(e), 422, "all_models_failed")
    except Exception:
        log.exception("Unexpected error in a background API computation")
        raise forecast_service.TaskError("Prediction failed unexpectedly. Check server logs.", 500, "internal_error")


def _naive_comparison(result) -> dict:
    """The held-out comparison with "tomorrow's close = today's", for the two older APIs."""
    import evaluation
    try:
        ev = evaluation.build_evaluation(result)
    except Exception as e:  # noqa: BLE001 - the forecast is still returned, without a claim about its quality
        log.warning("Could not build the naive comparison: %s", e)
        return {"beats_naive": False, "verdict": "The comparison with naive could not be computed.", "naive_rmse": None, "model_rmse": None}
    rmse = {m["model"]: m["rmse"] for m in ev["models"]}
    return {"beats_naive": ev["beats_naive"], "verdict": ev["verdict"], "naive_rmse": rmse.get("naive"),
            "model_rmse": rmse.get("lr_lstm_ensemble"), "n_obs": ev["n_obs"], "period": ev["period"]}


def _compute_api_predict(ticker, period, epochs, source, skip_llm, walk_forward, dynamic_weights, run_backtest_after, job):
    """Background half of /api/predict: returns the JSON-able body (stored on the job); raises TaskError(code=...)."""
    result = _pipeline_or_task_error(
        ticker=ticker, period=period, epochs=epochs, source=source, skip_llm=skip_llm, walk_forward=walk_forward,
        ensemble_weighting_mode="dynamic" if dynamic_weights else None, for_backtest=run_backtest_after)
    signal = generate_signal(result["final_ensemble"])
    job["_payload"] = {
        "ticker": ticker, "resolved_ticker": result.get("resolved_ticker"), "baseline": _naive_comparison(result), "model": ensemble.model_label(result["final_ensemble"]["weights_used"]),
        "current_price": result["current_price"], "data_quality": result["data_quality"],
        "linear_regression": {"next_day_prediction": result["lr_next_price"], "metrics": _public_metrics(result["lr_eval"])},
        "lstm": {"next_day_prediction": result["lstm_next_price"], "metrics": _public_metrics(result["lstm_eval"])},
        "llm_panel": result["llm_panel_summary"], "final_ensemble": result["final_ensemble"],
        "confidence": result["confidence"], "signal": signal,
        "walk_forward": {"linear_regression": result["walk_forward_lr"], "lstm": result["walk_forward_lstm"]},
        "run_metadata": result["run_metadata"]}
    return "api_predict"


def _compute_api_signal(ticker, period, epochs, job):
    result = _pipeline_or_task_error(ticker=ticker, period=period, epochs=epochs, source=config.DATA_SOURCE, skip_llm=True)
    job["_payload"] = {"ticker": ticker, "resolved_ticker": result.get("resolved_ticker"), "baseline": _naive_comparison(result),
                       "model": ensemble.model_label(result["final_ensemble"]["weights_used"]), "signal": generate_signal(result["final_ensemble"]),
                       "final_ensemble": result["final_ensemble"], "confidence": result["confidence"]}
    return "api_signal"


def _compute_api_backtest(ticker, period, epochs, model, weighting_mode, dynamic_weights, job):
    result = _pipeline_or_task_error(ticker=ticker, period=period, epochs=epochs, source=config.DATA_SOURCE, skip_llm=True,
                                     ensemble_weighting_mode="dynamic" if dynamic_weights else None, for_backtest=True)
    try:
        bt = backtest_mod.backtest_from_pipeline_result(result, model=model, weighting_mode=weighting_mode)
    except ValueError as e:
        raise forecast_service.TaskError(str(e), 422, "backtest_error")
    except Exception:
        log.exception("Unexpected error in /api/backtest")
        raise forecast_service.TaskError("Backtest failed unexpectedly. Check server logs.", 500, "internal_error")
    job["_payload"] = {**bt.to_dict(), "resolved_ticker": result.get("resolved_ticker")}
    return "api_backtest"


def _api_dispatch(kind, key_parts, compute, data):
    """Background job with a bounded wait. `async` -> immediate 202 + job id; otherwise the old synchronous contract
    within LEGACY_PREDICT_WAIT_SECONDS, then 202. Identical in-flight requests share one job."""
    job = forecast_service.submit_task(kind, kind + "|" + json.dumps(key_parts, sort_keys=True), compute)
    want_async = str(data.get("async", "")).lower() in ("1", "true", "on", "yes")
    if want_async or not forecast_service.wait_for(job, config.LEGACY_PREDICT_WAIT_SECONDS):
        return jsonify({"status": job["status"] if job["status"] in ("queued", "running") else "running", "job_id": job["id"],
                        "status_url": f"/api/v2/jobs/{job['id']}", "result_url": f"/api/jobs/{job['id']}/result"}), 202
    return _api_job_response(job)


@app.route("/api/predict", methods=["POST"])
def api_predict():
    if not config.is_forecasting_enabled():
        return jsonify({"error": "forecasting_disabled_in_production", "message": config.FORECASTING_DISABLED_MESSAGE}), 503
    data = _api_request_data()
    ticker, err = _validate_ticker(data.get("ticker"))
    if err:
        return err
    period, err = _validate_period(data.get("period"))
    if err:
        return err
    epochs, err = _validate_epochs(data.get("epochs"))
    if err:
        return err
    source, err = _validate_source(data.get("source"))
    if err:
        return err
    if source in ("upstox", "groww") and not config.is_broker_market_data_allowed():
        return jsonify({"error": "provider_disabled_in_production", "message": f"Data source '{source}' is disabled on public production hosts (local-only)."}), 403
    truthy = lambda k: str(data.get(k, "")).lower() in ("1", "true", "on", "yes")
    args = (ticker, period, epochs, source, truthy("skip_llm"), truthy("walk_forward"), truthy("dynamic_weights"), truthy("for_backtest"))
    return _api_dispatch("api_predict", args, lambda j: _compute_api_predict(*args, j), data)


def _api_job_response(job):
    if job["status"] == "done":
        return jsonify(job["_payload"])
    if job["status"] == "cancelled":
        return jsonify({"error": "cancelled", "message": "The prediction was cancelled."}), 409
    return jsonify({"error": job.get("error_code") or "internal_error", "message": job.get("error") or "Prediction failed."}), int(job.get("http_status") or 500)


_API_JOB_KINDS = ("api_predict", "api_signal", "api_backtest")


@app.route("/api/jobs/<job_id>/result", methods=["GET"])
@app.route("/api/predict/result/<job_id>", methods=["GET"])        # V18 URL, kept
def api_job_result(job_id):
    job = forecast_service.get_job(job_id)
    if not job or job.get("kind") not in _API_JOB_KINDS:
        return jsonify({"error": "not_found", "message": "Unknown or expired job."}), 404
    if job["status"] not in ("done", "failed", "cancelled"):
        return jsonify({"status": job["status"], "stage": job["stage"]}), 202
    return _api_job_response(job)


@app.route("/api/signal", methods=["POST"])
def api_signal():
    """Lighter than /api/predict: skips the LLM panel and walk-forward by default, for a fast BUY/SELL/HOLD call."""
    if not config.is_forecasting_enabled():
        return jsonify({"error": "forecasting_disabled_in_production", "message": config.FORECASTING_DISABLED_MESSAGE}), 503
    data = _api_request_data()
    ticker, err = _validate_ticker(data.get("ticker"))
    if err:
        return err
    period, err = _validate_period(data.get("period"))
    if err:
        return err
    epochs, err = _validate_epochs(data.get("epochs"))
    if err:
        return err
    return _api_dispatch("api_signal", (ticker, period, epochs), lambda j: _compute_api_signal(ticker, period, epochs, j), data)


@app.route("/api/backtest", methods=["POST"])
def api_backtest():
    if not config.is_forecasting_enabled():
        return jsonify({"error": "forecasting_disabled_in_production", "message": config.FORECASTING_DISABLED_MESSAGE}), 503
    data = _api_request_data()
    ticker, err = _validate_ticker(data.get("ticker"))
    if err:
        return err
    period, err = _validate_period(data.get("period"))
    if err:
        return err
    epochs, err = _validate_epochs(data.get("epochs"))
    if err:
        return err
    raw_model = data.get("model")
    model = "ensemble" if (raw_model is None or raw_model == "") else raw_model
    if not isinstance(model, str) or model not in _VALID_API_MODELS:
        return jsonify({"error": "invalid_model",
                         "message": f"'model' must be one of {sorted(_VALID_API_MODELS)}."}), 400
    raw_mode = data.get("weighting_mode")
    weighting_mode = "auto" if (raw_mode is None or raw_mode == "") else raw_mode
    if not isinstance(weighting_mode, str) or weighting_mode not in ("auto", "fixed", "dynamic"):
        return jsonify({"error": "invalid_weighting_mode",
                         "message": "'weighting_mode' must be one of ['auto', 'fixed', 'dynamic']."}), 400
    dynamic_weights = str(data.get("dynamic_weights", "")).lower() in ("1", "true", "on", "yes")
    args = (ticker, period, epochs, model, weighting_mode, dynamic_weights)
    return _api_dispatch("api_backtest", args, lambda j: _compute_api_backtest(*args, j), data)


if __name__ == "__main__":
    logging_utils.configure()
    if config.WARMUP_ON_START and config.is_forecasting_enabled():  # background: never delays server startup; off in production
        threading.Thread(target=forecast_service.warm_up, name="warmup", daemon=True).start()
    debug_mode = os.getenv("WEBAPP_DEBUG", "false").lower() == "true"
    # HARD REFUSAL, not a warning: Werkzeug's debugger is arbitrary code
    # execution for anyone who can reach it. Combined with a server that can
    # place real broker orders, that is not a risk to leave to a printed
    # caution the operator may scroll past.
    if debug_mode and config.ENABLE_LIVE_TRADING:
        raise SystemExit(
            "Refusing to start: WEBAPP_DEBUG=true and ENABLE_LIVE_TRADING=true are set "
            "together. Werkzeug's interactive debugger allows arbitrary code execution "
            "for anyone who can reach this server, and this server can place real "
            "orders. Turn one of them off."
        )
    port = int(os.getenv("WEBAPP_PORT", 5000))
    print(f"\nStarting on http://127.0.0.1:{port}  (localhost only)")
    if config.ENABLE_LIVE_TRADING:
        print("!!! ENABLE_LIVE_TRADING=true -- this server can place REAL orders. !!!")
    app.run(host="127.0.0.1", port=port, debug=debug_mode)
