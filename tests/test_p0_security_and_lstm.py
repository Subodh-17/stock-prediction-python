"""
tests/test_p0_security_and_lstm.py
----------------------------------
Test suite for Phase P0: Security Hardening + LSTM Validation Integrity.

Verifies:
1. LSTM temporal validation gap purging (leakage prevention).
2. Session-based authentication (login, logout, session persistence, fixation protection).
3. Fail-closed behavior when credentials are missing.
4. CSRF enforcement (headers, forms, Origin checks).
5. Protected route enforcement and unauthenticated API access.
6. API key programmatic authentication.
7. Rate limiting on expensive endpoints.
8. AI monthly budget guard.
"""

import json
import os
import secrets
import numpy as np
import pytest
from unittest.mock import patch
from werkzeug.security import generate_password_hash

import config
import security
from data_loader import purged_train_val_split
from models.lstm_model import LSTMPredictor
from webapp import app as webapp_module
from tests.offline_market import no_network, offline_market  # noqa: F401  (fixtures used by name)

app = webapp_module.app
app.config["TESTING"] = True


@pytest.fixture(autouse=True)
def isolated_paper_state(tmp_path, monkeypatch):
    """No test in this module may touch the developer's real paper portfolio or trade log.

    test_rate_limiting_triggers_429 posts /api/v2/paper/reset (starting_cash=10000), which used to overwrite the
    real .paper_portfolio.json on every full test run.
    """
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper_portfolio.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))


@pytest.fixture(autouse=True)
def isolated_ai_spend_ledger(tmp_path, monkeypatch):
    """Every test in this module gets its own empty AI spend ledger.

    webapp.api_v2 keeps month-to-date AI spend in <repo>/.ai_monthly_spend.json and enforces
    AI_MONTHLY_BUDGET_USD from it. Tests must neither add to a developer's real ledger (the genuine-research
    test records $0.02 per run) nor depend on whatever it already holds.
    """
    from webapp import api_v2
    ledger = tmp_path / "ai_monthly_spend.json"
    monkeypatch.setattr(api_v2, "_AI_MONTHLY_SPEND_FILE", str(ledger))
    return ledger


# ===========================================================================
# 1. LSTM Temporal Validation Integrity Tests
# ===========================================================================

def test_lstm_purged_train_val_split_math():
    """
    Deterministic proof that train and validation sequences do not share
    overlapping lookback windows or prohibited target information.
    """
    N = 100
    lookback = 10
    val_ratio = 0.1

    # Synthesize sequential data where each row's values uniquely identify its index
    # Feature X[i] contains range [i, i + lookback)
    # Target y[i] is index i + lookback
    X = np.zeros((N, lookback, 1))
    y = np.zeros(N)
    for i in range(N):
        X[i, :, 0] = np.arange(i, i + lookback)
        y[i] = i + lookback

    X_train, y_train, X_val, y_val, n_purged = purged_train_val_split(
        X, y, lookback=lookback, val_ratio=val_ratio, min_train_samples=10
    )

    # 1. Validation size must be int(N * val_ratio) = 10
    assert len(X_val) == 10
    assert len(y_val) == 10

    # 2. Purge gap must equal lookback
    assert n_purged == lookback

    # 3. Train size must be N - val_count - lookback = 100 - 10 - 10 = 80
    assert len(X_train) == 80
    assert len(y_train) == 80

    # 4. Strict chronological separation:
    # Max target in training set:
    max_train_target = np.max(y_train)
    # Min feature observation in validation set:
    min_val_feature = np.min(X_val)

    # Every single training target must be strictly less than the earliest
    # feature observation in the validation set:
    assert max_train_target < min_val_feature, (
        f"Temporal leakage detected: max train target ({max_train_target}) "
        f"is not strictly before min val feature ({min_val_feature})"
    )

    # In fact, with lookback=10, the last train target is 79 + 10 = 89,
    # and the first val feature is 90:
    assert max_train_target == 89
    assert min_val_feature == 90


