"""
Offline adversarial & compatibility tests for F-BE-09:
Bounded JSON parsing & RecursionError hardening across auth, CSRF, /api/v2/*, and legacy /api/*.

Zero network calls, zero AI/provider calls, zero real market data, zero real training, zero runtime file mutations.
"""
from __future__ import annotations

import pathlib
import sys
import time
from types import SimpleNamespace

import pytest
from werkzeug.security import generate_password_hash

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_WEBAPP_DIR = _REPO_ROOT / "webapp"
for _p in (str(_REPO_ROOT), str(_WEBAPP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config
from webapp import api_v2
from webapp import app as webapp_mod


def _nested_array(depth: int, inner: str = "0") -> bytes:
    return (b"[" * depth) + inner.encode("ascii") + (b"]" * depth)


def _nested_object(depth: int) -> bytes:
    return (b'{"a":' * depth) + b"1" + (b"}" * depth)


def _nested_mixed(depth: int) -> bytes:
    parts_open = []
    parts_close = []
    for i in range(depth):
        if i % 2 == 0:
            parts_open.append(b'{"k":')
            parts_close.append(b"}")
        else:
            parts_open.append(b"[")
            parts_close.append(b"]")
    parts_close.reverse()
    return b"".join(parts_open) + b"1" + b"".join(parts_close)


@pytest.fixture
def isolated_app(tmp_path, monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10_000)
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "sp.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "research.json"))

    with api_v2._hits_lock:
        api_v2._hits.clear()

    queued = []
    monkeypatch.setattr(
        webapp_mod.forecast_service,
        "submit_task",
        lambda kind, key, fn: (queued.append((kind, key)), {"id": f"job{len(queued)}", "status": "queued"})[1],
    )
    monkeypatch.setattr(webapp_mod.forecast_service, "wait_for", lambda job, timeout: False)

    class _StubSvc:
        def get_quote(self, raw, force=False):
            return SimpleNamespace(
                price=123.45,
                freshness="live",
                source_ts="2026-12-01T00:00:00Z",
                provider="stub",
                error=None,
                quality_flags=[],
                currency="USD",
                to_dict=lambda: {
                    "symbol": raw,
                    "price": 123.45,
                    "freshness": "live",
                    "source_ts": "2026-12-01T00:00:00Z",
                    "provider": "stub",
                },
            )

    monkeypatch.setattr(api_v2.market_data, "get_service", lambda: _StubSvc())

    client = webapp_mod.app.test_client()
    tok = client.get("/api/v2/meta").get_json()["csrf_token"]
    yield client, tok, queued, tmp_path

    with api_v2._hits_lock:
        api_v2._hits.clear()


# ---------------------------------------------------------------------------
# 1. Unit tests for bounded iterative parser (depth, strings, escapes, speed)
# ---------------------------------------------------------------------------

def test_safe_parse_json_bytes_boundary_and_mixed_nesting():
    max_d = api_v2.MAX_JSON_NESTING_DEPTH
    assert max_d == 64

    # Depth 1, ordinary nested JSON, and exact max (64) across array/object/mixed/empty
    assert api_v2.safe_parse_json_bytes(b'{"a": [1, {"b": "ok"}]}') == {"a": [1, {"b": "ok"}]}
    assert api_v2.safe_parse_json_bytes(_nested_array(1)) == [0]
    assert api_v2.safe_parse_json_bytes(_nested_array(max_d - 1)) is not None
    assert api_v2.safe_parse_json_bytes(_nested_array(max_d)) is not None
    assert api_v2.safe_parse_json_bytes((b"[" * max_d) + (b"]" * max_d)) is not None
    assert api_v2.safe_parse_json_bytes(_nested_object(max_d)) is not None
    assert api_v2.safe_parse_json_bytes(_nested_mixed(max_d)) is not None

    # Max + 1, hundreds, thousands, and tens of thousands rejected before recursion
    for over in (max_d + 1, 300, 1000, 10_000, 50_000):
        t0 = time.perf_counter()
        with pytest.raises(ValueError):
            api_v2.safe_parse_json_bytes(_nested_array(over))
        assert (time.perf_counter() - t0) < 0.25
        with pytest.raises(ValueError):
            api_v2.safe_parse_json_bytes(_nested_object(over))
        with pytest.raises(ValueError):
            api_v2.safe_parse_json_bytes(_nested_mixed(over))


def test_safe_parse_json_bytes_ignores_brackets_and_escapes_inside_strings():
    # Brackets/braces inside string literals must NOT trigger false depth rejections
    spoof_str = ('{"note": "' + "[" * 500 + "]" * 500 + "{" * 500 + "}" * 500 + '"}').encode("utf-8")
    parsed = api_v2.safe_parse_json_bytes(spoof_str)
    assert len(parsed["note"]) == 2000

    # Escaped quotes and escaped backslashes before quotes handled accurately
    escaped_quotes = (r'{"a": "\"' + "[" * 200 + r'\"", "b": {"c": "[1,2]"}}').encode("utf-8")
    assert api_v2.safe_parse_json_bytes(escaped_quotes)["b"] == {"c": "[1,2]"}

    even_backslashes = (rb'{"a": "\\", "b": "\\\\", "c": "' + (b"[" * 100) + rb'"}')
    assert api_v2.safe_parse_json_bytes(even_backslashes)["a"] == "\\"

    # Escaped backslash immediately before closing quote followed by REAL deep nesting still rejected!
    sneaky_over_deep = rb'{"a": "\\", "b": ' + _nested_array(api_v2.MAX_JSON_NESTING_DEPTH + 1) + b"}"
    with pytest.raises(ValueError):
        api_v2.safe_parse_json_bytes(sneaky_over_deep)


@pytest.mark.parametrize(
    "bad_raw",
    [
        b"",
        b"   \t\n",
        b"{not json",
        b'{"a": 1,}',
        b"[1, 2",
        b'{"a": [1',
        b"[1, 2}",
        b"}[[[1]]]",
        b"}" + _nested_array(1000),
        b"\xff\xfe{\"a\": 1}",
        b"\x80",
    ],
)
def test_safe_parse_json_bytes_rejects_malformed_and_bad_utf8(bad_raw):
    with pytest.raises(ValueError):
        api_v2.safe_parse_json_bytes(bad_raw)


def test_safe_parse_json_bytes_large_valid_backup_is_fast():
    # 1 MB valid JSON payload simulating backup restore stays fast and accepted
    big = (b'{"format": "quant-workstation-backup", "version": 2, "stores": {"notes": "' + (b"x" * 1_000_000) + b'"}}')
    t0 = time.perf_counter()
    parsed = api_v2.safe_parse_json_bytes(big)
    elapsed = time.perf_counter() - t0
    assert parsed["version"] == 2
    assert elapsed < 0.5


# ---------------------------------------------------------------------------
# 2. Site 1: Pre-authentication & CSRF extractor in FLASK_ENV=production
# ---------------------------------------------------------------------------

def test_production_unauthenticated_auth_exempt_routes_reject_nested_json_cleanly(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash("StrongPass!123"))
    with api_v2._hits_lock:
        api_v2._hits.clear()

    c = webapp_mod.app.test_client()
    for path in ("/api/v2/auth/login", "/api/v2/auth/logout", "/login", "/logout"):
        for payload in (_nested_array(1000), _nested_object(1000), _nested_array(10_000), b"{bad"):
            resp = c.post(path, data=payload, content_type="application/json")
            assert resp.status_code == 403, (path, resp.status_code, resp.get_data(as_text=True))
            body = resp.get_data(as_text=True)
            assert "Traceback" not in body and "RecursionError" not in body
            assert (resp.get_json() or {}).get("error") == "csrf"

    # Protected routes still return 401 before touching body when unauthenticated
    r_fc = c.post("/api/v2/forecast", data=_nested_array(1000), content_type="application/json")
    assert r_fc.status_code == 401


def test_production_login_with_csrf_header_returns_400_and_enforces_rate_limit(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash("StrongPass!123"))
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 3)
    with api_v2._hits_lock:
        api_v2._hits.clear()

    c = webapp_mod.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]

    statuses = []
    for _ in range(4):
        r = c.post(
            "/api/v2/auth/login",
            data=_nested_array(1000),
            content_type="application/json",
            headers={"X-CSRF-Token": tok},
        )
        statuses.append(r.status_code)
    assert statuses[:3] == [400, 400, 400]
    assert statuses[3] == 429  # rate limit was not bypassed

    # Valid login remains 100% compatible
    with api_v2._hits_lock:
        api_v2._hits.clear()
    r_ok = c.post(
        "/api/v2/auth/login",
        json={"username": "admin", "password": "StrongPass!123"},
        headers={"X-CSRF-Token": tok},
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["authenticated"] is True


# ---------------------------------------------------------------------------
# 3. Site 2 & 3: state_changing, _json_body, GET /api/v2/quote, no side effects
# ---------------------------------------------------------------------------

def test_state_changing_and_json_body_sites_reject_nested_malformed_and_non_object(isolated_app):
    client, tok, queued, tmp_path = isolated_app

    # Non-string csrf_token or nested JSON without CSRF header -> 403 (never 500)
    for raw in (_nested_array(1000), _nested_object(1000), b'{"csrf_token": 123}', b'{"csrf_token": ["bad"]}'):
        r = client.post("/api/v2/paper/order", data=raw, content_type="application/json")
        assert r.status_code == 403
        assert (r.get_json() or {}).get("error") == "csrf"

    # Direct invocation check of api_v2.state_changing with non-string csrf_token (site 2)
    with webapp_mod.app.test_request_context("/api/v2/jobs/x/cancel", method="POST",
                                            data=b'{"csrf_token": 123}', content_type="application/json"):
        webapp_mod.session["csrf_token"] = tok
        res, status = api_v2.state_changing(lambda: ("ok", 200))()
        assert status == 403
        assert res.get_json()["error"] == "csrf"

    # Authenticated / CSRF-headered _json_body POST routes (site 3) -> 400 invalid_input
    for path in (
        "/api/v2/forecast",
        "/api/v2/paper/order",
        "/api/v2/workstation/restore",
        "/api/v2/watchlists",
        "/api/v2/alerts",
        "/api/v2/research/notes",
    ):
        for bad_raw in (_nested_array(65), _nested_array(1000), _nested_object(1000), b"{bad", b"\xff\xfe", b"[1, 2]"):
            r = client.post(path, data=bad_raw, content_type="application/json", headers={"X-CSRF-Token": tok})
            assert r.status_code == 400, (path, r.status_code, r.get_data(as_text=True))
            assert r.get_json()["error"] == "invalid_input"
            assert "Traceback" not in r.get_data(as_text=True)

    # Confirm zero tasks queued & zero paper/store files written
    assert queued == []
    assert not (tmp_path / "paper.json").exists()
    assert not (tmp_path / "wl.json").exists()
    assert not (tmp_path / "alerts.json").exists()


def test_get_quote_with_and_without_query_string_and_nested_json_body(isolated_app):
    client, _, _, _ = isolated_app

    # Without ?symbol= query param -> reads JSON body through _symbol -> 400 invalid_input (never 500)
    for bad_raw in (_nested_array(1000), _nested_object(1000), b"{bad", b"[1]"):
        r = client.get("/api/v2/quote", data=bad_raw, content_type="application/json")
        assert r.status_code == 400
        assert r.get_json()["error"] == "invalid_input"

    # With ?symbol=AAPL query param -> query param takes precedence cleanly (valid compatibility)
    r_qs = client.get("/api/v2/quote?symbol=AAPL", data=_nested_array(1000), content_type="application/json")
    assert r_qs.status_code == 200
    assert r_qs.get_json()["price"] == 123.45

    # Valid JSON body without query param -> 200
    r_valid_body = client.get("/api/v2/quote", json={"symbol": "AAPL"})
    assert r_valid_body.status_code == 200
    assert r_valid_body.get_json()["price"] == 123.45


# ---------------------------------------------------------------------------
# 4. Site 4: Legacy /api/predict, /api/signal, /api/backtest (_api_request_data)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ("/api/predict", "/api/signal", "/api/backtest"))
def test_legacy_api_routes_reject_deeply_nested_and_bad_json_without_queueing(isolated_app, path):
    client, tok, queued, _ = isolated_app

    for raw in (_nested_array(65), _nested_array(1000), _nested_object(1000), b"{bad", b"\xff\xfe"):
        # Session client with valid CSRF header
        r1 = client.post(path, data=raw, content_type="application/json", headers={"X-CSRF-Token": tok})
        assert r1.status_code == 400, (path, r1.status_code, r1.get_data(as_text=True))
        assert r1.get_json()["error"] == "invalid_ticker"
        assert "Traceback" not in r1.get_data(as_text=True)

        # Stateless client (CSRF-exempt legacy contract)
        c_stateless = webapp_mod.app.test_client()
        r2 = c_stateless.post(path, data=raw, content_type="application/json")
        assert r2.status_code == 400
        assert r2.get_json()["error"] == "invalid_ticker"

    # Missing/bad CSRF on sessioned client STILL fails 403 csrf even with nested JSON
    r_nocsrf = client.post(path, data=_nested_array(1000), content_type="application/json")
    assert r_nocsrf.status_code == 403
    assert r_nocsrf.get_json()["error"] == "csrf"

    # Valid legacy JSON payload still queues cleanly (compatibility)
    r_ok = client.post(
        path,
        json={"ticker": "AAPL", "period": "2y", "epochs": 5, "async": True},
        headers={"X-CSRF-Token": tok},
    )
    assert r_ok.status_code == 202
    assert len(queued) == 1
