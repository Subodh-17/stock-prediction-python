"""Watchlists and Market Screener in a real browser (Playwright + local Chrome/Edge), fully offline.

Runs the real Flask app, the real watchlist store (file in tmp_path, see tests/conftest.py), the real screener job runner
and the page's scripts. Test-only stubs (the app never substitutes data at runtime):
  * history source: data_sources.yfinance_source.fetch returns deterministic synthetic daily frames; FAILX fails,
    NODATAX has no data, SHORTX has 10 bars, SLOW* symbols take a while (to observe progress and cancellation);
  * quote provider: a fake "yahoo" provider; news: not configured.
The browser aborts every request that is not to the local test server. Paper/trade/ledger paths point into tmp.
Skips when Playwright or a Chromium-family browser is unavailable; opt out with STOCK_E2E=0.
"""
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
import forecast_service as fs                    # noqa: E402
import market_data as md                         # noqa: E402
import news_feed                                 # noqa: E402
import watchlists as wl                          # noqa: E402
from tests.test_v17_market_data import Fake, raw  # noqa: E402


def synth(ticker, period, interval, **_):
    from data_sources.base import DataSourceError
    if ticker == "FAILX":
        raise DataSourceError("upstream returned HTTP 500")
    if ticker == "NODATAX":
        raise DataSourceError("yfinance returned no data for 'NODATAX'")
    if ticker.startswith("SLOW"):
        time.sleep(0.8)
    rng = np.random.default_rng(abs(hash((ticker, interval, "s3e2e"))) % 2**31)
    n = 10 if ticker == "SHORTX" else 252
    idx = pd.date_range(end="2026-11-20", periods=n, freq="B")
    close = 150.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.012, n)))
    open_ = np.r_[150.0, close[:-1]]
    high, low = np.maximum(open_, close) * 1.004, np.minimum(open_, close) * 0.996
    vol = np.zeros(n) if ticker.startswith("^") else rng.integers(100_000, 900_000, n).astype(float)
    return pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("screener_e2e")
    mp = pytest.MonkeyPatch()
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY",
              "XAI_API_KEY", "GROK_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY"):
        mp.delenv(k, raising=False)
    mp.setenv("ENABLE_LIVE_TRADING", "false")
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp / "log.csv"))
    mp.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp / "ledger.json"))
    mp.setattr(config, "CHECKPOINT_DIR", str(tmp / "ck"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    mp.setattr(md, "_service", md.MarketDataService([Fake("yahoo", raw=raw(price=150.0))]))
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
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        for job in list(fs.JOBS.values()):                  # no scan may outlive the stubs
            if job.get("kind") == "screener":
                fs.wait_for(job, 30)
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


# Browsers log every non-2xx response as a console error. These tests trigger some on purpose (duplicate symbol 409,
# invalid symbol 400, a stubbed 429); anything else -- and every uncaught script error -- fails the test.
EXPECTED_HTTP = re.compile(r"Failed to load resource: the server responded with a status of (400|409|429)")


@pytest.fixture
def page(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    pg.console_errors = []
    pg.on("console", lambda m: m.type == "error" and not EXPECTED_HTTP.search(m.text) and pg.console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg.console_errors.append(f"pageerror: {e}"))
    pg.scan_posts = []
    pg.on("request", lambda r: r.method == "POST" and "/screener/scan" in r.url and pg.scan_posts.append(r.post_data))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base = base_url
    yield pg
    assert pg.console_errors == [], pg.console_errors
    ctx.close()


def wait_js(pg, expr, timeout=20.0, what=None):
    """Polls from Python: page.wait_for_function() would need 'unsafe-eval', which the app's CSP forbids."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pg.evaluate("() => Boolean(" + expr + ")"):
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what or expr}")


def open_view(pg, route, storage=None, theme=None):
    pg.goto(pg.base + "/static/theme-init.js")
    pg.evaluate("""([st, theme]) => { localStorage.clear(); sessionStorage.clear();
                    for (const [k, v] of Object.entries(st || {})) localStorage.setItem(k, JSON.stringify(v));
                    if (theme) localStorage.setItem('ws.theme', JSON.stringify(theme)); }""", [storage or {}, theme])
    pg.goto(f"{pg.base}/?e2e={time.time_ns()}#/{route}")


def text(pg, sel):
    return pg.evaluate("s => (document.querySelector(s) || {}).textContent || ''", sel)


def rows(pg):
    return pg.evaluate("() => [...document.querySelectorAll('.st-table tbody tr')].map(r => r.dataset.sym)")


def no_overflow(pg):
    return pg.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")


# ------------------------------------------------------------------------------------------------------------ watchlists
def test_watchlist_create_add_duplicate_invalid_rename_default_remove_delete(page):
    open_view(page, "watchlists")
    wait_js(page, "document.querySelector('.wl-item')", what="the watchlist list")
    assert "This watchlist is empty" in text(page, "main")
    page.fill("#wl-new", "Momentum")
    page.press("#wl-new", "Enter")
    wait_js(page, "document.querySelector('.wl-item.act') && document.querySelector('.wl-item.act').textContent.includes('Momentum')")
    mom = next(w for w in wl.list_all()["watchlists"] if w["name"] == "Momentum")
    page.fill("#wl-add", "aapl")
    page.press("#wl-add", "Enter")
    wait_js(page, "document.querySelector('.st-table tbody tr[data-sym=\"AAPL\"]')", what="the AAPL row")
    wait_js(page, "document.activeElement && document.activeElement.id === 'wl-add'", what="focus back in the add box")
    # technicals come from daily bars and name the bar
    wait_js(page, "document.querySelector('tr[data-sym=\"AAPL\"]').textContent.includes('2026-11-20')")
    page.fill("#wl-add", "nse:tcs"); page.press("#wl-add", "Enter")
    wait_js(page, "document.querySelector('tr[data-sym=\"NSE:TCS\"]')")
    page.fill("#wl-add", "TCS.NS"); page.press("#wl-add", "Enter")
    wait_js(page, "document.querySelector('.wl-msg.err') && document.querySelector('.wl-msg.err').textContent.includes('already in')")
    page.fill("#wl-add", "B@D"); page.press("#wl-add", "Enter")
    wait_js(page, "document.querySelector('.wl-msg.err') && document.querySelector('.wl-msg.err').textContent.includes('not valid')")
    assert wl.get(mom["id"])["symbols"] == ["AAPL", "NSE:TCS"]
    # rename
    page.get_by_role("button", name="Rename").click()
    page.fill("#wl-rename", "Mom picks")
    page.get_by_role("button", name="Save name").click()
    wait_js(page, "document.querySelector('.wl-item.act').textContent.includes('Mom picks')")
    # make default
    page.get_by_role("button", name="Make default").click()
    wait_js(page, "document.querySelector('.wl-item.act').textContent.includes('DEFAULT')")
    assert wl.list_all()["default_id"] == mom["id"]
    # remove a symbol
    page.get_by_role("button", name="Remove AAPL from Mom picks").click()
    wait_js(page, "!document.querySelector('tr[data-sym=\"AAPL\"]')")
    assert wl.get(mom["id"])["symbols"] == ["NSE:TCS"]
    # delete needs a confirmation step, then the default moves to the remaining list
    page.get_by_role("button", name="Delete…").click()
    assert page.get_by_role("button", name="Yes, delete").is_visible()
    page.get_by_role("button", name="Keep it").click()
    assert len(wl.list_all()["watchlists"]) == 2
    page.get_by_role("button", name="Delete…").click()
    page.get_by_role("button", name="Yes, delete").click()
    wait_js(page, "document.querySelectorAll('.wl-item').length === 1")
    assert [w["name"] for w in wl.list_all()["watchlists"]] == ["Default"]
    assert page.get_by_role("button", name="Delete…").is_disabled()          # the last list cannot be deleted


def test_failed_symbols_are_labelled_not_hidden(page):
    for s in ("AAPL", "FAILX", "SHORTX"):
        wl.add_symbol(wl.DEFAULT_ID, s)
    open_view(page, "watchlists")
    wait_js(page, "document.querySelectorAll('.st-table tbody tr').length === 3 && document.querySelector('tr[data-sym=\"FAILX\"] .tag')",
            what="all three rows with technicals")
    assert "Provider error" in text(page, 'tr[data-sym="FAILX"]')
    short = text(page, 'tr[data-sym="SHORTX"]')                      # evaluated, but too short for RSI/trend: shown as —
    assert "2026-11-20" in short and "Match" not in short and short.count("—") >= 3
    assert "has 10" in page.get_attribute('tr[data-sym="SHORTX"] td:nth-child(6) span', "title")
    assert rows(page) == ["AAPL", "FAILX", "SHORTX"]


def test_overview_shows_the_default_watchlist_and_imports_the_old_browser_list(page):
    open_view(page, "overview", storage={"ws.watch": ["MSFT", "B@D", "AAPL"]})
    wait_js(page, "document.querySelector('#wl') && document.querySelector('#wl').textContent.includes('Earlier watchlist')",
            what="the legacy-import note")
    assert "saved on this server" in text(page, "main")
    page.get_by_role("button", name=re.compile(r"Import 3 symbols")).click()
    wait_js(page, "document.querySelector('#wl table') && document.querySelector('#wl').textContent.includes('MSFT')", what="imported rows")
    assert wl.get(wl.DEFAULT_ID)["symbols"] == ["MSFT", "AAPL"]                # the invalid one is skipped, not stored
    assert page.evaluate("() => JSON.parse(localStorage.getItem('ws.watch'))") == ["MSFT", "B@D", "AAPL"]   # kept
    assert "Earlier watchlist" not in text(page, "#wl")
    page.fill("#wl-in", "nvda"); page.press("#wl-in", "Enter")
    wait_js(page, "document.querySelector('#wl').textContent.includes('NVDA')")
    assert wl.get(wl.DEFAULT_ID)["symbols"] == ["MSFT", "AAPL", "NVDA"]


# ------------------------------------------------------------------------------------------------------------ screener
def scan_custom(page, symbols, extra=None):
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": " ".join(symbols), **(extra or {})}})
    wait_js(page, "document.querySelector('.scr-form')", what="the screener form")
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.scan-sum')", what="scan results", timeout=30)


def test_scan_sort_add_to_watchlist_and_open_research(page):
    scan_custom(page, ["AAPL", "MSFT", "FAILX", "NODATAX", "SHORTX", "NVDA"])
    assert "Historical · daily bars" in text(page, ".scan-sum") and "completed daily bar of 2026-11-20" in text(page, ".scan-sum")
    status = page.evaluate("() => Object.fromEntries([...document.querySelectorAll('.st-table tbody tr')].map(r => [r.dataset.sym, r.children[1].textContent]))")
    assert status["FAILX"].endswith("Provider error") and status["NODATAX"].endswith("No data")
    assert status["AAPL"].endswith("Match") and status["SHORTX"].endswith("Match")   # no filters: evaluable = match
    # RSI sort: SHORTX/FAILX/NODATAX have no RSI and stay last in BOTH directions
    page.locator("button.th-sort[data-k='rsi']").click()
    desc = rows(page)
    vals = page.evaluate("() => [...document.querySelectorAll('.st-table tbody tr')].map(r => r.children[6].textContent)")
    nums = [float(v) for v in vals if v != "—"]
    assert nums == sorted(nums, reverse=True) and vals[len(nums):] == ["—"] * (len(vals) - len(nums))
    assert page.locator("th[aria-sort='descending']").count() == 1
    page.locator("button.th-sort[data-k='rsi']").click()
    vals = page.evaluate("() => [...document.querySelectorAll('.st-table tbody tr')].map(r => r.children[6].textContent)")
    nums2 = [float(v) for v in vals if v != "—"]
    assert nums2 == sorted(nums2) and vals[len(nums2):] == ["—"] * (len(vals) - len(nums2))
    assert set(desc[-3:]) == {"SHORTX", "FAILX", "NODATAX"}
    # add a result to the default watchlist
    page.get_by_role("button", name="Add MSFT to the selected watchlist").click()
    wait_js(page, "document.querySelector('tr[data-sym=\"MSFT\"] td:last-child button').textContent === 'Listed'")
    assert "MSFT" in wl.get(wl.DEFAULT_ID)["symbols"]
    # open a result in Research
    page.locator("tr[data-sym='NVDA'] a").click()
    wait_js(page, "location.hash === '#/research' && document.querySelector('#sym').value === 'NVDA'", what="Research for NVDA")


def test_filters_are_validated_in_the_browser_and_no_match_is_explained(page):
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL MSFT", "price_min": "500", "price_max": "100"}})
    wait_js(page, "document.querySelector('.scr-form')")
    assert "No scan yet" in text(page, "main")
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.pc-err').textContent.includes('minimum is greater')")
    assert page.scan_posts == []                                    # nothing sent
    page.get_by_role("button", name="Reset filters").click()
    assert page.evaluate("() => JSON.parse(localStorage.getItem('ws.scr')).universe") == "us_large_caps"
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL MSFT", "price_min": "100000"}})
    wait_js(page, "document.querySelector('.scr-form')")
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.scan-sum')", timeout=30)
    assert "No symbol matched every filter" in text(page, "main")
    body = json.loads(page.scan_posts[-1])
    assert body == {"universe": "custom", "filters": {"price_min": 100000}, "symbols": ["AAPL", "MSFT"]}
    page.locator("tr[data-sym='AAPL'] details.why summary").click()
    assert "Price ≥ 100000" in text(page, "tr[data-sym='AAPL'] details.why")


def test_corrupt_saved_filter_state_falls_back_safely(page):
    open_view(page, "screener", storage={"ws.scr": {"universe": 42, "sma_cond": "sideways", "rsi_min": "<img>", "bb_squeeze": "yes",
                                                     "custom": ["x"], "as_of": "yesterday"}})
    wait_js(page, "document.querySelector('.scr-form')")
    st = page.evaluate("() => [...document.querySelectorAll('.scr-form select')].map(s => s.value)")
    assert st[0] == "us_large_caps" and "sideways" not in st


def test_scan_error_state_is_shown(page):
    page.route("**/api/v2/screener/scan", lambda r: r.fulfill(status=429, content_type="application/json",
                                                             body=json.dumps({"error": "rate_limited", "message": "Too many requests. Retry in 30s."})))
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL"}})
    wait_js(page, "document.querySelector('.scr-form')")
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.note.err') && document.querySelector('.note.err').textContent.includes('Too many requests')")
    assert page.get_by_role("button", name="Scan", exact=True).is_enabled()


def test_scan_progress_and_cancellation_keep_partial_results(page):
    syms = [f"SLOW{i}" for i in range(9)]
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": " ".join(syms)}})
    wait_js(page, "document.querySelector('.scr-form')")
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.scr-progrow') && !document.querySelector('.scr-progrow').hidden && "
                  "document.querySelector('.scr-progrow').textContent.includes('of 9 symbols')", what="progress")
    assert page.get_by_role("button", name="Scan", exact=True).is_disabled()   # no double submit while running
    page.get_by_role("button", name="Cancel scan").click()
    wait_js(page, "document.querySelector('.scan-sum')", timeout=30, what="partial results")
    assert "Scan cancelled" in text(page, ".scan-sum")
    sts = page.evaluate("() => [...document.querySelectorAll('.st-table tbody tr')].map(r => r.children[1].textContent)")
    assert any(s.endswith("Skipped") for s in sts) and any(s.endswith("Match") for s in sts)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_phone_layout_has_no_horizontal_overflow(browser, base_url, theme):
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base = base_url
    try:
        wl.add_symbol(wl.DEFAULT_ID, "AAPL"); wl.add_symbol(wl.DEFAULT_ID, "FAILX")
        open_view(pg, "watchlists", theme=theme)
        wait_js(pg, "document.querySelectorAll('.st-table tbody tr').length === 2")
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == theme
        assert no_overflow(pg)
        open_view(pg, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL MSFT FAILX"}}, theme=theme)
        wait_js(pg, "document.querySelector('.scr-form')")
        assert no_overflow(pg)
        pg.get_by_role("button", name="Scan", exact=True).click()
        wait_js(pg, "document.querySelector('.scan-sum')", timeout=30)
        assert no_overflow(pg)
        assert errors == []
    finally:
        ctx.close()