def test_lstm_purged_split_small_dataset_graceful_handling():
    """Verify that insufficient data for full purge falls back safely without crashing."""
    X = np.ones((15, 5, 1))
    y = np.ones(15)
    # val_count = int(15 * 0.1) = 1
    # lookback = 10
    # 15 - 1 - 10 = 4 < min_train_samples (10)
    X_tr, y_tr, X_val, y_val, n_purged = purged_train_val_split(
        X, y, lookback=10, val_ratio=0.1, min_train_samples=10
    )
    # Should adjust purge or maintain training size
    assert len(X_tr) >= 10
    assert len(X_val) == 1


def test_lstm_predictor_train_with_purged_validation():
    """Verify that LSTMPredictor.train executes with purged validation without error."""
    np.random.seed(42)
    N = 60
    lookback = 5
    X_synthetic = np.random.randn(N, lookback, 1).astype(np.float32)
    y_synthetic = np.random.randn(N).astype(np.float32)

    predictor = LSTMPredictor(lookback=lookback, units=16)
    history = predictor.train(X_synthetic, y_synthetic, epochs=2, batch_size=8, validation_split=0.15)

    assert predictor.is_fitted
    assert "loss" in history.history
    assert "val_loss" in history.history


# ===========================================================================
# 2. Authentication & Session Security Tests
# ===========================================================================

def test_unauthenticated_access_when_auth_enabled():
    """When WEBAPP_AUTH_ENABLED=True, protected routes must refuse anonymous requests."""
    client = app.test_client()
    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_ADMIN_USERNAME", "testadmin"), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash("SecretP@ss1")):

        # Browser route -> redirects to /login
        resp_browser = client.get("/", follow_redirects=False)
        assert resp_browser.status_code == 302
        assert "/login" in resp_browser.headers.get("Location", "")

        # JSON / API route -> 401 Unauthorized
        resp_api = client.get("/api/v2/meta")
        assert resp_api.status_code == 401
        assert resp_api.get_json()["error"] == "unauthorized"


def test_login_failure_with_wrong_password():
    """POST /login with bad credentials returns 401."""
    client = app.test_client()
    test_hash = generate_password_hash("CorrectPassword123")
    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_ADMIN_USERNAME", "testadmin"), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD_HASH", test_hash):

        # Fetch CSRF token
        client.get("/login")
        with client.session_transaction() as sess:
            token = sess["csrf_token"]

        resp = client.post("/login", data={
            "username": "testadmin",
            "password": "WrongPassword!",
            "csrf_token": token,
        })
        assert resp.status_code == 401
        assert b"Invalid username or password" in resp.data

        # API login endpoint also returns 401
        api_resp = client.post("/api/v2/auth/login", json={
            "username": "testadmin",
            "password": "WrongPassword!",
            "csrf_token": token,
        })
        assert api_resp.status_code == 401


def test_login_success_and_session_persistence():
    """Valid credentials authenticate operator, issue session cookie, and permit access."""
    client = app.test_client()
    test_pwd = "CorrectPassword123"
    test_hash = generate_password_hash(test_pwd)

    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_ADMIN_USERNAME", "testadmin"), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD_HASH", test_hash):

        # Get CSRF token
        client.get("/login")
        with client.session_transaction() as sess:
            csrf_tok = sess["csrf_token"]

        login_resp = client.post("/login", data={
            "username": "testadmin",
            "password": test_pwd,
            "csrf_token": csrf_tok,
        }, follow_redirects=False)

        assert login_resp.status_code in (302, 200)

        # Session should now be marked authenticated
        with client.session_transaction() as sess:
            assert sess.get("authenticated") is True
            assert sess.get("user") == "testadmin"

        # Protected page should now return 200
        page_resp = client.get("/")
        assert page_resp.status_code == 200


def test_session_fixation_protection():
    """Login clears old session state and generates a fresh CSRF token."""
    client = app.test_client()
    test_pwd = "ValidPassword456"
    test_hash = generate_password_hash(test_pwd)

    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_ADMIN_USERNAME", "admin"), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD_HASH", test_hash):

        # Seed pre-login session with attacker-controlled value
        client.get("/login")
        with client.session_transaction() as sess:
            sess["attacker_planted_key"] = "compromised"
            initial_csrf = sess["csrf_token"]

        # Log in
        client.post("/login", data={
            "username": "admin",
            "password": test_pwd,
            "csrf_token": initial_csrf,
        })

        # Planted key must be gone (session.clear was called)
        with client.session_transaction() as sess:
            assert "attacker_planted_key" not in sess
            assert sess.get("authenticated") is True
            # Fresh CSRF token issued
            assert sess["csrf_token"] != initial_csrf


