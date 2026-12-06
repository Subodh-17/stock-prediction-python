"""
CSRF contract (pinned explicitly so a future change to `_enforce_csrf` cannot pass silently).

Contract, as implemented in webapp/app.py `_enforce_csrf` and webapp/api_v2.py `state_changing`:
  * Every state-changing request needs a valid session-bound CSRF token (header, form field or JSON field).
  * A disallowed `Origin` is refused before anything else.
  * A valid API key (`X-API-Key` / `Authorization: Bearer`) bypasses the token: no ambient browser credential.
  * The legacy stateless compute API (/api/predict, /api/signal, /api/backtest) is exempt ONLY for a caller that
    presents no session state at all (curl-style). Once the caller holds a session (a CSRF token was issued, or it
    is authenticated) it is treated as a browser and must send the token like every other state-changing request.

Compute is stubbed and only invalid tickers are submitted where the request should pass CSRF, so nothing here can
reach a data provider: "passed CSRF" is observed as the route's own 400 validation error instead of a 403.
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import config
import app as webapp
from webapp import api_v2

LEGACY = ("/api/predict", "/api/signal", "/api/backtest")
BAD_TICKER = {"ticker": "<script>"}          # fails validation -> 400 once CSRF has passed


@pytest.fixture
def app_env(monkeypatch):
    api_v2._hits.clear()
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 100000)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "WEBAPP_API_KEY", "", raising=False)
    monkeypatch.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("WEBAPP_API_KEY", raising=False)
    called = []
    for name in ("_compute_api_predict", "_compute_api_signal", "_compute_api_backtest"):
        monkeypatch.setattr(webapp, name, lambda *a, _n=name: called.append(_n))
    return called


def _session_client():
    c = webapp.app.test_client()
    tok = c.get("/api/v2/meta").get_json()["csrf_token"]
    assert tok
    return c, tok


def _is_csrf_403(r):
    return r.status_code == 403 and (r.get_json() or {}).get("error") == "csrf"


# --- legacy endpoints -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", LEGACY)
def test_legacy_endpoint_without_any_session_is_exempt(app_env, path):
    r = webapp.app.test_client().post(path, json=BAD_TICKER)
    assert r.status_code == 400, r.status_code              # reached validation: stateless caller is not CSRF-gated


@pytest.mark.parametrize("path", LEGACY)
def test_legacy_endpoint_with_session_and_missing_token_is_refused(app_env, path):
    c, _ = _session_client()
    assert _is_csrf_403(c.post(path, json=BAD_TICKER))
    assert app_env == []


@pytest.mark.parametrize("path", LEGACY)
def test_legacy_endpoint_with_session_and_invalid_token_is_refused(app_env, path):
    c, tok = _session_client()
    assert _is_csrf_403(c.post(path, json=BAD_TICKER, headers={"X-CSRF-Token": "0" * len(tok)}))
    assert _is_csrf_403(c.post(path, json={**BAD_TICKER, "csrf_token": "not-the-token"}))
    assert app_env == []


@pytest.mark.parametrize("path", LEGACY)
def test_legacy_endpoint_with_session_and_valid_token_passes(app_env, path):
    c, tok = _session_client()
    assert c.post(path, json=BAD_TICKER, headers={"X-CSRF-Token": tok}).status_code == 400
    assert c.post(path, json=BAD_TICKER, headers={"X-CSRFToken": tok}).status_code == 400
    assert c.post(path, json={**BAD_TICKER, "csrf_token": tok}).status_code == 400


@pytest.mark.parametrize("path", LEGACY)
def test_legacy_endpoint_with_authenticated_session_requires_token(app_env, path):
    c = webapp.app.test_client()
    with c.session_transaction() as s:                       # authenticated, but no token issued yet
        s["authenticated"] = True
    assert _is_csrf_403(c.post(path, json=BAD_TICKER))


def test_legacy_endpoint_refuses_disallowed_origin_even_without_session(app_env):
    r = webapp.app.test_client().post("/api/signal", json=BAD_TICKER, headers={"Origin": "https://evil.example"})
    assert _is_csrf_403(r)


def test_valid_api_key_bypasses_token_but_a_wrong_key_does_not(app_env, monkeypatch):
    monkeypatch.setattr(config, "WEBAPP_API_KEY", "k" * 40)
    c, _ = _session_client()
    assert c.post("/api/signal", json=BAD_TICKER, headers={"X-API-Key": "k" * 40}).status_code == 400
    assert c.post("/api/signal", json=BAD_TICKER, headers={"Authorization": "Bearer " + "k" * 40}).status_code == 400
    assert _is_csrf_403(c.post("/api/signal", json=BAD_TICKER, headers={"X-API-Key": "wrong"}))


# --- token lifecycle ---------------------------------------------------------------------------------------------

def test_token_is_stable_within_a_session_and_not_valid_in_another(app_env):
    c1, tok1 = _session_client()
    assert c1.get("/api/v2/meta").get_json()["csrf_token"] == tok1
    c2, tok2 = _session_client()
    assert tok1 != tok2
    assert _is_csrf_403(c2.post("/api/signal", json=BAD_TICKER, headers={"X-CSRF-Token": tok1}))
    assert c2.post("/api/signal", json=BAD_TICKER, headers={"X-CSRF-Token": tok2}).status_code == 400


def test_token_is_rejected_after_the_session_is_cleared(app_env):
    c, tok = _session_client()
    with c.session_transaction() as s:
        s.clear()
        s["csrf_token"] = "f" * 64                            # a new session with a different token
    assert _is_csrf_403(c.post("/api/signal", json=BAD_TICKER, headers={"X-CSRF-Token": tok}))


# --- other protected state-changing routes -----------------------------------------------------------------------

def test_v2_state_changing_route_requires_a_valid_token(app_env):
    c, tok = _session_client()
    url = "/api/v2/jobs/doesnotexist/cancel"
    assert c.post(url, json={}).status_code == 403
    assert c.post(url, json={}, headers={"X-CSRF-Token": "bad"}).status_code == 403
    assert webapp.app.test_client().post(url, json={}).status_code == 403    # no session at all: still refused
    r = c.post(url, json={}, headers={"X-CSRF-Token": tok})
    assert r.status_code != 403 and r.status_code < 500, r.status_code     # passed CSRF; route decides the rest


def test_browser_form_route_requires_a_valid_token(app_env):
    c, tok = _session_client()
    assert c.post("/predict", data={"ticker": "<script>"}).status_code == 403
    assert c.post("/predict", data={"ticker": "<script>", "csrf_token": "bad"}).status_code == 403
    assert webapp.app.test_client().post("/predict", data={"ticker": "<script>"}).status_code == 403
    assert c.post("/predict", data={"ticker": "<script>", "csrf_token": tok}).status_code == 400



# --- F-BE-01: native form Origin/Referrer-Policy & strict malformed Origin checks -----------------------


def test_security_headers_use_same_origin_referrer_policy(app_env):
    c = webapp.app.test_client()
    for path in ("/", "/login"):
        r = c.get(path)
        assert r.headers.get("Referrer-Policy") == "same-origin", (path, dict(r.headers))


@pytest.mark.parametrize("origin,host,expected", [
    ("http://127.0.0.1:5000", "127.0.0.1:5000", True),
    ("https://[::1]:5000", "[::1]:5000", True),
    ("null", "127.0.0.1:5000", False),
    ("http://", "127.0.0.1:5000", False),
    ("not-a-url", "127.0.0.1:5000", False),
    ("javascript:alert(1)", "127.0.0.1:5000", False),
    ("file://localhost", "127.0.0.1:5000", False),
    ("http://127.0.0.1:80@evil.com", "127.0.0.1:5000", False),
    ("http://127.0.0.1:5000/evil", "127.0.0.1:5000", False),
    ("http://127.0.0.1:5000#frag", "127.0.0.1:5000", False),
    ("http://127.0.0.1:99999", "127.0.0.1:5000", False),
    ("http://127.0.0.1:9999", "127.0.0.1:5000", False),
    ("https://evil.example", "127.0.0.1:5000", False),
])
def test_is_origin_allowed_rejects_null_and_malformed_origins(monkeypatch, origin, host, expected):
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    assert webapp.is_origin_allowed(origin, host) is expected


def test_is_origin_allowed_rejects_null_and_malformed_even_with_wildcard(monkeypatch):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "*")
    assert webapp.is_origin_allowed("null", "127.0.0.1:5000") is False
    assert webapp.is_origin_allowed("http://127.0.0.1:80@evil.com", "127.0.0.1:5000") is False
    assert webapp.is_origin_allowed("http://127.0.0.1:5000", "127.0.0.1:5000") is True


def test_native_login_and_predict_enforce_csrf_and_origin(app_env, monkeypatch):
    import re
    from werkzeug.security import generate_password_hash
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "operator")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash("StrongPass!123"))

    c = webapp.app.test_client()
    r_get = c.get("/login")
    assert r_get.status_code == 200
    assert r_get.headers.get("Referrer-Policy") == "same-origin"
    m = re.search(rb'name="csrf_token"\s+value="([^"]+)"', r_get.data)
    assert m, "hidden csrf_token input missing from login template"
    tok = m.group(1).decode()
    with c.session_transaction() as s:
        assert s["csrf_token"] == tok

    # Missing, invalid, Origin: null, untrusted, or malformed Origin all refused (403)
    assert c.post("/login", data={"username": "operator", "password": "StrongPass!123"}).status_code == 403
    assert c.post("/login", data={"username": "operator", "password": "StrongPass!123", "csrf_token": "wrong"}).status_code == 403
    for bad_orig in ("null", "https://evil.example", "http://localhost:80@evil.com", "http://localhost:9999"):
        assert c.post(
            "/login",
            data={"username": "operator", "password": "StrongPass!123", "csrf_token": tok},
            headers={"Host": "localhost:5000", "Origin": bad_orig},
        ).status_code == 403, bad_orig

    # Valid same-origin Origin + valid CSRF logs in & rotates token cleanly
    r_ok = c.post(
        "/login",
        data={"username": "operator", "password": "StrongPass!123", "csrf_token": tok},
        headers={"Host": "localhost:5000", "Origin": "http://localhost:5000"},
        follow_redirects=False,
    )
    assert r_ok.status_code in (302, 200)
    with c.session_transaction() as s:
        assert s.get("authenticated") is True
        new_tok = s["csrf_token"]
        assert new_tok != tok

    # Authenticated classic /predict also rejects bad CSRF or Origin: null / untrusted / malformed
    assert c.post("/predict", data={"ticker": "<script>"}).status_code == 403
    assert c.post("/predict", data={"ticker": "<script>", "csrf_token": tok},  # pre-login rotated token must fail!
                  headers={"Host": "localhost:5000", "Origin": "http://localhost:5000"}).status_code == 403
    for bad_orig in ("null", "https://evil.example", "http://localhost:80@evil.com"):
        assert c.post(
            "/predict",
            data={"ticker": "<script>", "csrf_token": new_tok},
            headers={"Host": "localhost:5000", "Origin": bad_orig},
        ).status_code == 403, bad_orig

    # Valid same-origin Origin + rotated session CSRF passes CSRF and reaches ticker validation (400)
    r_pred = c.post(
        "/predict",
        data={"ticker": "<script>", "csrf_token": new_tok},
        headers={"Host": "localhost:5000", "Origin": "http://localhost:5000"},
    )
    assert r_pred.status_code == 400
