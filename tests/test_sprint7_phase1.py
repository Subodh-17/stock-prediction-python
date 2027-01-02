"""Sprint 7 Phase 1 regression tests: memory/lazy-TF, production auth, broker guard,
frontend AbortController timeouts & retry recovery, forecasting honesty, and UI empty states.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]

import config  # noqa: E402
import data_sources  # noqa: E402
import forecast_service as fs  # noqa: E402
import market_data as md  # noqa: E402
from tests.test_v17_market_data import Fake, raw  # noqa: E402
from tests.v17_helpers import fixture_bars  # noqa: E402


# --------------------------------------------------------------------------- 1B: Memory & Lazy TensorFlow

def test_webapp_import_and_core_routes_do_not_load_tensorflow():
    """Importing webapp.app and serving non-forecasting routes must never import TensorFlow."""
    code = f"""
import sys, os
sys.path[:0] = [{str(ROOT / 'webapp')!r}, {str(ROOT)!r}]
os.environ['FLASK_ENV'] = 'production'
os.environ['WEBAPP_SECRET_KEY'] = 'x' * 32
os.environ['WEBAPP_AUTH_ENABLED'] = 'false'
import webapp.app as w
assert 'tensorflow' not in sys.modules, 'tensorflow imported at startup'
assert 'keras' not in sys.modules, 'keras imported at startup'
c = w.app.test_client()
for u in ('/api/health', '/api/v2/meta', '/api/v2/settings', '/api/v2/ai/status'):
    r = c.get(u)
    assert r.status_code == 200, (u, r.status_code)