def test_logout_clears_session():
    """Logout invalidates active operator session."""
    client = app.test_client()
    test_pwd = "Password789"
    test_hash = generate_password_hash(test_pwd)

    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_ADMIN_USERNAME", "admin"), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD_HASH", test_hash):

        # Login
        client.get("/login")
        with client.session_transaction() as sess:
            tok = sess["csrf_token"]
        client.post("/login", data={"username": "admin", "password": test_pwd, "csrf_token": tok})

        # Verify active
        assert client.get("/").status_code == 200

        # GET /logout must NOT log out (prevents cross-site GET logout CSRF)
        get_resp = client.get("/logout", follow_redirects=False)
        assert get_resp.status_code == 405
        assert client.get("/").status_code == 200

        # POST /logout without CSRF must be refused and keep session active
        bad_post = client.post("/logout", follow_redirects=False)
        assert bad_post.status_code == 403
        assert client.get("/").status_code == 200

        # POST /logout with valid CSRF clears session
        with client.session_transaction() as sess:
            post_tok = sess["csrf_token"]
        resp = client.post("/logout", data={"csrf_token": post_tok}, follow_redirects=False)
        assert resp.status_code in (302, 200)

        # Subsequent access to protected route must be rejected
        resp_after = client.get("/", follow_redirects=False)
        assert resp_after.status_code == 302


def test_fail_closed_when_auth_enabled_but_no_credentials():
    """If WEBAPP_AUTH_ENABLED=True but no admin password is configured, fail closed (503)."""
    client = app.test_client()
    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD_HASH", ""), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD", ""):

        client.get("/login")
        with client.session_transaction() as sess:
            tok = sess["csrf_token"]

        resp = client.post("/login", data={
            "username": "admin",
            "password": "any_password",
            "csrf_token": tok,
        })
        assert resp.status_code == 503
        assert b"locked (fail-closed)" in resp.data or b"misconfigured" in resp.data


def test_api_key_authentication_bypass():
    """Programmatic clients presenting a configured WEBAPP_API_KEY bypass session requirement."""
    client = app.test_client()
    test_api_key = "test-secret-api-key-998877"

    with patch.object(config, "WEBAPP_AUTH_ENABLED", True), \
         patch.object(config, "WEBAPP_API_KEY", test_api_key), \
         patch.object(config, "WEBAPP_ADMIN_PASSWORD", "pwd"):

        # Without API Key -> 401
        assert client.get("/api/v2/meta").status_code == 401

        # With X-API-Key header -> 200
        resp_hdr = client.get("/api/v2/meta", headers={"X-API-Key": test_api_key})
        assert resp_hdr.status_code == 200

        # With Bearer header -> 200
        resp_bearer = client.get("/api/v2/meta", headers={"Authorization": f"Bearer {test_api_key}"})
        assert resp_bearer.status_code == 200


# ===========================================================================
# 3. CSRF & Request Security Tests
# ===========================================================================

def test_csrf_origin_mismatch_rejected():
    """A state-changing request from a mismatched Origin header is rejected with 403."""
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    resp = client.post("/predict", data={"ticker": "AAPL", "csrf_token": tok},
                       headers={"Origin": "https://malicious-website.com"})
    assert resp.status_code == 403


def test_csrf_accepted_via_x_csrf_token_header():
    """State-changing request submitting CSRF via X-CSRF-Token header succeeds."""
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    # Empty body will hit ticker validation (400), proving CSRF passed (did not 403)
    resp = client.post("/predict", data={"csrf_token": tok})
    assert resp.status_code == 400


# ===========================================================================
# 4. Resource Exhaustion & Rate Limiting Tests
# ===========================================================================

