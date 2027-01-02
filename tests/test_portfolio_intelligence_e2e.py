"""Sprint 5: Portfolio Intelligence in a real browser (Playwright + local Chrome/Edge), fully offline.

Real Flask app, real analytics module, real page scripts. Test-only stubs: synthetic daily history (fake yfinance fetch), a
per-symbol fake quote provider, and the paper portfolio / trade log files in a temporary directory. The page must stay
read-only: it may only send GET requests. Skips when Playwright or a Chromium browser is unavailable.
"""
import csv
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

if os.environ.get("STOCK_E2E", "1") == "0":
    pytest.skip("STOCK_E2E=0", allow_module_level=True)
sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]

import config                                    # noqa: E402
import market_data as md                         # noqa: E402
import news_feed                                 # noqa: E402
import portfolio_analytics as pa                 # noqa: E402
from tests.test_portfolio_analytics import Quotes, TRADE_FIELDS  # noqa: E402

DAYS = pd.bdate_range(end="2026-11-20", periods=252)


def synth(ticker, period, interval, **_):
    rng = np.random.default_rng(abs(hash((ticker, "s5e2e"))) % 2**31)
    close = 150.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, len(DAYS))))
    return pd.DataFrame({"Open": close, "High": close * 1.003, "Low": close * 0.997, "Close": close, "Volume": 5e5}, index=DAYS)


