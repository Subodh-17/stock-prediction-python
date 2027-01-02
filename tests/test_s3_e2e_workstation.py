"""Milestone S-3: browser smoke tests for the v2 workstation (real Chrome via Playwright, fully offline).

What runs for real: the Flask app, every /api/v2 route, the market-data service (freshness labelling,
caching, instrument parsing), the forecast job runner (real LR + a 1-epoch LSTM) and the page's scripts in a real browser.

What is stubbed, test-only (the app never substitutes data at runtime):
  * the quote provider: a fake "yahoo" provider returning one fixed raw quote;
  * history: data_sources.yfinance_source.fetch returns synthetic fixture bars (tests/v17_helpers.py);
  * news: an empty list.
The browser aborts every request that is not to the local test server, so no third-party call can happen.

Skips (does not fail) when Playwright or a local Chrome is unavailable, e.g. in CI without browsers.
Opt-out: set STOCK_E2E=0. Screenshots of each viewport are written to $STOCK_E2E_ARTIFACTS if set.
"""
import os
import sys
import threading
import time
from pathlib import Path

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
from tests.test_v17_market_data import Fake, raw  # noqa: E402
from tests.v17_helpers import fixture_bars       # noqa: E402

ARTIFACTS = os.environ.get("STOCK_E2E_ARTIFACTS")
VIEWPORTS = {"desktop": (1440, 900), "tablet": (1024, 768), "phone": (390, 844)}