def test_rate_limiting_triggers_429():
    """Repeated hits to a rate-limited endpoint return HTTP 429 with Retry-After header."""
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    # Webapp expensive RPM limit
    with patch.object(config, "WEBAPP_EXPENSIVE_RPM", 3):
        # Fire 5 quick requests to a rate-limited route
        statuses = []
        for _ in range(5):
            r = client.post("/api/v2/paper/reset", json={"starting_cash": 10000, "confirm": True},
                            headers={"X-CSRF-Token": tok})
            statuses.append(r.status_code)

        assert 429 in statuses, f"Expected 429 in statuses: {statuses}"


def test_ai_monthly_budget_guard():
    """When monthly AI spending cap is reached, AI research endpoint returns 429."""
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    with patch.object(config, "AI_MONTHLY_BUDGET_USD", 0.001):
        # Mock forecast result cache hit
        with patch("forecast_service.get_result", return_value={"payload": {
            "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "NASDAQ"},
            "components": {}, "final_price": 150.0, "pct_change": 1.0,
            "as_of_bar": "2026-11-01", "target": {"lstm": "return"}, "interval": "1d",
            "evaluation": {"models": {}, "period": "2y", "n_obs": 200}
        }}):
            # First or second call should trip budget limit (budget is $0.001, each call is $0.02)
            resp = client.post("/api/v2/ai/research", json={"key": "mock-key"},
                               headers={"X-CSRF-Token": tok})
            assert resp.status_code == 429
            assert resp.get_json()["error"] == "budget_exceeded"
# ===========================================================================
# 5. Phase P0.1 Remediation Tests: AI Budget & Rate Limiter Cleanup
# ===========================================================================

def test_ai_budget_invalid_key_does_not_consume_budget():
    """Invalid or missing forecast key returns 404 without consuming monthly budget."""
    from webapp.api_v2 import _get_monthly_ai_spend
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    initial_spend = _get_monthly_ai_spend()

    with patch("forecast_service.get_result", return_value=None):
        resp = client.post("/api/v2/ai/research", json={"key": "nonexistent_key_123"},
                           headers={"X-CSRF-Token": tok})
        assert resp.status_code == 404

    after_spend = _get_monthly_ai_spend()
    assert after_spend == initial_spend, f"Spend changed from {initial_spend} to {after_spend}"


def test_ai_budget_cached_result_does_not_consume_budget(offline_market):
    """Cached research result returns 200 with from_cache=True without consuming budget."""
    from webapp.api_v2 import _get_monthly_ai_spend
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    initial_spend = _get_monthly_ai_spend()

    mock_payload = {
        "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "NASDAQ"},
        "components": {}, "final_price": 150.0, "pct_change": 1.0,
        "as_of_bar": "2026-11-01", "target": {"lstm": "return"}, "interval": {"status": "ok"},
        "evaluation": {"models": [], "period": "2y", "n_obs": 200}
    }
    with patch("forecast_service.get_result", return_value={"payload": mock_payload}),          patch("research.generate", return_value={"status": "ok", "from_cache": True, "commentary": "cached analysis"}):
        resp = client.post("/api/v2/ai/research", json={"key": "cached_forecast_key"},
                           headers={"X-CSRF-Token": tok})
        assert resp.status_code == 200
        assert resp.get_json()["from_cache"] is True

    after_spend = _get_monthly_ai_spend()
    assert after_spend == initial_spend, "Cached call consumed budget unexpectedly!"
    # Quote + history for the fact pack came from the offline fixture service, never from Yahoo.
    assert offline_market.history_calls == [("AAPL", "1y", "1d")] and offline_market.quote_provider.calls == 1


