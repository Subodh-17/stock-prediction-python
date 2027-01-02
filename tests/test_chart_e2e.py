"""Interactive research chart in a real browser (Playwright + local Chrome/Edge), fully offline.

Runs the real Flask app and the page's scripts. Test-only stubs (the app never substitutes data at runtime):
  * history source: data_sources.yfinance_source.fetch returns deterministic synthetic frames (daily, weekly and
    exchange-timezone intraday); '1m' returns "no data" so the empty state and timeframe disabling can be checked;
  * quote provider: a fake "yahoo" provider; news: not configured.
The browser aborts every request that is not to the local test server. Paper/trade/ledger paths point into tmp.
Skips when Playwright or a Chromium-family browser is unavailable; opt out with STOCK_E2E=0.
"""
import json
import os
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
from tests.test_v17_market_data import Fake, raw  # noqa: E402

MIN = {"5m": 5, "15m": 15, "30m": 30, "60m": 60}


def synth(ticker, period, interval, **_):
    from data_sources.base import DataSourceError
    if interval == "1m":
        raise DataSourceError(f"yfinance returned no data for '{ticker}'. Check the symbol")
    rng = np.random.default_rng(abs(hash((ticker, interval, "e2e"))) % 2**31)
    p0 = 20000.0 if ticker.startswith("^") else 150.0
    if interval in MIN:
        days = pd.bdate_range(end="2026-11-20", periods=5)
        idx = [pd.Timestamp(d.year, d.month, d.day, 9, 15) + pd.Timedelta(minutes=MIN[interval] * k)
               for d in days for k in range((375 // MIN[interval]))]
        idx = pd.DatetimeIndex(idx).tz_localize("Asia/Kolkata")
    else:
        n = {"1mo": 21, "3mo": 63, "6mo": 126, "1y": 252, "2y": 504, "5y": 1260, "10y": 2520, "max": 3000}[period]
        idx = pd.date_range(end="2026-11-20", periods=n // 5 if interval == "1wk" else n, freq="W-MON" if interval == "1wk" else "B")
    n = len(idx)
    close = p0 * np.exp(np.cumsum(rng.normal(0.0002, 0.01, n)))
    open_ = np.r_[p0, close[:-1]]
    high, low = np.maximum(open_, close) * 1.004, np.minimum(open_, close) * 0.996
    vol = np.zeros(n) if ticker.startswith("^") else rng.integers(100_000, 900_000, n).astype(float)
    return pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("chart_e2e")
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


@pytest.fixture
def page(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    pg.console_errors = []
    pg.on("console", lambda m: m.type == "error" and pg.console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg.console_errors.append(f"pageerror: {e}"))
    pg.requests = []
    pg.on("request", lambda r: "/api/v2/chart" in r.url and pg.requests.append(r.url))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base = base_url
    yield pg
    ctx.close()


def wait_js(pg, expr, timeout=20.0, what=None):
    """Polls from Python: page.wait_for_function() would need 'unsafe-eval', which the app's CSP forbids."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pg.evaluate("() => Boolean(" + expr + ")"):
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what or expr}")


def open_research(pg, symbol="NSE:TCS", chart_cfg=None):
    pg.goto(pg.base + "/static/theme-init.js")
    pg.evaluate("""([sym, cfg]) => { localStorage.clear(); sessionStorage.clear(); localStorage.setItem('ws.symbol', JSON.stringify(sym));
                    if (cfg) localStorage.setItem('ws.chart2', JSON.stringify(cfg)); }""", [symbol, chart_cfg])
    pg.goto(f"{pg.base}/?e2e={time.time_ns()}#/research")
    wait_js(pg, "document.querySelector('.pc-stage canvas') && !document.querySelector('.pc-stage canvas').hidden && "
                "document.querySelector('.pc-ohlc').textContent.length > 0", what="the chart to draw its first bars")


def canvas_ink(pg):
    """Number of non-transparent pixels in the chart canvas: proves something was actually drawn."""
    return pg.evaluate("""() => { const c = document.querySelector('.pc-stage canvas'), x = c.getContext('2d');
        const d = x.getImageData(0, 0, c.width, c.height).data; let n = 0; for (let i = 3; i < d.length; i += 16) if (d[i]) n++; return n; }""")


# ------------------------------------------------------------------------------------------------ tests
def test_chart_renders_bars_volume_and_default_indicators(page):
    open_research(page)
    assert canvas_ink(page) > 2000
    chips = page.evaluate("[...document.querySelectorAll('.pc-chip')].map(c => c.dataset.ind)")
    assert chips == ["sma:20", "sma:50"]
    assert page.evaluate("document.querySelector('[data-tf=\"1d\"]').getAttribute('aria-pressed')") == "true"
    label = page.get_attribute(".pc-stage canvas", "aria-label")
    assert "Daily candlestick chart for NSE:TCS" in label and "Asia/Kolkata" in label and "bars from" in label
    foot = page.inner_text(".pc-foot")
    assert "exchange-local trading days (Asia/Kolkata)" in foot and "adjusted prices" in foot and "source yahoo" in foot
    stats = page.evaluate(
        "[...document.querySelectorAll('#view .pan')].find(p => p.querySelector('h2').textContent === 'Price & volume').innerText")
    assert "Previous close" in stats and "Range high" in stats and "Avg volume / bar (last 20)" in stats
    assert "(historical)" in stats
    assert not page.console_errors, page.console_errors


def test_hover_shows_crosshair_tooltip_and_bar_values(page):
    open_research(page)
    box = page.locator(".pc-stage canvas").bounding_box()
    before = page.inner_text(".pc-ohlc")
    page.mouse.move(box["x"] + box["width"] * 0.4, box["y"] + 120)
    wait_js(page, "getComputedStyle(document.querySelector('.pc-stage .tip')).display === 'block'", what="the tooltip")
    tip = page.inner_text(".pc-stage .tip")
    assert all(k in tip for k in ("O ", "H ", "L ", "C ", "Vol ")) and "2026" in tip
    assert page.inner_text(".pc-ohlc") != before                        # the data window follows the cursor


def test_keyboard_inspection_zoom_and_fit(page):
    open_research(page)
    page.focus(".pc-stage canvas")
    last = page.inner_text(".pc-ohlc")
    page.keyboard.press("ArrowLeft"); page.keyboard.press("ArrowLeft")
    wait_js(page, "document.querySelector('.pc-ohlc').textContent !== " + json.dumps(last), what="the cursor to move")
    wait_js(page, "document.querySelector('[aria-live=polite].sr') && document.querySelector('.pchart .sr').textContent.length > 0",
            what="the screen-reader announcement")
    ink = canvas_ink(page)
    page.keyboard.press("+"); page.keyboard.press("+"); page.keyboard.press("+")
    page.wait_for_timeout(200)
    zoomed = canvas_ink(page)
    page.keyboard.press("0"); page.wait_for_timeout(200)
    assert zoomed != ink and canvas_ink(page) > 0
    page.keyboard.press("End"); page.wait_for_timeout(100)
    assert page.inner_text(".pc-ohlc").startswith("20 Nov 2026")       # last fixture bar
    assert not page.console_errors, page.console_errors


def test_drag_pans_and_wheel_zooms_without_errors(page):
    open_research(page)
    b = page.locator(".pc-stage canvas").bounding_box()
    page.mouse.move(b["x"] + 600, b["y"] + 150)
    page.mouse.wheel(0, -600); page.wait_for_timeout(150)
    page.mouse.down(); page.mouse.move(b["x"] + 300, b["y"] + 150, steps=6); page.mouse.up()
    page.wait_for_timeout(150)
    assert canvas_ink(page) > 1000 and not page.console_errors, page.console_errors


def test_indicators_can_be_added_configured_toggled_and_removed(page):
    open_research(page)
    page.click("button[aria-controls=pc-ind]")
    page.select_option("#pc-add-type", "rsi"); page.click(".pc-add button.pri")
    wait_js(page, "document.querySelector('[data-ind=\"rsi:14\"]')", what="the RSI chip")
    page.select_option("#pc-add-type", "ema"); page.fill("#pc-add-period", "21"); page.click(".pc-add button.pri")
    wait_js(page, "document.querySelector('[data-ind=\"ema:21\"]')", what="the EMA chip")
    page.select_option("#pc-add-type", "bb"); page.click(".pc-add button.pri")
    wait_js(page, "document.querySelector('[data-ind=\"bb:20,2.0\"]')", what="the Bollinger chip")
    assert "bb=20,2" in page.requests[-1] and "rsi=14" in page.requests[-1] and "ema=21" in page.requests[-1]
    assert page.evaluate("[...document.querySelectorAll('#pc-add-type option')].filter(o => o.disabled).map(o => o.value)") == ["bb", "rsi"]
    # duplicates and out-of-range periods are refused in the UI (and would be 400s from the API)
    page.select_option("#pc-add-type", "sma"); page.fill("#pc-add-period", "20"); page.click(".pc-add button.pri")
    assert "already on the chart" in page.inner_text(".pc-err")
    page.fill("#pc-add-period", "1000"); page.click(".pc-add button.pri")
    assert "from 2 to 400" in page.inner_text(".pc-err")
    # change a period in place
    n = len(page.requests)
    page.fill("#pc-ip-0", "30"); page.press("#pc-ip-0", "Enter")
    wait_js(page, "document.querySelector('[data-ind=\"sma:30\"]')", what="SMA 30 after editing the period")
    assert len(page.requests) == n + 1
    # hide (client-side, no refetch) and remove
    n = len(page.requests)
    page.click("[data-ind='rsi:14'] button[aria-pressed]")
    wait_js(page, "document.querySelector('[data-ind=\"rsi:14\"]').classList.contains('off')")
    assert len(page.requests) == n
    page.click("[data-ind='ema:21'] button[aria-label='Remove EMA 21']")
    wait_js(page, "!document.querySelector('[data-ind=\"ema:21\"]')", what="EMA chip removed")
    saved = page.evaluate("JSON.parse(localStorage.getItem('ws.chart2'))")
    assert [(x["type"], x["period"]) for x in saved["ind"]] == [("sma", 30), ("sma", 50), ("rsi", 14), ("bb", 20)]
    assert [x["visible"] for x in saved["ind"]] == [True, True, False, True]
    assert not page.console_errors, page.console_errors


def test_insufficient_history_shows_a_warm_up_message_not_a_value(page):
    open_research(page, chart_cfg={"tf": "1d", "ranges": {"1d": "1mo"}, "ind": [{"type": "sma", "period": 200, "visible": True}]})
    wait_js(page, "document.querySelector('[data-ind=\"sma:200\"]')")
    assert "needs 200 bars, have 21" in page.inner_text("[data-ind='sma:200']")


def test_timeframe_switching_keeps_the_page_and_updates_the_axis(page):
    open_research(page)
    head = page.evaluate("document.querySelector('#view h1').textContent")
    page.click("[data-tf='5m']")
    wait_js(page, "document.querySelector('.pc-stage canvas').getAttribute('aria-label').startsWith('5 minutes')", what="5-minute chart")
    assert page.evaluate("document.querySelector('#view h1').textContent") == head       # same view, no full re-render
    assert page.input_value("#pc-range") == "5d"
    assert page.evaluate("[...document.querySelectorAll('#pc-range option')].map(o => o.value)") == ["1d", "5d", "1mo"]
    foot = page.inner_text(".pc-foot")
    assert "exchange-local (Asia/Kolkata)" in foot and "unverified" in foot and "Not a live feed" in foot
    assert page.inner_text(".pc-ohlc").startswith("20 Nov 2026 ")       # intraday readout carries a time
    page.click("[data-tf='1w']")
    wait_js(page, "document.querySelector('.pc-stage canvas').getAttribute('aria-label').startsWith('Weekly')", what="weekly chart")
    assert page.evaluate("JSON.parse(localStorage.getItem('ws.chart2')).tf") == "1w"
    assert not page.console_errors, page.console_errors


def test_empty_state_when_the_provider_has_no_bars_and_the_timeframe_is_disabled(page):
    open_research(page)
    page.click("[data-tf='1m']")
    wait_js(page, "document.querySelector('.pc-state') && !document.querySelector('.pc-state').hidden", what="the empty state")
    assert "No 1 minute bars" in page.inner_text(".pc-state") and "nothing is substituted" in page.inner_text(".pc-state")
    page.click("[data-tf='1d']")
    wait_js(page, "!document.querySelector('.pc-stage canvas').hidden")
    assert page.is_disabled("[data-tf='1m']")
    assert "returned no bars" in page.get_attribute("[data-tf='1m']", "title")


def test_loading_indicator_and_error_state(page):
    open_research(page)
    held = []
    page.route("**/api/v2/chart?*", lambda r: held.append(r))   # hold the request; released below
    page.click("[data-tf='1h']")
    wait_js(page, "!document.querySelector('.pc-busy').hidden && document.querySelector('.pchart').getAttribute('aria-busy') === 'true'",
            what="the loading indicator")
    assert canvas_ink(page) > 1000                                   # previous bars stay visible while loading: no flicker
    held[0].continue_()
    wait_js(page, "document.querySelector('.pc-busy').hidden")
    page.unroute("**/api/v2/chart?*")
    page.route("**/api/v2/chart?*", lambda r: r.fulfill(status=502, content_type="application/json",
                                                        body='{"error":"data_unavailable","message":"upstream timed out"}'))
    page.click("[data-tf='1d']")
    wait_js(page, "document.querySelector('.pc-state') && !document.querySelector('.pc-state').hidden", what="the error state")
    assert "upstream timed out" in page.inner_text(".pc-state") and "never substitutes sample data" in page.inner_text(".pc-state")


def test_benchmark_comparison_and_isolated_failure(page):
    open_research(page)
    page.select_option("#pc-bench", "^NSEI")
    wait_js(page, "[...document.querySelectorAll('#view .pan')].some(p => p.querySelector('h2').textContent === 'Benchmark comparison' && !p.hidden && p.querySelector('canvas'))",
            what="the benchmark chart")
    txt = page.evaluate("[...document.querySelectorAll('#view .pan')].find(p => p.querySelector('h2').textContent === 'Benchmark comparison').innerText")
    assert "NIFTY 50" in txt and "common bars" in txt.lower()
    assert "percent change from the first common bar" in txt and "dividend" in txt
    page.route("**/api/v2/chart/compare?*", lambda r: r.fulfill(status=502, content_type="application/json",
                                                                body='{"error":"data_unavailable","message":"benchmark down"}'))
    page.select_option("#pc-bench", "^BSESN")
    wait_js(page, "document.body.innerText.includes('benchmark down')", what="the benchmark error")
    assert "price chart above is unaffected" in page.inner_text("body")
    assert not page.locator(".pc-stage canvas").is_hidden() and canvas_ink(page) > 1000
    page.select_option("#pc-bench", "")
    wait_js(page, "[...document.querySelectorAll('#view .pan')].find(p => p.querySelector('h2').textContent === 'Benchmark comparison').hidden")


def test_chart_type_volume_toggle_and_reset(page):
    open_research(page)
    n = len(page.requests)
    page.select_option("#pc-type", "line"); page.wait_for_timeout(150)
    assert "line chart" in page.get_attribute(".pc-stage canvas", "aria-label")
    page.uncheck("#pc-vol"); page.wait_for_timeout(150)
    assert len(page.requests) == n                                   # presentation changes never refetch
    page.click("button:has-text('Reset chart')")
    wait_js(page, "JSON.parse(localStorage.getItem('ws.chart2')).type === 'candles'")
    saved = page.evaluate("JSON.parse(localStorage.getItem('ws.chart2'))")
    assert saved["volume"] is True and saved["tf"] == "1d" and [x["period"] for x in saved["ind"]] == [20, 50]


def test_corrupt_saved_settings_are_discarded(page):
    open_research(page, chart_cfg={"tf": "9y", "type": "<img>", "benchmark": "EVIL", "ranges": {"1d": "50y"},
                                   "ind": [{"type": "sma", "period": 20}, {"type": "sma", "period": 20}, {"type": "sma", "period": -1},
                                           {"type": "rsi", "period": 14}, {"type": "rsi", "period": 9}, {"type": "zzz", "period": 5}]})
    req = page.requests[-1]
    assert "timeframe=1d" in req and "range=1y" in req and "sma=20&" in req + "&" and "rsi=14" in req and "EVIL" not in req


def test_phone_viewport_has_no_horizontal_overflow(browser, base_url):
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    pg = ctx.new_page(); pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base, pg.requests = base_url, []
    try:
        open_research(pg)
        assert pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert pg.evaluate("document.querySelector('.pc-stage canvas').getBoundingClientRect().width <= window.innerWidth")
    finally:
        ctx.close()


def test_overview_chart_still_uses_the_daily_history_endpoint(page):
    page.goto(page.base + "/static/theme-init.js")
    page.evaluate("() => { localStorage.clear(); localStorage.setItem('ws.symbol', JSON.stringify('NSE:TCS')); }")
    seen = []
    page.on("request", lambda r: "/api/v2/history" in r.url and seen.append(r.url))
    page.goto(f"{page.base}/?e2e={time.time_ns()}#/overview")
    wait_js(page, "document.querySelector('#view .chart canvas')", what="the overview chart")
    assert seen and not page.console_errors, page.console_errors