assert 'tensorflow' not in sys.modules, 'tensorflow imported during API requests'
assert 'keras' not in sys.modules, 'keras imported during API requests'
print('OK')
"""
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and res.stdout.strip().endswith("OK"), res.stderr + res.stdout


def test_warmup_skips_tensorflow_when_forecasting_disabled_in_production(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("FORECASTING_ENABLED", raising=False)
    out = fs.warm_up()
    assert out["ok"] is False and out.get("skipped") == "forecasting_disabled_in_production"


# --------------------------------------------------------------------------- 1C: Authentication & Production Defaults

def test_auth_defaults_enabled_in_production_unless_explicitly_disabled(monkeypatch):
    from webapp import app as webapp
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False, raising=False)
    monkeypatch.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    assert webapp._is_auth_enabled() is False

    monkeypatch.setenv("FLASK_ENV", "production")
    assert webapp._is_auth_enabled() is True

    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.setenv("RENDER", "true")
    assert webapp._is_auth_enabled() is True

    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "false")
    assert webapp._is_auth_enabled() is False


def test_production_and_auth_helper_consistency(monkeypatch):
    """PR-025: wsgi._is_production, config.is_production, config.is_auth_enabled_in_env, and app._is_auth_enabled agree."""
    import wsgi
    from webapp import app as webapp

    cases = [
        ({}, False, False),
        ({"FLASK_ENV": "Production"}, True, True),
        ({"FLASK_ENV": "production"}, True, True),
        ({"RENDER": "true"}, True, True),
        ({"RENDER": "1"}, True, True),
        ({"RENDER": "false"}, False, False),
        ({"RENDER": "0"}, False, False),
        ({"WEBAPP_AUTH_ENABLED": "true"}, False, True),
        ({"RENDER": "true", "WEBAPP_AUTH_ENABLED": "false"}, True, False),
    ]
    for env_vals, exp_prod, exp_auth in cases:
        monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False, raising=False)
        for k in ("FLASK_ENV", "RENDER", "WEBAPP_AUTH_ENABLED"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env_vals.items():
            monkeypatch.setenv(k, v)
        assert wsgi._is_production() is exp_prod, env_vals
        assert config.is_production() is exp_prod, env_vals
        assert config.is_auth_enabled_in_env() is exp_auth, env_vals
        assert webapp._is_auth_enabled() is exp_auth, env_vals

    # Explicit env disable takes precedence even if module attr was patched True
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", True, raising=False)
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "false")
    assert config.is_auth_enabled_in_env() is False
    assert webapp._is_auth_enabled() is False


def test_anonymous_requests_refused_and_authenticated_lifecycle_works(tmp_path, monkeypatch):
    """Anonymous mutation/read requests fail with 401 when auth is enabled; authenticated requests work with CSRF."""
    import app as webapp
    from webapp import api_v2

    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "res.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "presets.json"))
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    api_v2._hits.clear()

    pwd = "StrongTestPassword!99"
    pwd_hash = generate_password_hash(pwd)
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("FORECASTING_ENABLED", "true")
    monkeypatch.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin", raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", pwd_hash, raising=False)

    anon = webapp.app.test_client()
    # Health check and auth status stay reachable; auth/status hands out CSRF token for SPA login
    assert anon.get("/api/health").status_code == 200
    st = anon.get("/api/v2/auth/status").get_json()
    assert st["auth_enabled"] is True and st["authenticated"] is False and st["csrf_token"]

    # Every protected read & state-mutating route rejects anonymous calls with 401
    for method, path, payload in (
        ("GET", "/api/v2/meta", None),
        ("GET", "/api/v2/watchlists", None),
        ("GET", "/api/v2/research/notes", None),
        ("GET", "/api/v2/portfolio", None),
        ("POST", "/api/v2/watchlists", {"name": "Attack"}),
        ("POST", "/api/v2/watchlists/default/symbols", {"symbol": "AAPL"}),
        ("POST", "/api/v2/research/notes", {"symbol": "AAPL", "body": "spam"}),
        ("POST", "/api/v2/research/theses", {"symbol": "AAPL", "title": "spam"}),
        ("POST", "/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True}),
        ("POST", "/api/v2/paper/reset", {"starting_cash": 1000, "confirm": True}),
        ("POST", "/api/v2/alerts", {"symbol": "AAPL", "condition": {"type": "price_above", "threshold": 100}}),
        ("POST", "/api/v2/screener/presets", {"name": "P", "config": {}}),
        ("POST", "/api/v2/workstation/restore", {"backup": {}, "replace": True}),
        ("POST", "/api/predict", {"ticker": "AAPL"}),
        ("POST", "/api/signal", {"ticker": "AAPL"}),
        ("POST", "/api/backtest", {"ticker": "AAPL"}),
    ):
        resp = anon.get(path) if method == "GET" else anon.post(path, json=payload)
        assert resp.status_code == 401, (method, path, resp.status_code)

    # Static JS/CSS assets still load cleanly and leak no data
    assert anon.get("/static/ws/core.js").status_code == 200

    # Login via /api/v2/auth/login requires valid CSRF obtained from /api/v2/auth/status
    bad_csrf = anon.post("/api/v2/auth/login", json={"username": "admin", "password": pwd})
    assert bad_csrf.status_code == 403

    ok_login = anon.post(
        "/api/v2/auth/login",
        json={"username": "admin", "password": pwd},
        headers={"X-CSRF-Token": st["csrf_token"]},
    )
    assert ok_login.status_code == 200
    tok = ok_login.get_json()["csrf_token"]
    assert tok and tok != st["csrf_token"]

    # Missing CSRF even while authenticated -> 403
    no_csrf_write = anon.post("/api/v2/watchlists", json={"name": "Tech"})
    assert no_csrf_write.status_code == 403

    # Valid authenticated + CSRF write works
    wl_res = anon.post("/api/v2/watchlists", json={"name": "Tech"}, headers={"X-CSRF-Token": tok})
    assert wl_res.status_code == 201
    note_res = anon.post(
        "/api/v2/research/notes",
        json={"symbol": "AAPL", "title": "Thesis check", "body": "Saved locally"},
        headers={"X-CSRF-Token": tok},
    )
    assert note_res.status_code == 201

    # Logout invalidates session; GET /logout & cross-origin POST /logout refused (PR-029)
    assert anon.get("/logout").status_code == 405
    assert anon.get("/api/v2/meta").status_code == 200
    cross_lo = anon.post("/logout", data={"csrf_token": tok}, headers={"Origin": "https://evil.example"})
    assert cross_lo.status_code == 403
    assert anon.get("/api/v2/meta").status_code == 200

    lo = anon.post("/api/v2/auth/logout", json={}, headers={"X-CSRF-Token": tok})
    assert lo.status_code == 200 and lo.get_json()["authenticated"] is False
    assert anon.post("/api/v2/watchlists", json={"name": "AfterLogout"}, headers={"X-CSRF-Token": tok}).status_code == 401

    # /api/v2/meta returns clean limits without duplicate issues
    ok2 = anon.post(
        "/api/v2/auth/login",
        json={"username": "admin", "password": pwd},
        headers={"X-CSRF-Token": anon.get("/api/v2/auth/status").get_json()["csrf_token"]},
    )
    assert ok2.status_code == 200
    meta = anon.get("/api/v2/meta").get_json()
    assert set(meta["limits"]) == {"freshness_live_max_age_seconds", "quote_ttl_seconds"}


# --------------------------------------------------------------------------- 1D: Broker & Provider Safety Guard

def test_upstox_and_groww_market_data_blocked_on_public_production_hosts(monkeypatch):
    import app as webapp
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("ALLOW_PUBLIC_BROKER_DATA", raising=False)
    monkeypatch.setattr(config, "UPSTOX_CLIENT_ID", "dummy-id")
    monkeypatch.setattr(config, "GROWW_API_KEY", "dummy-key")
    monkeypatch.setattr(md.UpstoxQuoteProvider, "_token", lambda self: "dummy-token")

    up = md.UpstoxQuoteProvider()
    assert up.configured() is False
    with pytest.raises(md.ProviderError, match="disabled on public production hosts"):
        up.fetch_raw(md.resolve_instrument("NSE:TCS"))

    with pytest.raises(data_sources.DataSourceError, match="disabled on public production hosts"):
        data_sources.fetch_stock_data("RELIANCE.NS", source="upstox")
    with pytest.raises(data_sources.DataSourceError, match="disabled on public production hosts"):
        data_sources.fetch_stock_data("RELIANCE.NS", source="groww")

    # Auto fallback skips Upstox & Groww even when yfinance fails
    monkeypatch.setattr(
        "data_sources.yfinance_source.fetch",
        lambda *a, **k: (_ for _ in ()).throw(data_sources.DataSourceError("yf down")),
    )
    with pytest.raises(data_sources.DataSourceError) as exc:
        data_sources.fetch_stock_data("RELIANCE.NS", source="auto", verbose=False)
    assert "Upstox:" not in str(exc.value) and "Groww:" not in str(exc.value)

    # API settings hides broker configured state honestly; /api/predict rejects broker source with 403
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "false")
    monkeypatch.setenv("FORECASTING_ENABLED", "true")
    c = webapp.app.test_client()
    s = c.get("/api/v2/settings").get_json()
    assert s["data"]["broker_feeds_allowed_on_host"] is False
    assert s["data"]["upstox_configured"] is False
    assert s["data"]["groww_configured"] is False
    r = c.post("/api/predict", json={"ticker": "RELIANCE.NS", "source": "upstox"})
    assert r.status_code == 403 and r.get_json()["error"] == "provider_disabled_in_production"


# --------------------------------------------------------------------------- 1G: Forecasting Honesty & Production Guard

def test_default_ensemble_excludes_linear_regression_and_prod_disables_forecasting(monkeypatch):
    import app as webapp
    assert config.ENSEMBLE_WEIGHTS["linear_regression"] == 0.0
    assert config.ENSEMBLE_WEIGHTS["lstm"] == 1.0

    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "false")
    monkeypatch.delenv("FORECASTING_ENABLED", raising=False)
    assert config.is_forecasting_enabled() is False

    c = webapp.app.test_client()
    tok = c.get("/api/v2/meta").get_json()["csrf_token"]
    for path, body in (
        ("/api/v2/forecast", {"symbol": "AAPL"}),
        ("/api/v2/backtest", {"key": "missing"}),
        ("/api/v2/forecast/calibrated", {"symbol": "AAPL"}),
        ("/api/v2/backtest/calibrated", {"symbol": "AAPL"}),
        ("/api/predict", {"ticker": "AAPL"}),
        ("/api/signal", {"ticker": "AAPL"}),
        ("/api/backtest", {"ticker": "AAPL"}),
    ):
        r = c.post(path, json=body, headers={"X-CSRF-Token": tok})
        assert r.status_code == 503, (path, r.status_code)
        assert r.get_json()["error"] == "forecasting_disabled_in_production"


def test_abort_controller_present_in_frontend_clients():
    for name in ("ws/core.js", "job_poll.js"):
        txt = (ROOT / "public" / "static" / name).read_text(encoding="utf-8")
        assert "AbortController" in txt, name


# --------------------------------------------------------------------------- 1E / 1H / 1C Browser E2E (Playwright)

def test_e2e_timeout_retry_stale_guard_and_honesty(tmp_path):
    """Real Chromium checks for request timeout/Retry recovery, non-retryable mutation timeout,
    stale symbol race suppression, and hidden empty AI/News states."""
    if os.environ.get("STOCK_E2E", "1") == "0":
        pytest.skip("STOCK_E2E=0")
    sync_api = pytest.importorskip("playwright.sync_api")
    from tests.test_s3_e2e_workstation import base_url as _unused  # noqa: F401
    from werkzeug.serving import make_server
    import threading
    import app as webapp
    from webapp import api_v2

    mp = pytest.MonkeyPatch()
    mp.delenv("FLASK_ENV", raising=False)
    mp.delenv("RENDER", raising=False)
    mp.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    mp.setattr(config, "RESEARCH_PATH", str(tmp_path / "res.json"))
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    api_v2._hits.clear()
    delay_quote = {"aapl_sleep": 0.0, "aapl_fail": False}
    bars = fixture_bars(200, seed=5, start="2024-06-01")
    svc = md.MarketDataService([Fake("yahoo", raw=raw(price=float(bars["Close"].iloc[-1])))])
    orig_get_quote = svc.get_quote

    def custom_get_quote(sym, **kw):
        su = sym.upper()
        if "AAPL" in su and delay_quote["aapl_sleep"]:
            time.sleep(delay_quote["aapl_sleep"])
        if "AAPL" in su and delay_quote["aapl_fail"]:
            raise md.ProviderError("simulated AAPL quote outage", kind="outage")
        q = orig_get_quote(sym, **kw)
        q.price = 111.11 if "AAPL" in su else (222.22 if "MSFT" in su else (333.33 if "NVDA" in su else float(bars["Close"].iloc[-1])))
        return q

    svc.get_quote = custom_get_quote
    mp.setattr(md, "_service", svc)
    mp.setattr("data_sources.yfinance_source.fetch", lambda *a, **k: bars.copy())

    srv = make_server("127.0.0.1", 0, webapp.app, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    url = f"http://127.0.0.1:{srv.server_port}"

    try:
        pw = sync_api.sync_playwright().start()
    except Exception as e:
        srv.shutdown(); mp.undo()
        pytest.skip(f"Playwright unavailable: {e}")

    browser = None
    for ch in ("chrome", "msedge", None):
        try:
            browser = pw.chromium.launch(channel=ch, headless=True) if ch else pw.chromium.launch(headless=True)
            break
        except Exception:
            continue
    if browser is None:
        pw.stop(); srv.shutdown(); mp.undo()
        pytest.skip("Chromium unavailable")

    try:
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        pg = ctx.new_page()
        pg.add_init_script("window.__API_TIMEOUT_MS__ = 300;")
        ev_dir = Path(os.environ.get("STOCK_E2E_ARTIFACTS") or (tmp_path / "evidence"))
        ev_dir.mkdir(parents=True, exist_ok=True)

        # 1) Honesty / Empty states: AI Research hidden in nav when unconfigured, News panel hidden when no feeds
        pg.goto(url + "/?t=1#/overview")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg.evaluate("() => Boolean(document.querySelector('#view h1')) && document.getElementById('api-state')?.textContent === 'API reachable'"):
                break
            time.sleep(0.1)

        assert pg.is_hidden(".rail nav a[href='#/ai']")
        pg.screenshot(path=str(ev_dir / "sprint7_phase1_overview.png"))

        pg.goto(url + "/?t=2#/ai")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "not configured" in pg.inner_text("#view").lower():
                break
            time.sleep(0.1)
        ai_txt = pg.inner_text("#view")
        assert "Fully Operational" not in ai_txt
        assert "missing key" not in ai_txt.lower()
        pg.screenshot(path=str(ev_dir / "sprint7_phase1_ai_empty.png"))

        pg.goto(url + "/static/theme-init.js")
        pg.evaluate("() => localStorage.setItem('ws.symbol', JSON.stringify('AAPL'))")
        pg.goto(url + "/?t=3#/research")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg.locator("#view canvas").count() >= 1:
                break
            time.sleep(0.1)
        news_visible = pg.evaluate(
            "() => [...document.querySelectorAll('#view section.pan')].some(s => s.querySelector('h2')?.textContent === 'News' && !s.hidden)"
        )
        assert not news_visible
        pg.screenshot(path=str(ev_dir / "sprint7_phase1_research_no_news.png"))

        # 2) Timeout + Retry on GET read (/history on Overview) + recovery when delay removed
        delay_mode = {"history": True}
        def handle_history(route):
            if delay_mode["history"]:
                time.sleep(0.6)
            route.continue_()

        pg.route("**/api/v2/history?*", handle_history)
        pg.goto(url + "/?t=4#/overview")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "Request timed out" in pg.inner_text("#view"):
                break
            time.sleep(0.1)
        assert pg.inner_text("#view").count("Request timed out") == 1
        assert pg.locator("#view button:has-text('Retry')").count() >= 1
        pg.screenshot(path=str(ev_dir / "sprint7_phase1_timeout_retry.png"))

        delay_mode["history"] = False
        pg.locator("#view button:has-text('Retry')").first.click()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg.locator("#view canvas").count() >= 1 and "Request timed out" not in pg.inner_text("#view"):
                break
            time.sleep(0.1)
        assert pg.locator("#view canvas").count() >= 1

        # 3) PR-026: Mutation POST timeout on REAL /watchlists/*/symbols route must NOT offer Retry
        pg.unroute("**/api/v2/history?*")
        wl_hits = {"symbols": 0}
        def slow_wl_symbols(route):
            wl_hits["symbols"] += 1
            time.sleep(0.6)
            route.continue_()

        pg.route("**/api/v2/watchlists/*/symbols", slow_wl_symbols)
        pg.fill("#wl-in", "MSFT")
        pg.locator("form button:has-text('Add')").click()
        timed_out_text = ""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            txt = pg.inner_text("#view")
            if "did not respond" in txt.lower():
                timed_out_text = txt
                break
            time.sleep(0.1)
        assert wl_hits["symbols"] >= 1, "Watchlist POST route was never intercepted"
        assert "did not respond" in timed_out_text.lower(), f"Expected timeout banner, got: {timed_out_text}"
        assert pg.locator("#view button:has-text('Retry')").count() == 0

        # 3a) PR-032: Secondary GET view (Alerts) offers Retry on GET timeout
        pg.unroute("**/api/v2/watchlists/*/symbols")
        al_delay = {"on": True}
        def slow_alerts(route):
            if al_delay["on"]:
                time.sleep(0.6)
            route.continue_()
        pg.route("**/api/v2/alerts?*", slow_alerts)
        pg.goto(url + "/?t=4a#/alerts")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "request timed out" in pg.inner_text("#view").lower():
                break
            time.sleep(0.1)
        assert "request timed out" in pg.inner_text("#view").lower()
        assert pg.locator("#view button:has-text('Retry')").count() >= 1
        al_delay["on"] = False
        pg.locator("#view button:has-text('Retry')").first.click()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "Your alerts" in pg.inner_text("#view"):
                break
            time.sleep(0.1)
        assert "Your alerts" in pg.inner_text("#view")
        pg.unroute("**/api/v2/alerts?*")

        # 3b) PR-024: Delayed / failing AAPL quote + history must NOT overwrite newer MSFT selection across UI
        ctx_race = browser.new_context(viewport={"width": 1440, "height": 900})
        pg2s = ctx_race.new_page()
        pg2s.goto(url + "/?t=4b#/overview")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "Market Overview" in pg2s.inner_text("#view"):
                break
            time.sleep(0.1)

        def race_history(route):
            if "symbol=AAPL" in route.request.url:
                time.sleep(0.6)
            route.continue_()

        pg2s.route("**/api/v2/history?*", race_history)
        delay_quote["aapl_sleep"] = 0.7
        pg2s.click("#top-pills .pill[data-sym='AAPL']")
        time.sleep(0.05)
        pg2s.click("#top-pills .pill[data-sym='NVDA']")
        time.sleep(0.05)
        pg2s.click("#top-pills .pill[data-sym='MSFT']")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            qtxt = pg2s.inner_text("#quote")
            vtxt = pg2s.inner_text("#view")
            if "MSFT" in qtxt and "222.22" in qtxt and "MSFT daily prices" in vtxt:
                break
            time.sleep(0.05)
        time.sleep(0.85)  # wait past slow AAPL quote + history completion
        assert "MSFT" in pg2s.inner_text("#quote") and "222.22" in pg2s.inner_text("#quote")
        assert "111.11" not in pg2s.inner_text("#quote") and "AAPL" not in pg2s.inner_text("#quote")
        assert "MSFT" in pg2s.inner_text("#rft-session")
        assert "MSFT" in pg2s.inner_text("#ov-hero") and "222.22" in pg2s.inner_text("#ov-hero")
        assert "MSFT daily prices" in pg2s.inner_text("#view")
        assert "AAPL daily prices" not in pg2s.inner_text("#view")

        # Also test delayed AAPL quote failure does not taint healthy MSFT quote
        delay_quote["aapl_sleep"] = 0.5
        delay_quote["aapl_fail"] = True
        pg2s.click("#top-pills .pill[data-sym='AAPL']")
        time.sleep(0.05)
        pg2s.click("#top-pills .pill[data-sym='MSFT']")
        time.sleep(0.75)
        assert "MSFT" in pg2s.inner_text("#quote") and "222.22" in pg2s.inner_text("#quote")
        assert "unavailable" not in pg2s.inner_text("#quote").lower()
        delay_quote["aapl_sleep"] = 0.0
        delay_quote["aapl_fail"] = False
        pg2s.close()

        # 3c) PR-027: 'g a' keyboard shortcut and #kbd-help respect hidden AI nav when unconfigured
        pg_kbd = ctx_race.new_page()
        pg_kbd.goto(url + "/?t=4c#/overview")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg_kbd.evaluate("() => document.getElementById('api-state')?.textContent === 'API reachable'"):
                break
            time.sleep(0.1)
        pg_kbd.click("#view h1")
        pg_kbd.keyboard.press("g")
        pg_kbd.keyboard.press("a")
        time.sleep(0.25)
        assert pg_kbd.evaluate("() => location.hash") == "#/overview"
        pg_kbd.keyboard.press("?")
        time.sleep(0.2)
        assert pg_kbd.locator("#kbd-help").is_visible()
        assert "AI Research" not in pg_kbd.inner_text("#kbd-help")
        pg_kbd.keyboard.press("Escape")
        # Other g shortcuts (e.g. g w) still work
        pg_kbd.keyboard.press("g")
        pg_kbd.keyboard.press("w")
        time.sleep(0.2)
        assert pg_kbd.evaluate("() => location.hash") == "#/watchlists"

        # When AI provider IS configured, 'g a' works and help lists AI Research
        from ai_integrations import providers
        mp_ai = pytest.MonkeyPatch()
        try:
            mp_ai.setattr(config, "OPENAI_API_KEY", "sk-test-audit-only", raising=False)
            mp_ai.setattr(providers, "_registry", None)
            pg_kbd.goto(url + "/?t=4d#/overview")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg_kbd.evaluate("() => document.getElementById('api-state')?.textContent === 'API reachable' && !document.querySelector('.rail nav a[href=\"#/ai\"]')?.hidden"):
                    break
                time.sleep(0.1)
            pg_kbd.click("#view h1")
            pg_kbd.keyboard.press("g")
            pg_kbd.keyboard.press("a")
            time.sleep(0.25)
            assert pg_kbd.evaluate("() => location.hash") == "#/ai"
            pg_kbd.keyboard.press("?")
            time.sleep(0.2)
            assert "AI Research" in pg_kbd.inner_text("#kbd-help")
            pg_kbd.keyboard.press("Escape")
        finally:
            mp_ai.undo()
        pg_kbd.close()

        # 3d) PR-028: #/evaluation & #/backtest hide "Open Forecast Lab" prompt when forecasting disabled
        mp_fc = pytest.MonkeyPatch()
        try:
            mp_fc.setenv("FLASK_ENV", "production")
            mp_fc.setenv("WEBAPP_AUTH_ENABLED", "false")
            mp_fc.delenv("FORECASTING_ENABLED", raising=False)
            pg_fc = ctx_race.new_page()
            for rt in ("evaluation", "backtest"):
                pg_fc.goto(url + f"/?t=fc_{rt}#/{rt}")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if "disabled" in pg_fc.inner_text("#view").lower():
                        break
                    time.sleep(0.1)
                txt = pg_fc.inner_text("#view")
                assert "Forecasting disabled on cloud host" in txt
                assert "Open Forecast Lab" not in txt
            pg_fc.close()
        finally:
            mp_fc.undo()

        # Local-enabled state restores Open Forecast Lab button on empty evaluation/backtest
        pg_fc2 = ctx_race.new_page()
        pg_fc2.goto(url + "/?t=fc_local#/evaluation")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "No forecast yet" in pg_fc2.inner_text("#view"):
                break
            time.sleep(0.1)
        assert pg_fc2.locator("#view a:has-text('Open Forecast Lab')").count() == 1
        pg_fc2.close()
        ctx_race.close()
        ctx.close()

        # 4) In-app SPA auth modal E2E when WEBAPP_AUTH_ENABLED=true (simulating Vercel static proxy over /api/*)
        mp2 = pytest.MonkeyPatch()
        try:
            pwd_ok = "ModalPass!2026"
            mp2.setattr(config, "WEBAPP_AUTH_ENABLED", True, raising=False)
            mp2.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin", raising=False)
            mp2.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash(pwd_ok), raising=False)
            ctx2 = browser.new_context(viewport={"width": 1440, "height": 900})
            pg2 = ctx2.new_page()
            # Intercept HTML document '/' to serve the static public/index.html shell directly (like Vercel does)
            index_html = (ROOT / "public" / "index.html").read_text(encoding="utf-8")
            pg2.route(url + "/?*", lambda r: r.fulfill(status=200, content_type="text/html", body=index_html))
            pg2.goto(url + "/?t=5#/overview")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg2.locator("#auth-modal").is_visible():
                    break
                time.sleep(0.1)
            assert pg2.locator("#auth-modal").is_visible()
            pg2.screenshot(path=str(ev_dir / "sprint7_phase1_auth_modal.png"))

            pg2.fill("#auth-p", "wrong")
            pg2.click("#auth-modal button[type='submit']")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if "invalid" in pg2.inner_text("#auth-modal").lower():
                    break
                time.sleep(0.1)

            pg2.fill("#auth-p", pwd_ok)
            pg2.click("#auth-modal button[type='submit']")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if not pg2.locator("#auth-modal").count() and pg2.locator("#rft-auth-box button:has-text('Sign Out')").is_visible():
                    break
                time.sleep(0.1)
            assert pg2.locator("#rft-auth-box button:has-text('Sign Out')").is_visible()

            # Sign out clears session and prompts again
            pg2.click("#rft-auth-box button:has-text('Sign Out')")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg2.locator("#auth-modal").is_visible():
                    break
                time.sleep(0.1)
            assert pg2.locator("#auth-modal").is_visible()
            ctx2.close()

            # 5) PR-030: /auth/status 500 stops silent overview load and signed-out state stops background polls
            ctx3 = browser.new_context(viewport={"width": 1440, "height": 900})
            pg3 = ctx3.new_page()
            pg3.route(url + "/?*", lambda r: r.fulfill(status=200, content_type="text/html", body=index_html))
            auth_fail = {"on": True}
            other_reqs = []
            def intercept_auth(route):
                if auth_fail["on"]:
                    route.fulfill(status=500, content_type="application/json", body='{"error":"down"}')
                else:
                    route.continue_()
            pg3.route("**/api/v2/auth/status", intercept_auth)
            pg3.route("**/api/v2/meta", lambda r: (other_reqs.append(r.request.url), r.continue_()))
            pg3.goto(url + "/?t=6#/overview")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if "Authentication Status Unavailable" in pg3.inner_text("#view"):
                    break
                time.sleep(0.1)
            assert "Authentication Status Unavailable" in pg3.inner_text("#view")
            assert other_reqs == []
            auth_fail["on"] = False
            pg3.locator("#view button:has-text('Retry')").click()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg3.locator("#auth-modal").is_visible():
                    break
                time.sleep(0.1)
            assert pg3.locator("#auth-modal").is_visible()

            # Signed-out polling check: even with refresh=1s stored, no quote/quotes polls fire while modal open
            quote_polls = []
            pg3.route("**/api/v2/quote*", lambda r: (quote_polls.append(r.request.url), r.continue_()))
            pg3.evaluate("() => localStorage.setItem('ws.prefs', JSON.stringify({period:'1y',refresh:1,fperiod:'2y',epochs:15}))")
            pg3.reload()
            time.sleep(1.3)
            assert quote_polls == [], f"Unexpected background polling while signed out: {quote_polls}"
            ctx3.close()
        finally:
            mp2.undo()
    finally:
        browser.close(); pw.stop(); srv.shutdown(); mp.undo()


# --------------------------------------------------------------------------- PR-031: Transactional Backup Restore

def test_workstation_backup_restore_is_transactional_with_failure_injection(tmp_path, monkeypatch):
    """Verify validation, preparation, partial-failure rollback, optional stores, and data preservation."""
    import alerts
    import json_store
    import research_store
    import screener_presets
    import watchlists
    import workstation_backup as wb

    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "pr.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "al.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "res.json"))

    # Seed initial state across stores
    w_orig = watchlists.create("OriginalWL")
    p_orig = screener_presets.create("OriginalPreset", {"universe": "us_large_caps", "filters": {}})
    a_orig = alerts.create("AAPL", {"type": "price_above", "threshold": 150})
    r_orig = research_store.create_note("AAPL", "Orig Note", "Original research text")

    # Export snapshot A and mutate it to prepare Backup B
    backup_b = wb.export()
    backup_b["stores"]["watchlists"]["watchlists"][0]["name"] = "RestoredWL"
    backup_b["stores"]["alerts"]["alerts"][0]["symbol"] = "MSFT"

    wl_bytes_before = Path(config.WATCHLIST_PATH).read_bytes()
    wl_bak_before = Path(config.WATCHLIST_PATH + ".bak").read_bytes() if Path(config.WATCHLIST_PATH + ".bak").exists() else None

    # 1. Invalid backup format/version -> untouched
    for bad in ({"format": "bad"}, {"format": wb.FORMAT, "version": 99, "stores": {}}, {"format": wb.FORMAT, "version": 1, "stores": {"unknown": {}}}):
        with pytest.raises(json_store.StoreError):
            wb.restore(bad, True)
    assert Path(config.WATCHLIST_PATH).read_bytes() == wl_bytes_before

    # 2. Invalid individual store -> untouched
    bad_store = json.loads(json.dumps(backup_b))
    bad_store["stores"]["alerts"]["alerts"] = "invalid"
    with pytest.raises(json_store.StoreError) as exc:
        wb.restore(bad_store, True)
    assert exc.value.code == "invalid_backup"
    assert [w["name"] for w in watchlists.list_all()["watchlists"]] == ["Default", "OriginalWL"]

    # 3. Failure before first write (e.g. corrupt target store raises StateUnreadable in Stage 1) -> zero writes
    al_path = Path(config.ALERTS_PATH)
    al_saved = al_path.read_bytes()
    al_path.write_bytes(b"{corrupt-json")
    try:
        with pytest.raises(json_store.StateUnreadable):
            wb.restore(backup_b, True)
        assert Path(config.WATCHLIST_PATH).read_bytes() == wl_bytes_before
        assert al_path.read_bytes() == b"{corrupt-json"
    finally:
        al_path.write_bytes(al_saved)

    # 4 & 5. Failure between store replacements (atomic_write raises on alerts target) -> rollback prior stores!
    orig_atomic_write = json_store.atomic_write
    def fail_on_alerts_main(path, data, label):
        if os.path.abspath(path) == os.path.abspath(config.ALERTS_PATH):
            raise json_store.StorageError("Simulated disk failure on alerts")
        return orig_atomic_write(path, data, label)

    with monkeypatch.context() as mc:
        mc.setattr(json_store, "atomic_write", fail_on_alerts_main)
        with pytest.raises(json_store.StorageError, match="rolled back"):
            wb.restore(backup_b, True)

    # After rollback: watchlists, presets, alerts, research must equal exact pre-restore data + .bak preserved!
    assert Path(config.WATCHLIST_PATH).read_bytes() == wl_bytes_before
    if wl_bak_before is not None:
        assert Path(config.WATCHLIST_PATH + ".bak").read_bytes() == wl_bak_before
    assert [w["name"] for w in watchlists.list_all()["watchlists"]] == ["Default", "OriginalWL"]
    assert screener_presets.get(p_orig["id"])["name"] == "OriginalPreset"
    assert alerts.get(a_orig["id"])["symbol"] == "AAPL"
    assert research_store.get_note(r_orig["id"])["title"] == "Orig Note"

    # 4b. Rollback when a previously non-existent store (raw is None) was written before later store failed
    pr_path = Path(config.SCREENER_PRESETS_PATH)
    pr_path.unlink()
    if Path(config.SCREENER_PRESETS_PATH + ".bak").exists():
        Path(config.SCREENER_PRESETS_PATH + ".bak").unlink()

    def fail_on_wl_main(path, data, label):
        if os.path.abspath(path) == os.path.abspath(config.WATCHLIST_PATH):
            raise json_store.StorageError("Simulated failure after screener_presets commit")
        return orig_atomic_write(path, data, label)

    with monkeypatch.context() as mc:
        mc.setattr(json_store, "atomic_write", fail_on_wl_main)
        with pytest.raises(json_store.StorageError, match="rolled back"):
            wb.restore(backup_b, True)
    assert not pr_path.exists()  # orphan file cleaned back to exact pre-restore absence

    # Restore pr_path cleanly for remaining tests
    pr_path.write_bytes(json_store.serialize({"version": 1, "revision": 1, "presets": []}))

    # 6. Successful full restore + revisions strictly advance + .bak kept
    rev_wl_before = watchlists.list_all()["revision"]
    out = wb.restore(backup_b, True)
    assert set(out["restored"]) == {"watchlists", "screener_presets", "alerts", "research"}
    assert watchlists.list_all()["revision"] > rev_wl_before
    assert watchlists.list_all()["watchlists"][0]["name"] == "RestoredWL"
    assert alerts.get(a_orig["id"])["symbol"] == "MSFT"
    assert Path(config.WATCHLIST_PATH + ".bak").exists()

    # 7 & 8. Restore with optional subset of stores preserves non-included stores untouched
    subset_payload = {"format": wb.FORMAT, "version": wb.VERSION, "stores": {"alerts": backup_b["stores"]["alerts"]}}
    subset_payload["stores"]["alerts"]["alerts"][0]["symbol"] = "NVDA"
    out_sub = wb.restore(subset_payload, True)
    assert out_sub["restored"] == {"alerts": 1}
    assert alerts.get(a_orig["id"])["symbol"] == "NVDA"
    assert watchlists.list_all()["watchlists"][0]["name"] == "RestoredWL"
    assert research_store.get_note(r_orig["id"])["title"] == "Orig Note"


# --------------------------------------------------------------------------- PR-033 & PR-034: P3 Cleanup

def test_p3_signed_out_forecast_restore_and_meta_fail_closed(tmp_path):
    """PR-033 & PR-034: signed-out reload fires zero /forecast/result calls, restores on sign-in,
    and /meta 500 or timeout fails UI feature gates closed with working Retry recovery."""
    if os.environ.get("STOCK_E2E", "1") == "0":
        pytest.skip("STOCK_E2E=0")
    sync_api = pytest.importorskip("playwright.sync_api")
    from werkzeug.serving import make_server
    import threading
    import app as webapp
    from ai_integrations import providers
    from webapp import api_v2

    mp = pytest.MonkeyPatch()
    mp.delenv("FLASK_ENV", raising=False)
    mp.delenv("RENDER", raising=False)
    mp.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    mp.setattr(config, "RESEARCH_PATH", str(tmp_path / "res.json"))
    mp.setattr(config, "ALERTS_PATH", str(tmp_path / "al.json"))
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    api_v2._hits.clear()
    bars = fixture_bars(200, seed=5, start="2024-06-01")
    mp.setattr(md, "_service", md.MarketDataService([Fake("yahoo", raw=raw(price=float(bars["Close"].iloc[-1])))]))
    mp.setattr("data_sources.yfinance_source.fetch", lambda *a, **k: bars.copy())

    # Seed one valid cached forecast result for AAPL
    fc_key = "p3-aapl-key"
    with fs._lock:
        fs._RESULTS[fc_key] = {
            "ts": time.time(),
            "payload": {
                "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "US/UNSPECIFIED", "currency": "USD"},
                "as_of_bar": "2025-01-10", "horizon": "next trading day", "data_provider": "yahoo",
                "last_close": 200.0, "final_price": 201.0, "pct_change": 0.5,
                "target": {"lstm": "return", "currency": "USD", "adjustment": "adjusted"},
                "weights_used": {"linear_regression": 0.0, "lstm": 1.0, "ai": 0.0},
                "components": {"linear_regression": 199.5, "lstm": 201.0},
                "interval": {"status": "unavailable", "message": "test"},
                "heuristic_confidence_legacy": {"label": "low", "note": "test"},
                "training": {"data_first_bar": "2024-06-01", "data_last_bar": "2025-01-10", "train_rows": 150, "test_rows": 50,
                             "lookback": 30, "train_test_split": 0.8, "seed": 42, "lstm_source": "test", "epochs": 1,
                             "lstm_training_data_ends": "2025-01-10", "first_evaluated_date": "2024-11-01"},
                "timings_ms": {}, "generated_ts": "2025-01-10T21:00:00+00:00",
                "evaluation_summary": "Naive baseline not beaten", "disclaimer": "Experimental only.",
                "evaluation": {
                    "period": {"start": "2024-11-01", "end": "2025-01-10"}, "n_obs": 1, "beats_naive": False,
                    "conclusion": "Test evaluation", "status": "ok",
                    "horizon": {"definition": "t+1"}, "mase_note": "", "ci_note": "", "target": "close",
                    "models": [{"model": "naive", "n_obs": 1, "mae": 1.0, "rmse": 1.0, "return_rmse": 0.01,
                                "mape": 0.5, "directional_accuracy_pct": 50.0, "mase": 1.0, "rmse_improvement_vs_naive_pct": 0.0}],
                    "series": [{"date": "2025-01-10", "actual": 200.0, "naive": 199.0, "lstm": 201.0, "lr_lstm_ensemble": 201.0}],
                    "residual_series": {"lr_lstm_ensemble": [{"date": "2025-01-10", "residual": -1.0}]},
                    "interval_evaluation": {"status": "unavailable", "message": "test"},
                    "walk_forward": {},
                },
            },
        }

    srv = make_server("127.0.0.1", 0, webapp.app, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    url = f"http://127.0.0.1:{srv.server_port}"

    try:
        pw = sync_api.sync_playwright().start()
    except Exception as e:
        fs._RESULTS.pop(fc_key, None); srv.shutdown(); mp.undo()
        pytest.skip(f"Playwright unavailable: {e}")

    browser = None
    for ch in ("chrome", "msedge", None):
        try:
            browser = pw.chromium.launch(channel=ch, headless=True) if ch else pw.chromium.launch(headless=True)
            break
        except Exception:
            continue
    if browser is None:
        pw.stop(); fs._RESULTS.pop(fc_key, None); srv.shutdown(); mp.undo()
        pytest.skip("Chromium unavailable")

    index_html = (ROOT / "public" / "index.html").read_text(encoding="utf-8")
    try:
        # A) PR-033: Signed-out reload with cached ws.fkey does NOT hit /forecast/result; sign-in restores it; sign-out clears it
        pwd_ok = "P3Pass!2026"
        with mp.context() as mc:
            mc.setattr(config, "WEBAPP_AUTH_ENABLED", True, raising=False)
            mc.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin", raising=False)
            mc.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash(pwd_ok), raising=False)

            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            pg = ctx.new_page()
            fc_reqs = []
            pg.route(url + "/?*", lambda r: r.fulfill(status=200, content_type="text/html", body=index_html))
            pg.route("**/api/v2/forecast/result*", lambda r: (fc_reqs.append(r.request.url), r.continue_()))
            pg.goto(url + "/static/theme-init.js")
            pg.evaluate(
                "k => { localStorage.setItem('ws.symbol', JSON.stringify('AAPL')); "
                "sessionStorage.setItem('ws.fkey', JSON.stringify({symbol: 'AAPL', key: k})); }",
                fc_key,
            )
            pg.goto(url + "/?p3=1#/evaluation")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg.locator("#auth-modal").is_visible():
                    break
                time.sleep(0.1)
            time.sleep(0.4)
            assert fc_reqs == [], f"Signed-out reload fired /forecast/result: {fc_reqs}"

            # Sign in -> saved forecast restores once without duplicates and evaluation table appears
            pg.fill("#auth-p", pwd_ok)
            pg.click("#auth-modal button[type='submit']")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if "Out-of-sample comparison" in pg.inner_text("#view"):
                    break
                time.sleep(0.1)
            assert len(fc_reqs) == 1
            assert "Out-of-sample comparison" in pg.inner_text("#view")

            # Sign out clears session & modal guards view
            pg.click("#rft-auth-box button:has-text('Sign Out')")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg.locator("#auth-modal").is_visible():
                    break
                time.sleep(0.1)
            assert pg.locator("#auth-modal").is_visible()
            ctx.close()

        # B) PR-034: /api/v2/meta 500 -> AI & forecasting fail closed; Retry recovers (both configured & unconfigured)
        ctx2 = browser.new_context(viewport={"width": 1440, "height": 900})
        pg2 = ctx2.new_page()
        meta_mode = {"fail": True}

        def handle_meta(route):
            if meta_mode["fail"]:
                route.fulfill(status=500, content_type="application/json", body='{"error":"meta_down"}')
            else:
                route.continue_()

        pg2.route("**/api/v2/meta", handle_meta)
        pg2.goto(url + "/static/theme-init.js")
        pg2.evaluate("() => localStorage.setItem('ws.symbol', JSON.stringify('AAPL'))")
        pg2.goto(url + "/?p3=2#/overview")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "Forecast Capabilities Unverified" in pg2.inner_text("#view"):
                break
            time.sleep(0.1)

        ov_txt = pg2.inner_text("#view")
        assert "Forecast Capabilities Unverified" in ov_txt
        assert "Open Forecast Lab" not in ov_txt
        assert "Unknown (capabilities unavailable)" in ov_txt
        assert pg2.is_hidden(".rail nav a[href='#/ai']")

        # g a blocked & AI Research hidden in #kbd-help
        pg2.click("#view h1")
        pg2.keyboard.press("g")
        pg2.keyboard.press("a")
        time.sleep(0.25)
        assert pg2.evaluate("() => location.hash") == "#/overview"
        pg2.keyboard.press("?")
        time.sleep(0.2)
        assert "AI Research" not in pg2.inner_text("#kbd-help")
        pg2.keyboard.press("Escape")

        # Direct #/ai fails closed & does not claim keys are configured
        pg2.goto(url + "/?p3=3#/ai")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "Could not verify" in pg2.inner_text("#view") or "Request failed (500)" in pg2.inner_text("#view"):
                break
            time.sleep(0.1)
        assert pg2.locator("#gen").count() == 1 and pg2.is_hidden("#gen")
        assert "not configured" not in pg2.inner_text("#view").lower()

        # #/forecast & #/evaluation fail closed with disabled run / no Open Forecast Lab + working Retry
        pg2.goto(url + "/?p3=4#/forecast")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg2.locator("#run").count():
                break
            time.sleep(0.1)
        assert pg2.is_disabled("#run")
        assert "Capabilities Unavailable" in pg2.inner_text("#run")

        pg2.goto(url + "/?p3=5#/evaluation")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg2.locator("#view button:has-text('Retry')").count() >= 1:
                break
            time.sleep(0.1)
        assert "Open Forecast Lab" not in pg2.inner_text("#view")

        # Recover /meta with AI configured & local forecasting enabled -> Retry restores Open Forecast Lab + g a
        with mp.context() as mc_ai:
            mc_ai.setattr(config, "OPENAI_API_KEY", "sk-test-p3-audit", raising=False)
            mc_ai.setattr(providers, "_registry", None)
            meta_mode["fail"] = False
            pg2.locator("#view button:has-text('Retry')").first.click()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if pg2.locator("#view a:has-text('Open Forecast Lab')").count() == 1:
                    break
                time.sleep(0.1)
            assert pg2.locator("#view a:has-text('Open Forecast Lab')").count() == 1
            pg2.click("#view h1")
            pg2.keyboard.press("g")
            pg2.keyboard.press("a")
            time.sleep(0.25)
            assert pg2.evaluate("() => location.hash") == "#/ai"
        ctx2.close()

        # C) PR-034: /meta timeout also fails closed and shows timeout Retry cleanly
        ctx3 = browser.new_context(viewport={"width": 1440, "height": 900})
        pg3 = ctx3.new_page()
        pg3.add_init_script("window.__API_TIMEOUT_MS__ = 250;")
        timeout_meta = {"on": True}
        pg3.route("**/api/v2/meta", lambda r: (time.sleep(0.55) if timeout_meta["on"] else None, r.continue_()))
        pg3.goto(url + "/?p3=6#/evaluation")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if "request timed out" in pg3.inner_text("#view").lower():
                break
            time.sleep(0.1)
        assert "request timed out" in pg3.inner_text("#view").lower()
        assert "Open Forecast Lab" not in pg3.inner_text("#view")
        assert pg3.is_hidden(".rail nav a[href='#/ai']")
        timeout_meta["on"] = False
        pg3.locator("#view button:has-text('Retry')").first.click()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if pg3.locator("#view a:has-text('Open Forecast Lab')").count() == 1:
                break
            time.sleep(0.1)
        assert pg3.locator("#view a:has-text('Open Forecast Lab')").count() == 1
        ctx3.close()
    finally:
        fs._RESULTS.pop(fc_key, None)
        browser.close(); pw.stop(); srv.shutdown(); mp.undo()