QUOTES = {"AAPL": (150.0, 148.0, "USD"), "MSFT": (300.0, 303.0, "USD"), "NVDA": (120.0, 119.0, "USD"), "TCS.NS": (4000.0, 3990.0, "INR")}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("s5_e2e")
    mp = pytest.MonkeyPatch()
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY", "RENDER"):
        mp.delenv(k, raising=False)
    mp.setenv("ENABLE_LIVE_TRADING", "false")
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp / "trade_log.csv"))
    mp.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp / "ledger.json"))
    mp.setattr(config, "CHECKPOINT_DIR", str(tmp / "ck"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    mp.setattr(md, "_service", md.MarketDataService([Quotes(QUOTES)]))
    import data_sources.yfinance_source as ys
    mp.setattr(ys, "fetch", synth)
    mp.setattr(news_feed, "get_news", lambda *a, **k: {"status": "not_configured", "message": "none", "items": [], "errors": []})
    from werkzeug.serving import make_server
    from webapp.app import app
    from webapp import api_v2
    api_v2._hits.clear()
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield {"url": f"http://127.0.0.1:{srv.server_port}", "tmp": tmp}
    finally:
        srv.shutdown(); th.join(timeout=10); mp.undo()


@pytest.fixture(scope="module")
def browser():
    try:
        pw = sync_api.sync_playwright().start()
    except Exception as e:                                   # pragma: no cover - environment
        pytest.skip(f"Playwright could not start: {e}")
    b = None
    for channel in ("chrome", "msedge", None):
        try:
            b = pw.chromium.launch(channel=channel, headless=True) if channel else pw.chromium.launch(headless=True)
            break
        except Exception:
            continue
    if b is None:
        pw.stop(); pytest.skip("No Chromium-family browser available for Playwright")
    yield b
    b.close(); pw.stop()


def portfolio(server, holdings, cash, avg=None, trades=None):
    pa._CACHE.clear()
    doc = {"cash": cash, "holdings": holdings, "avg_price": avg or {s: QUOTES[s][0] * 0.9 for s in holdings}}
    (server["tmp"] / "paper.json").write_text(json.dumps(doc))
    log = server["tmp"] / "trade_log.csv"
    if log.exists():
        log.unlink()
    if trades:
        with open(log, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=TRADE_FIELDS); w.writeheader()
            for ts, tic, act, qty, px in trades:
                w.writerow({"timestamp": ts, "ticker": tic, "action": act, "mode": "paper", "broker": "paper", "predicted_pct_change": "0",
                            "current_price": f"{px:.4f}", "predicted_price": f"{px:.4f}", "quantity": qty, "order_value": f"{qty * px:.2f}",
                            "status": "FILLED", "broker_order_id": "x", "message": ""})


@pytest.fixture
def page(browser, server):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    pg.errors, pg.writes = [], []
    pg.on("console", lambda m: m.type == "error" and pg.errors.append(m.text))
    pg.on("pageerror", lambda e: pg.errors.append(f"pageerror: {e}"))
    pg.on("request", lambda r: r.method != "GET" and "/api/v2/" in r.url and pg.writes.append(r.url))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(server["url"]) else r.abort())
    pg.base = server["url"]
    yield pg
    assert pg.errors == [], pg.errors
    assert pg.writes == [], pg.writes                       # the page never sends a state-changing request
    ctx.close()


def wait_js(pg, expr, timeout=20.0, what=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pg.evaluate("() => Boolean(" + expr + ")"):
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what or expr}")


def open_pi(pg, tab="overview", theme=None, cfg=None):
    pg.goto(pg.base + "/static/theme-init.js")
    pg.evaluate("""([tab, theme, cfg]) => { localStorage.clear(); localStorage.setItem('ws.pi', JSON.stringify(Object.assign({ tab }, cfg || {})));
                   if (theme) localStorage.setItem('ws.theme', JSON.stringify(theme)); }""", [tab, theme, cfg])
    pg.goto(f"{pg.base}/?e2e={time.time_ns()}#/intelligence")
    wait_js(pg, "document.querySelector('#pi-root') && document.querySelector('#pi-root').getAttribute('aria-busy') === 'false'",
            what="analytics to load")


def text(pg, sel):
    return pg.evaluate("s => (document.querySelector(s) || {}).textContent || ''", sel)


def test_no_portfolio_shows_an_empty_state(page, server):
    (server["tmp"] / "paper.json").unlink(missing_ok=True); pa._CACHE.clear()
    open_pi(page)
    assert "No portfolio to analyse" in text(page, "#pi-panel-overview") and "No paper portfolio" in text(page, "#pi-panel-overview")
    assert not (server["tmp"] / "paper.json").exists()


def test_overview_tabs_and_keyboard(page, server):
    portfolio(server, {"AAPL": 20, "MSFT": 10, "NVDA": 5}, 5000.0, avg={"AAPL": 140.0, "MSFT": 310.0, "NVDA": 100.0})
    open_pi(page)
    ov = text(page, "#pi-panel-overview")
    # equity 5000 + 20x150 + 10x300 + 5x120 = 11600; unrealised 6600 - (2800 + 3100 + 500) = +200
    assert "USD 11,600.00" in ov and "+200.00" in ov and "Delayed" in ov
    assert page.locator("#pi-panel-overview tbody tr").count() == 3
    page.locator("#pi-tab-overview").focus()
    page.keyboard.press("ArrowRight")
    wait_js(page, "document.querySelector('#pi-tab-allocation').getAttribute('aria-selected') === 'true' && !document.querySelector('#pi-panel-allocation').hidden")
    assert page.evaluate("() => document.activeElement.id") == "pi-tab-allocation"
    al = text(page, "#pi-panel-allocation")
    assert "Concentration" in al and "Sector data is not available" in al and "HHI" in al
    page.keyboard.press("ArrowRight")
    wait_js(page, "document.querySelectorAll('#pi-panel-risk canvas').length >= 2", what="risk charts")
    risk = text(page, "#pi-panel-risk")
    assert "Hypothetical" in risk and "Risk contribution" in risk and "Correlation" in risk
    page.keyboard.press("ArrowRight")
    wait_js(page, "document.querySelector('#pi-panel-benchmark canvas')")
    assert "S&P 500" in text(page, "#pi-panel-benchmark") and "Beta" in text(page, "#pi-panel-benchmark")
    page.keyboard.press("End")
    assert "Sharpe ratio" in text(page, "#pi-panel-method") and "252 trading days" in text(page, "#pi-panel-method")
    page.locator("#pi-tab-performance").click()
    assert "Actual performance unavailable" in text(page, "#pi-panel-performance")
    # the chosen tab is remembered
    assert page.evaluate("() => JSON.parse(localStorage.getItem('ws.pi')).tab") == "performance"


def test_benchmark_and_risk_free_controls(page, server):
    portfolio(server, {"AAPL": 10}, 1000.0)
    open_pi(page, tab="benchmark")
    wait_js(page, "document.querySelector('#pi-panel-benchmark canvas')")
    reqs = []
    page.on("request", lambda r: "/portfolio/analytics" in r.url and reqs.append(r.url))
    page.select_option("#pi-bench", "none")
    wait_js(page, "document.querySelector('#pi-panel-benchmark').textContent.includes('No benchmark selected')")
    assert any("benchmark=none" in u for u in reqs)
    n = len(reqs)
    page.fill("#pi-rf", "25"); page.locator("#pi-rf").dispatch_event("change")
    wait_js(page, "document.querySelector('.pi-status').textContent.includes('between 0 and 20')")
    assert len(reqs) == n                                                               # invalid input: no request
    page.fill("#pi-rf", "6.5"); page.locator("#pi-rf").dispatch_event("change")
    wait_js(page, "document.querySelector('#pi-root').getAttribute('aria-busy') === 'false' && document.querySelector('.pi-status').textContent.includes('Calculated')")
    assert any("rf=6.5" in u for u in reqs)


def test_mixed_currencies_and_missing_quotes_are_explained(page, server):
    portfolio(server, {"AAPL": 10, "TCS.NS": 2}, 100.0)
    open_pi(page)
    assert "Totals not shown" in text(page, "#pi-panel-overview") and "more than one currency" in text(page, "#pi-panel-overview")
    page.locator("#pi-tab-allocation").click()
    assert "Allocation unavailable" in text(page, "#pi-panel-allocation")
    page.locator("#pi-tab-benchmark").click()
    assert "Choose a benchmark" in text(page, "#pi-panel-benchmark")
    portfolio(server, {"AAPL": 10, "AMZN": 1}, 100.0, avg={"AAPL": 100.0, "AMZN": 100.0})   # AMZN: no quote
    open_pi(page)
    ov = text(page, "#pi-panel-overview")
    assert "Missing or unusable quotes" in ov and "AMZN" in ov and "Totals not shown" in ov


def test_reconciled_history_is_shown_as_actual_performance(page, server):
    d0, d1 = DAYS[150].date().isoformat(), DAYS[200].date().isoformat()
    portfolio(server, {"AAPL": 6}, 9400.0, avg={"AAPL": 100.0},
              trades=[(d0 + "T10:00:00", "AAPL", "BUY", 10, 100.0), (d1 + "T10:00:00", "AAPL", "SELL", 4, 100.0)])
    open_pi(page, tab="performance")
    wait_js(page, "document.querySelector('#pi-panel-performance canvas')", what="equity chart")
    perf = text(page, "#pi-panel-performance")
    assert "Reconciled with the trade log" in perf and "2 paper fills" in perf and "10,000.00" in perf and "Monthly returns" in perf


def test_error_state(page, server):
    portfolio(server, {"AAPL": 1}, 1.0)
    page.route("**/api/v2/portfolio/analytics*", lambda r: r.fulfill(status=500, content_type="application/json",
               body=json.dumps({"error": "internal_error", "message": "Unexpected server error. See server logs."})))
    page.on("console", lambda m: None)
    open_pi(page)
    assert "Unexpected server error" in text(page, "#pi-panel-overview")
    page.errors.clear()                                                                  # the 500 above is deliberate


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_phone_layout_has_no_horizontal_overflow(browser, server, theme):
    portfolio(server, {"AAPL": 20, "MSFT": 10, "NVDA": 5}, 5000.0)
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(server["url"]) else r.abort())
    pg.base = server["url"]
    try:
        open_pi(pg, theme=theme)
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == theme
        for tab in ("overview", "allocation", "risk", "benchmark", "performance", "method"):
            pg.locator(f"#pi-tab-{tab}").click()
            wait_js(pg, f"!document.querySelector('#pi-panel-{tab}').hidden")
            assert pg.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"), tab
        assert errors == []
    finally:
        ctx.close()