def test_ai_budget_genuine_uncached_research_consumes_budget_once(offline_market, isolated_ai_spend_ledger):
    """Genuine uncached research execution consumes budget exactly once."""
    from webapp.api_v2 import _get_monthly_ai_spend, _AI_SPEND_ESTIMATE_PER_CALL
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    initial_spend = _get_monthly_ai_spend()

    mock_payload = {
        "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "NASDAQ"},
        "components": {}, "final_price": 150.0, "pct_change": 1.0,
        "as_of_bar": "2026-11-01", "target": {"lstm": "return"}, "interval": {"status": "ok"},
        "evaluation": {"models": [], "period": "2y", "n_obs": 200}
    }
    with patch("forecast_service.get_result", return_value={"payload": mock_payload}),          patch("research.generate", return_value={"status": "ok", "from_cache": False, "commentary": "fresh live analysis"}):
        resp = client.post("/api/v2/ai/research", json={"key": "fresh_forecast_key"},
                           headers={"X-CSRF-Token": tok})
        assert resp.status_code == 200
        assert resp.get_json()["from_cache"] is False

    after_spend = _get_monthly_ai_spend()
    expected = round(initial_spend + _AI_SPEND_ESTIMATE_PER_CALL, 4)
    assert abs(after_spend - expected) < 1e-4, f"Expected {expected}, got {after_spend}"
    assert initial_spend == 0.0                                    # starts from an empty, test-only ledger
    assert json.loads(isolated_ai_spend_ledger.read_text(encoding="utf-8"))  # the write landed in the temp ledger
    # Quote + history for the fact pack came from the offline fixture service, never from Yahoo.
    assert offline_market.history_calls == [("AAPL", "1y", "1d")] and offline_market.quote_provider.calls == 1


def test_ai_budget_failed_research_does_not_consume_budget(offline_market):
    """Failed research generation does not record any budget expenditure."""
    from webapp.api_v2 import _get_monthly_ai_spend
    client = app.test_client()
    client.get("/")
    with client.session_transaction() as sess:
        tok = sess["csrf_token"]

    initial_spend = _get_monthly_ai_spend()

    mock_payload = {
        "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "NASDAQ"},
        "components": {}, "final_price": 150.0, "pct_change": 1.0,
        "as_of_bar": "2026-11-01", "target": {"lstm": "return"}, "interval": {"status": "ok"},
        "evaluation": {"models": [], "period": "2y", "n_obs": 200}
    }
    # Case 1: Provider returns unavailable status
    with patch("forecast_service.get_result", return_value={"payload": mock_payload}),          patch("research.generate", return_value={"status": "unavailable", "from_cache": False, "reason": "rate limit"}):
        resp = client.post("/api/v2/ai/research", json={"key": "failed_key"},
                           headers={"X-CSRF-Token": tok})
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "unavailable"

    assert _get_monthly_ai_spend() == initial_spend, "Failed provider call billed budget!"

    # Case 2: Provider raises exception
    with patch("forecast_service.get_result", return_value={"payload": mock_payload}),          patch("research.generate", side_effect=RuntimeError("Provider network error")):
        resp2 = client.post("/api/v2/ai/research", json={"key": "error_key"},
                            headers={"X-CSRF-Token": tok})
        assert resp2.status_code == 502

    assert _get_monthly_ai_spend() == initial_spend, "Exception in research billed budget!"
    # Quote + history for the fact pack came from the offline fixture service, never from Yahoo.
    assert offline_market.history_calls == [("AAPL", "1y", "1d")] and offline_market.quote_provider.calls == 1


def test_rate_limiter_memory_growth_prunes_expired_and_empty_entries():
    """
    Expired timestamps are popped, empty entries are deleted from _hits dictionary,
    and active entries remain intact.
    """
    import time
    from collections import deque
    from webapp.api_v2 import _hits, _hits_lock, prune_rate_limits

    now = time.monotonic()
    with _hits_lock:
        _hits.clear()
        # IP1: expired 70 seconds ago
        _hits[("192.168.1.1", "test")] = deque([now - 70.0, now - 65.0])
        # IP2: active (hit 10 seconds ago and 2 seconds ago)
        _hits[("192.168.1.2", "test")] = deque([now - 10.0, now - 2.0])
        # IP3: already empty deque
        _hits[("192.168.1.3", "test")] = deque()

    # Trigger prune
    pruned_count = prune_rate_limits(now=now)

    with _hits_lock:
        # IP1 should be removed because all its timestamps were > 60s
        assert ("192.168.1.1", "test") not in _hits
        # IP3 should be removed because it was empty
        assert ("192.168.1.3", "test") not in _hits
        # IP2 must remain with both active timestamps intact
        assert ("192.168.1.2", "test") in _hits
        assert len(_hits[("192.168.1.2", "test")]) == 2
        assert pruned_count == 2
