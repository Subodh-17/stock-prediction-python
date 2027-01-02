"""Sprint 6: Research Workspace in a real browser (Playwright + local Chrome/Edge), fully offline.

Real Flask app, real research modules, real page scripts. Test-only stubs: fake yfinance tickers for fundamentals, synthetic
daily history (fake yfinance download), a per-symbol fake quote provider, and every store in a temporary directory.
Non-GET requests may only go to /api/v2/research/*, /api/v2/watchlists* or the read-only /api/v2/screener/scan. Skips when Playwright or a
Chromium browser is unavailable. Set STOCK_E2E_SHOTS=<dir> to save screenshots.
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
import fundamentals as fu                        # noqa: E402
import market_data as md                         # noqa: E402
import news_feed                                 # noqa: E402
from tests.test_portfolio_analytics import Quotes                     # noqa: E402
from tests.test_research_workspace import FakeTicker, equity_spec, stmt, actions   # noqa: E402

DAYS = pd.bdate_range(end="2026-11-20", periods=252)
SHOTS = os.environ.get("STOCK_E2E_SHOTS")


def synth(ticker, period, interval, **_):
    rng = np.random.default_rng(abs(hash((ticker, "s6e2e"))) % 2**31)
    close = 150.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.012, len(DAYS))))
    return pd.DataFrame({"Open": close, "High": close * 1.003, "Low": close * 0.997, "Close": close, "Volume": 5e5}, index=DAYS)


def specs():
    vod = equity_spec()
    vod["info"] = dict(vod["info"], longName="Example Telecom plc", currency="GBp", financialCurrency="EUR")
    inr = equity_spec(income_ttm=stmt({"2026-03-31": {"TotalRevenue": 5000.0, "NetIncomeCommonStockholders": 500.0}}))
    inr["info"] = dict(inr["info"], longName="Example Bank Ltd", currency="INR", financialCurrency="INR", marketCap=90000.0,
                       sector="Financial Services")
    return {"EXM": equity_spec(), "VODX.L": vod, "BBB.NS": inr,
            "SPYX": {"info": {"quoteType": "ETF", "longName": "Example ETF", "currency": "USD", "netExpenseRatio": 0.0945,
                              "totalAssets": 796865200128.0}, "actions": actions(dividends={"2026-06-20": 1.5})}}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("s6_e2e")
    mp = pytest.MonkeyPatch()
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY", "RENDER"):
        mp.delenv(k, raising=False)
    mp.setenv("ENABLE_LIVE_TRADING", "false")
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp / "trade_log.csv"))
    mp.setattr(config, "CHECKPOINT_DIR", str(tmp / "ck"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    mp.setattr(md, "_service", md.MarketDataService([Quotes({"EXM": (150.0, 148.0, "USD")})]))
    import data_sources.yfinance_source as ys
    mp.setattr(ys, "fetch", synth)
    mp.setattr(news_feed, "get_news", lambda *a, **k: {"status": "not_configured", "message": "none", "items": [], "errors": []})
    calls, sp = [], specs()
    mp.setattr(fu._Ticker, "factory", staticmethod(lambda s: FakeTicker(s, sp.get(s, {"info": {}}), calls)))
    fu.clear_cache()
    from werkzeug.serving import make_server
    from webapp.app import app
    from webapp import api_v2
    api_v2._hits.clear()
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield {"url": f"http://127.0.0.1:{srv.server_port}", "tmp": tmp, "calls": calls}
    finally:
        srv.shutdown(); th.join(timeout=10); mp.undo(); fu.clear_cache()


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


def _page(browser, server, **ctx_kw):
    ctx = browser.new_context(**({"viewport": {"width": 1440, "height": 900}} | ctx_kw))
    pg = ctx.new_page()
    pg.errors, pg.writes = [], []
    pg.on("console", lambda m: m.type == "error" and pg.errors.append(m.text))
    pg.on("pageerror", lambda e: pg.errors.append(f"pageerror: {e}"))
    pg.on("request", lambda r: r.method != "GET" and "/api/v2/" in r.url and pg.writes.append(r.url.split("/api/v2")[1]))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(server["url"]) else r.abort())
    pg.base = server["url"]
    return ctx, pg


@pytest.fixture
def page(browser, server):
    ctx, pg = _page(browser, server)
    yield pg
    assert pg.errors == [], pg.errors
    # never an order or portfolio write (the watchlist view's read-only technicals scan is a POST too)
    assert all(w.startswith(("/research/", "/watchlists", "/screener/scan")) for w in pg.writes), pg.writes
    ctx.close()


def wait_js(pg, expr, timeout=20.0, what=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pg.evaluate("() => Boolean(" + expr + ")"):
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out after {timeout}s waiting for: {what or expr}")


def ready(tab):
    return (f"document.querySelector('#rw-panel-{tab}') && !document.querySelector('#rw-panel-{tab}').hidden && "
            f"document.querySelector('#rw-panel-{tab}').getAttribute('aria-busy') === 'false'")


def open_rw(pg, symbol="EXM", tab="summary", theme="dark"):
    pg.goto(pg.base + "/static/theme-init.js")
    pg.evaluate("""([sym, tab, theme]) => { localStorage.clear(); if (sym) localStorage.setItem('ws.symbol', JSON.stringify(sym));
                   localStorage.setItem('ws.rw', JSON.stringify({ tab })); if (theme) localStorage.setItem('ws.theme', JSON.stringify(theme)); }""",
                [symbol, tab, theme])
    pg.goto(f"{pg.base}/?e2e={time.time_ns()}#/workspace")
    wait_js(pg, ready(tab), what=f"{tab} tab to load")


def text(pg, sel):
    return pg.evaluate("s => (document.querySelector(s) || {}).textContent || ''", sel)


def shot(pg, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"{name}.png"), full_page=True)


def tab(pg, name):
    pg.locator(f"#rw-tab-{name}").click()
    wait_js(pg, ready(name), what=f"{name} tab")


# ================================================================================================= tests
def test_no_symbol_empty_state_and_shortcut(page):
    open_rw(page, symbol="")
    assert "Choose an instrument" in text(page, "#rw-panel-summary")
    page.goto(page.base + "/#/overview")
    wait_js(page, "document.querySelector('#view h1')")
    page.locator("body").press("g"); page.locator("body").press("t")
    wait_js(page, "location.hash === '#/workspace'", what="g t shortcut")


def test_summary_fundamentals_and_keyboard_tabs(page, server):
    open_rw(page)
    s = text(page, "#rw-panel-summary")
    assert "Example Corp (EXM)" in s and "Provider data" in s and "Your research" in s and "No research yet" in s
    shot(page, "summary_desktop_dark")
    page.locator("#rw-tab-summary").focus()
    page.keyboard.press("ArrowRight")
    wait_js(page, ready("fundamentals"))
    assert page.evaluate("() => document.activeElement.id") == "rw-tab-fundamentals"
    f = text(page, "#rw-panel-fundamentals")
    for want in ("Market capitalisation", "USD 2.0K", "20.00×", "Computed here", "Trailing 12 months", "period ends 2026-09-30",
                 "Formula: market capitalisation ÷ net income to common", "Analyst estimate (provider)", "Corporate actions", "2:1 on 2025-06-10"):
        assert want in f, want
    assert page.locator("#rw-panel-fundamentals script").count() == 0 and "<script>alert(1)</script>" in f   # provider text shown as text
    shot(page, "fundamentals_desktop_dark")


def test_currency_mismatch_and_fund_are_explained(page):
    open_rw(page, symbol="VODX.L", tab="fundamentals")
    f = text(page, "#rw-panel-fundamentals")
    assert "Withheld" in f and "GBp" in f and "EUR" in f and "Read before comparing" in f
    shot(page, "fundamentals_currency_mismatch")
    open_rw(page, symbol="SPYX", tab="fundamentals")
    f = text(page, "#rw-panel-fundamentals")
    assert "not reported for funds" in f and "Distributions" in f


def test_technical_tab_chart_and_rules(page):
    open_rw(page, tab="technical")
    wait_js(page, "document.querySelector('#rw-panel-technical canvas')", what="chart")
    t = text(page, "#rw-panel-technical")
    assert "Historical · daily bars" in t and "Rule" in t and "RSI 14" in t and "not signals" in t
    page.locator("#rw-panel-technical .rw-rule summary").first.click()
    assert "simple moving averages" in text(page, "#rw-panel-technical .rw-rule[open]")
    shot(page, "technical_desktop_dark")


def test_notes_create_xss_edit_conflict_delete(page, server):
    open_rw(page, tab="notes")
    payload = '<img src=x onerror="window.__xss=1">Margins held'
    page.fill("#rw-n-title", "Q3 review")
    page.fill("#rw-n-body", payload)
    page.fill("#rw-n-tags", "q3, Margins")
    page.get_by_role("button", name="Save note").click()
    wait_js(page, "document.querySelectorAll('#rw-panel-notes .rw-card').length === 1", what="note card")
    card = text(page, "#rw-panel-notes .rw-card")
    assert payload in card and "#q3" in card and "#margins" in card
    assert page.evaluate("() => window.__xss === undefined && !document.querySelector('#rw-panel-notes .rw-body img')")
    # conflict: the note changes elsewhere while this tab edits it -> 409, the typed text stays in the box
    page.get_by_role("button", name="Edit").click()
    nid = page.evaluate("() => document.querySelector('#rw-panel-notes .rw-card').dataset.id")
    page.evaluate("""async id => { const csrf = document.querySelector('meta[name=csrf-token]').content;
        await fetch('/api/v2/research/notes/' + id, { method: 'PUT', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
          body: JSON.stringify({ body: 'changed elsewhere', revision: 1 }), credentials: 'include' }); }""", nid)
    page.fill("#rw-panel-notes textarea[aria-label='Note text']", "my careful edit")
    page.get_by_role("button", name="Save", exact=True).click()
    wait_js(page, "document.querySelector('#rw-panel-notes .wl-msg.err') && document.querySelector('#rw-panel-notes .wl-msg.err').textContent.includes('changed elsewhere')")
    assert page.input_value("#rw-panel-notes textarea[aria-label='Note text']") == "my careful edit"
    page.get_by_role("button", name="Reload notes").click()
    wait_js(page, "document.querySelector('#rw-panel-notes .rw-body') && document.querySelector('#rw-panel-notes .rw-body').textContent === 'changed elsewhere'")
    # search, then delete
    page.fill("#rw-n-q", "nothing-matches")
    wait_js(page, "document.querySelector('#rw-panel-notes .rw-list').textContent.includes('No matching notes')")
    page.fill("#rw-n-q", "")
    wait_js(page, "document.querySelectorAll('#rw-panel-notes .rw-card').length === 1")
    page.get_by_role("button", name="Delete…").click()
    page.get_by_role("button", name="Yes, delete").click()
    wait_js(page, "document.querySelector('#rw-panel-notes .rw-list').textContent.includes('No notes yet')")
    assert page.evaluate("() => document.querySelector('#rw-panel-notes a[download]').getAttribute('href')").startswith("/api/v2/research/export.md?symbol=EXM")
    page.errors[:] = [e for e in page.errors if "409 (CONFLICT)" not in e]               # the conflict above is deliberate


def test_thesis_create_status_history_and_snapshot(page):
    open_rw(page, tab="thesis")
    assert "No thesis yet" in text(page, "#rw-panel-thesis")
    page.get_by_role("button", name="+ New thesis").click()
    page.fill("#rw-t-title", "Services re-rating")
    page.select_option("#rw-t-stance", "bullish")
    page.select_option("#rw-t-conf", "3")
    page.fill("#rw-t-sum", "Mix shift lifts margins.")
    page.fill("#rw-t-evidence", "Services are 25% of revenue | FY2026 10-K\nMy channel checks")
    page.fill("#rw-t-invalidation", "Services growth below 5% for two quarters")
    page.get_by_role("button", name="Create thesis").click()
    wait_js(page, "document.querySelector('#rw-panel-thesis').textContent.includes('Source: FY2026 10-K')", what="thesis view")
    t = text(page, "#rw-panel-thesis")
    assert "Your view, unsourced" in t and "3 of 5 (your own label; not a probability)" in t and "Bullish" in t and "Open" in t
    assert "never marks a thesis right or wrong" in t
    shot(page, "thesis_desktop_dark")
    page.get_by_role("button", name="Mark under review").click()
    wait_js(page, "document.querySelector('#rw-panel-thesis').textContent.includes('Under review') && document.querySelector('#rw-panel-thesis').textContent.includes('revision 2')")
    tab(page, "history")
    h = text(page, "#rw-panel-history")
    assert "Thesis status changed" in h and "Thesis created" in h and "not a reconstruction" in h
    page.fill("#rw-snap-label", "Before results")
    page.get_by_role("button", name="Save snapshot of current data").click()
    wait_js(page, ready("history") + " && document.querySelector('#rw-panel-history').textContent.includes('Before results')")
    page.get_by_role("button", name="View").first.click()
    wait_js(page, "document.querySelector('#rw-panel-history .rw-snap')")
    assert "Provider data retrieved" in text(page, "#rw-panel-history .rw-snap")
    shot(page, "history_desktop_dark")


def test_compare_flags_and_no_ranking(page):
    open_rw(page, tab="compare")
    page.fill("#rw-cmp", "EXM, NSE:BBB, ZZZQ")
    page.get_by_role("button", name="Compare", exact=True).click()
    wait_js(page, "document.querySelector('#rw-panel-compare table.rw-cmp')", what="comparison table")
    c = text(page, "#rw-panel-compare")
    assert "different currencies" in c and "Reporting periods end on different dates" in c and "Nothing is ranked" in c
    heads = page.evaluate("() => [...document.querySelectorAll('#rw-panel-compare thead th a')].map(a => a.textContent)")
    assert heads == ["EXM", "NSE:BBB", "ZZZQ"]
    assert "fundamentals: no_data" in c
    shot(page, "compare_desktop_dark")
    assert page.evaluate("() => JSON.parse(localStorage.getItem('ws.rw')).cmp") == "EXM, NSE:BBB, ZZZQ"


def test_watchlist_research_column(page):
    page.goto(page.base + "/#/overview")
    wait_js(page, "document.querySelector('meta[name=csrf-token]').content")
    page.evaluate("""async () => { const csrf = document.querySelector('meta[name=csrf-token]').content, H = { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf };
        const wl = await (await fetch('/api/v2/watchlists', { credentials: 'include' })).json();
        for (const s of ['EXM', 'MSFT']) await fetch(`/api/v2/watchlists/${wl.default_id}/symbols`, { method: 'POST', headers: H, body: JSON.stringify({ symbol: s }), credentials: 'include' });
        await fetch('/api/v2/research/theses', { method: 'POST', headers: H, body: JSON.stringify({ symbol: 'EXM', title: 'Long thesis', stance: 'bullish' }), credentials: 'include' }); }""")
    page.goto(page.base + f"/?e2e={time.time_ns()}#/watchlists")
    wait_js(page, "document.querySelector('.st-table tbody tr[data-sym=\"EXM\"]')", what="watchlist rows")
    row = text(page, ".st-table tbody tr[data-sym='EXM']")
    assert "Bullish" in row and "Open" in row and "Long thesis" in row
    assert "Start research" in text(page, ".st-table tbody tr[data-sym='MSFT']")
    page.locator(".st-table tbody tr[data-sym='EXM'] .rw-wlcell a").click()
    wait_js(page, "location.hash === '#/workspace' && " + ready("thesis"), what="workspace thesis tab")
    assert "Long thesis" in text(page, "#rw-panel-thesis")


def test_error_state(page):
    page.route("**/api/v2/research/fundamentals*", lambda r: r.fulfill(status=502, content_type="application/json",
               body=json.dumps({"error": "data_unavailable", "message": "Yahoo returned no data for EXM."})))
    page.on("console", lambda m: None)
    open_rw(page, tab="fundamentals")
    assert "Yahoo returned no data" in text(page, "#rw-panel-fundamentals") and "Nothing is substituted" in text(page, "#rw-panel-fundamentals")
    page.errors.clear()                                                                  # the 502 above is deliberate


@pytest.mark.parametrize("size,theme", [((390, 844), "dark"), ((390, 844), "light"), ((768, 1024), "light"), ((1440, 900), "light")])
def test_layouts_have_no_horizontal_overflow(browser, server, size, theme):
    w, hgt = size
    ctx, pg = _page(browser, server, viewport={"width": w, "height": hgt}, **({"is_mobile": True, "has_touch": True} if w < 500 else {}))
    try:
        open_rw(pg, theme=theme)
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == theme
        pg.evaluate("""async () => { const csrf = document.querySelector('meta[name=csrf-token]').content;
            await fetch('/api/v2/research/notes', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
              body: JSON.stringify({ symbol: 'EXM', title: 'A rather long note title that must wrap on a phone screen', body: 'x'.repeat(400) }), credentials: 'include' }); }""")
        for name in ("summary", "fundamentals", "technical", "notes", "thesis", "history", "compare"):
            tab(pg, name)
            if name == "compare":
                pg.fill("#rw-cmp", "EXM, VODX.L, NSE:BBB, SPYX")
                pg.get_by_role("button", name="Compare", exact=True).click()
                wait_js(pg, "document.querySelector('#rw-panel-compare table.rw-cmp')")
            assert pg.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"), (name, size)
            if name in ("fundamentals", "notes", "compare"):
                shot(pg, f"{name}_{w}_{theme}")
        assert pg.errors == [], pg.errors
    finally:
        ctx.close()


def test_summary_tiles_are_labelled_when_data_is_missing_and_no_favicon_request(page):
    icons = []
    page.on("request", lambda r: "favicon" in r.url and icons.append(r.url))
    open_rw(page, symbol="ZZZQ")                               # unknown to every fake service -> no_data
    s = text(page, "#rw-panel-summary")
    for label in ("Market capitalisation", "P/E (trailing)", "Operating margin", "Revenue growth (fiscal year)"):
        assert label in s, label
    assert "Unavailable" in s and not any(x in s.upper() for x in ("MARKET_CAP", "PE_TTM", "OPERATING_MARGIN", "REVENUE_GROWTH"))
    titles = page.evaluate("() => [...document.querySelectorAll('#rw-panel-summary .metric')].map(m => m.title)")
    assert titles and all("has no data for ZZZQ" in t for t in titles)
    open_rw(page, symbol="SPYX")
    s = text(page, "#rw-panel-summary")
    assert "Expense ratio (net)" in s and "0.0945%" in s and "USD 796.87B" in s and "Dividend yield (trailing 12 months)" in s
    assert icons == [], icons                                  # the inline icon means /favicon.ico is never requested