# ----------------------------------------------------------------------------------------------- server
@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("s3")
    mp = pytest.MonkeyPatch()
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY",
              "XAI_API_KEY", "GROK_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY"):
        mp.delenv(k, raising=False)
    mp.setenv("ENABLE_LIVE_TRADING", "false")
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp / "log.csv"))
    mp.setattr(config, "CHECKPOINT_DIR", str(tmp / "ck"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    # Quote and history come from the same fixture, so screenshots are internally consistent
    # (the stub quote equals the fixture's last close).
    bars = fixture_bars(400, seed=3, start="2024-01-02")
    mp.setattr(md, "_service", md.MarketDataService([Fake("yahoo", raw=raw(price=round(float(bars["Close"].iloc[-1]), 2)))]))
    import data_sources.yfinance_source as ys
    mp.setattr(ys, "fetch", lambda *a, **k: bars.copy())
    mp.setattr(news_feed, "get_news", lambda *a, **k: [])
    fs.JOBS.clear(); fs._RESULTS.clear(); fs._ACTIVE_BY_KEY.clear()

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
    # Offline guarantee: anything that is not the local test server is aborted.
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base = base_url
    yield pg
    ctx.close()


def wait_js(pg, expr, timeout=15.0, what=None):
    """Poll a JS boolean expression from Python. page.wait_for_function() evaluates string predicates
    inside the page, which the app's CSP (script-src 'self', no 'unsafe-eval') blocks once it polls;
    bypassing CSP would hide exactly the regressions these tests exist for (see test_s2_ui_integrity)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pg.evaluate("() => Boolean(" + expr + ")"):
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what or expr}")


def goto(pg, route, symbol=None, clear=True):
    """Open a route with a known storage state (storage is per origin, so set it on a first load)."""
    pg.goto(pg.base + "/static/theme-init.js")             # same origin, no app code runs
    pg.evaluate("""([sym, clear]) => { if (clear) { localStorage.clear(); sessionStorage.clear(); }
                    if (sym) localStorage.setItem('ws.symbol', JSON.stringify(sym)); }""", [symbol, clear])
    pg.goto(f"{pg.base}/?e2e={time.time_ns()}#/{route}")
    wait_js(pg, "document.querySelector('#view h1')", what="the workstation view to render")


def shot(pg, name):
    if ARTIFACTS:
        Path(ARTIFACTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(ARTIFACTS) / f"{name}.png"), full_page=False)


def no_horizontal_overflow(pg):
    return pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


# ----------------------------------------------------------------------------------------------- tests
def test_expired_forecast_notice_is_shown_every_time(page):
    """Reproduction attempt for the one miss seen by hand in S-2b: 12 fresh loads, two navigation paths."""
    misses = []
    for i in range(12):
        from_overview = i % 2 == 1
        goto(page, "overview" if from_overview else "forecast", symbol="AAPL")
        page.evaluate("k => sessionStorage.setItem('ws.fkey', JSON.stringify({symbol: 'AAPL', key: k}))", f"expired-{i}")
        page.goto(f"{page.base}/?e2e={time.time_ns()}#/forecast")
        try:
            page.get_by_text("no longer held by the server", exact=False).wait_for(timeout=8000)
        except Exception:
            misses.append((i, "overview->forecast" if from_overview else "forecast", page.evaluate("sessionStorage.getItem('ws.fkey')")))
        assert page.evaluate("sessionStorage.getItem('ws.fkey')") is None
    assert not misses, f"expired-result notice missing in {len(misses)}/12 loads: {misses}"
    # Chrome logs every 404 response as a console error; the 404 for the stale key is the scenario itself.
    unexpected = [e for e in page.console_errors if "status of 404" not in e]
    assert not unexpected, unexpected


def test_status_strip_reports_real_api_state(page):
    goto(page, "overview", symbol="AAPL")
    wait_js(page, "document.getElementById('api-state') && document.getElementById('api-state').textContent !== 'Checking API…'",
            what="the status strip to report a real API state")
    text = lambda sel: page.evaluate("s => document.querySelector(s).textContent", sel)   # inner_text applies CSS uppercase
    assert text("#api-state") == "API reachable"
    wait_js(page, "document.getElementById('trade-mode').textContent === 'Paper trading only'")

    page.route("**/api/v2/quote?*", lambda r: r.fulfill(status=503, content_type="application/json", body='{"error":"x","message":"down"}'))
    page.click("#refresh-now")
    wait_js(page, "document.getElementById('api-state').textContent === 'API error (5xx)'")

    page.unroute("**/api/v2/quote?*")
    page.route("**/api/v2/quote?*", lambda r: r.abort())
    page.click("#refresh-now")
    wait_js(page, "document.getElementById('api-state').textContent === 'API unreachable'")
    assert "dn-label" in page.get_attribute("#api-state", "class")


def test_overview_has_one_picker_and_the_hero_follows_the_quote(page):
    goto(page, "overview")                                   # no instrument selected
    assert page.locator("#ov-hero").is_hidden()
    assert page.get_by_role("button", name="Load AAPL").count() == 0
    assert page.get_by_text("Quant Workstation Terminal").count() == 0
    page.evaluate("""() => { window.__hero = []; new MutationObserver(() => { const h = document.getElementById('ov-hero');
        if (h) window.__hero.push((h.getAttribute('aria-busy') ? 'loading:' : 'quote:') + (h.querySelector('.hero-sym') || {}).textContent); })
        .observe(document.getElementById('view'), { childList: true, subtree: true }); }""")
    page.locator("button", has_text="Apple Inc.").click()
    wait_js(page, r"/^USD \d/.test((document.querySelector('#ov-hero .hero-px') || {}).textContent || '')", what="the hero to show the quote")
    states = page.evaluate("[...new Set(window.__hero)]")
    assert "quote:AAPL" in states and all(s.endswith("AAPL") for s in states), states
    assert page.get_by_text("No Active Instrument").count() == 0
    assert not page.console_errors, page.console_errors


def test_header_provenance_is_a_summary_with_a_keyboard_disclosure(page):
    goto(page, "overview", symbol="AAPL")
    page.wait_for_selector("#prov .prov-more")
    summary = page.inner_text("#prov > span")
    assert summary.startswith("Source yahoo · observed") and "retrieved" in summary
    assert "US/UNSPECIFIED:" not in page.inner_text("body")
    page.focus("#prov summary")
    page.keyboard.press("Enter")
    assert page.evaluate("document.querySelector('#prov details').open")
    assert "Backend Retrieved" in page.inner_text("#prov details > div")


def test_forecast_chart_draws_the_interval_and_fits_every_viewport(page):
    goto(page, "forecast", symbol="AAPL")
    page.fill("#fe", "1")
    page.click("#run")
    page.get_by_text("Prediction interval (", exact=False).first.wait_for(timeout=240_000)

    # The interval is drawn (not only listed in the legend): count accent-coloured pixels at the last step.
    def band_pixels():
        return page.evaluate("""() => {
            const c = [...document.querySelectorAll('canvas')].find(x => /Recent actual closes/.test(x.getAttribute('aria-label') || ''));
            const acc = getComputedStyle(document.documentElement).getPropertyValue('--acc').trim();
            const p = document.createElement('div'); p.style.color = acc; document.body.append(p);
            const [r, g, b] = getComputedStyle(p).color.match(/\\d+/g).map(Number); p.remove();
            const x = c.getContext('2d'), w = c.width, h = c.height, d = x.getImageData(Math.round(w * 0.88), 0, Math.round(w * 0.12), h).data;
            let n = 0; for (let i = 0; i < d.length; i += 4) if (Math.abs(d[i] - r) < 40 && Math.abs(d[i + 1] - g) < 40 && Math.abs(d[i + 2] - b) < 40 && d[i + 3] > 200) n++;
            return n; }""")

    table_last = page.evaluate("""() => { const t = [...document.querySelectorAll('table')].find(t => /Recent actual closes/.test((t.caption || {}).textContent || ''));
        const heads = [...t.querySelectorAll('th')].map(th => th.textContent); const cells = [...t.querySelectorAll('tbody tr')].pop().children;
        return { col: heads.find(x => x.startsWith('Prediction interval')), last: cells[cells.length - 1].textContent, label: cells[0].textContent }; }""")
    assert table_last["col"] and " – " in table_last["last"], table_last
    assert table_last["label"] == "Next day"

    for name, (w, h) in VIEWPORTS.items():
        page.set_viewport_size({"width": w, "height": h})
        page.wait_for_timeout(300)                           # ResizeObserver redraw
        page.locator("canvas[aria-label^='Recent actual closes']").scroll_into_view_if_needed()
        assert band_pixels() > 20, f"{name}: prediction interval not drawn"
        assert no_horizontal_overflow(page), f"{name}: horizontal overflow"
        shot(page, f"forecast_{name}")
    assert not page.console_errors, page.console_errors


@pytest.mark.parametrize("vp", list(VIEWPORTS))
def test_overview_fits_each_viewport_without_errors(page, vp):
    page.set_viewport_size(dict(zip(("width", "height"), VIEWPORTS[vp])))
    goto(page, "overview", symbol="AAPL")
    page.wait_for_selector("canvas[aria-label^='Candlestick chart']")
    assert no_horizontal_overflow(page)
    shot(page, f"overview_{vp}")
    assert not page.console_errors, page.console_errors
