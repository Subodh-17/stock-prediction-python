"""Sprint 4 in a real browser (Playwright + local Chrome/Edge), fully offline: alerts (create, edit, pause, delete,
evaluate, history), screener presets (save, load, update, rename, duplicate, delete, invalid preset), CSV export,
workstation backup download / restore, storage warning, error states, phone layout in both themes, console errors.

Test-only stubs as in tests/test_screener_e2e.py (synthetic daily history; fake quote provider; no outbound requests).
Every store lives in tmp_path (tests/conftest.py). Skips when Playwright or a Chromium browser is unavailable.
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

import alerts as al                              # noqa: E402
import config                                    # noqa: E402
import forecast_service as fs                    # noqa: E402
import market_data as md                         # noqa: E402
import news_feed                                 # noqa: E402
import screener_presets as ps                    # noqa: E402
import watchlists as wl                          # noqa: E402
from tests.test_v17_market_data import Fake, raw  # noqa: E402


def synth(ticker, period, interval, **_):
    from data_sources.base import DataSourceError
    if ticker == "FAILX":
        raise DataSourceError("upstream returned HTTP 500")
    rng = np.random.default_rng(abs(hash((ticker, interval, "s4e2e"))) % 2**31)
    n = 252
    idx = pd.date_range(end="2026-11-20", periods=n, freq="B")
    close = 150.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.012, n)))
    open_ = np.r_[150.0, close[:-1]]
    return pd.DataFrame({"Open": open_, "High": np.maximum(open_, close) * 1.004, "Low": np.minimum(open_, close) * 0.996,
                         "Close": close, "Volume": rng.integers(100_000, 900_000, n).astype(float)}, index=idx)


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("s4_e2e")
    mp = pytest.MonkeyPatch()
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY",
              "XAI_API_KEY", "GROK_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY", "RENDER"):
        mp.delenv(k, raising=False)
    mp.setenv("ENABLE_LIVE_TRADING", "false")
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp / "log.csv"))
    mp.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp / "ledger.json"))
    mp.setattr(config, "CHECKPOINT_DIR", str(tmp / "ck"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    mp.setattr(config, "ALERTS_MIN_EVAL_INTERVAL_SECONDS", 0)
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
        for job in list(fs.JOBS.values()):
            if job.get("kind") in ("screener", "alerts"):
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


EXPECTED_HTTP = re.compile(r"Failed to load resource: the server responded with a status of (400|404|409|503)")


@pytest.fixture
def page(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    pg = ctx.new_page()
    pg.console_errors = []
    pg.on("console", lambda m: m.type == "error" and not EXPECTED_HTTP.search(m.text) and pg.console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg.console_errors.append(f"pageerror: {e}"))
    pg.posts = []
    pg.on("request", lambda r: r.method != "GET" and "/api/v2/" in r.url and pg.posts.append((r.method, r.url.split("/api/v2")[1])))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base = base_url
    yield pg
    for job in list(fs.JOBS.values()):
        if job.get("kind") in ("screener", "alerts"):
            fs.wait_for(job, 30)
    assert pg.console_errors == [], pg.console_errors
    ctx.close()


def wait_js(pg, expr, timeout=20.0, what=None):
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


def no_overflow(pg):
    return pg.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")


def scoped(pg, scope, name):
    return pg.locator(scope).get_by_role("button", name=name, exact=True)


# ------------------------------------------------------------------------------------------------------------ alerts
def test_alert_create_validate_evaluate_edit_pause_delete(page):
    open_view(page, "alerts")
    wait_js(page, "document.querySelector('#al-sym')", what="the alert form")
    assert "No alerts yet" in text(page, "main") and "Not evaluated yet" in text(page, "main")
    # client-side validation: nothing is sent
    page.select_option("#al-type", "sma_cross")
    page.fill("#al-sym", "AAPL")
    page.fill("#al-p-fast", "200"); page.fill("#al-p-slow", "50")
    n = len(page.posts)
    page.get_by_role("button", name="Create alert").click()
    wait_js(page, "document.querySelector('.al-form .wl-msg.err') && document.querySelector('.al-form .wl-msg.err').textContent.includes('shorter')")
    assert len(page.posts) == n
    # create two alerts
    page.select_option("#al-type", "price_above")
    page.fill("#al-sym", "aapl"); page.fill("#al-p-threshold", "100")
    page.get_by_role("button", name="Create alert").click()
    wait_js(page, "document.querySelector('.st-table tr[data-sym=\"AAPL\"]')", what="the AAPL alert row")
    page.select_option("#al-type", "rsi_below"); page.fill("#al-sym", "MSFT"); page.fill("#al-p-threshold", "1")
    page.get_by_role("button", name="Create alert").click()
    wait_js(page, "document.querySelector('.st-table tr[data-sym=\"MSFT\"]')")
    # duplicate
    page.select_option("#al-type", "price_above"); page.fill("#al-sym", "AAPL"); page.fill("#al-p-threshold", "100")
    page.get_by_role("button", name="Create alert").click()
    wait_js(page, "document.querySelector('.al-form .wl-msg.err') && document.querySelector('.al-form .wl-msg.err').textContent.includes('already exists')")
    assert len(al.list_all()["alerts"]) == 2
    # evaluate
    page.get_by_role("button", name="Evaluate now").click()
    wait_js(page, "document.querySelector('tr[data-sym=\"AAPL\"]').textContent.includes('Triggered')", what="AAPL triggered")
    row = text(page, 'tr[data-sym="AAPL"]')
    assert "2026-11-20" in row and "New York" in row
    assert "Close above 100" in text(page, "main") and "Trigger history" in text(page, "main")
    wait_js(page, "[...document.querySelectorAll('.st-table')].pop().textContent.includes('AAPL')", what="history row")
    assert "Active" in text(page, 'tr[data-sym="MSFT"]')
    # re-arm (once-mode), edit, pause, delete with confirmation
    page.get_by_role("button", name="Re-arm alert AAPL Close above 100").click()
    wait_js(page, "document.querySelector('tr[data-sym=\"AAPL\"]').textContent.includes('Active')")
    page.get_by_role("button", name="Edit alert MSFT RSI 14 below 1").click()
    wait_js(page, "document.querySelector('#al-sym').disabled && document.querySelector('#al-sym').value === 'MSFT'")
    page.fill("#al-p-threshold", "25")
    page.get_by_role("button", name="Save changes").click()
    wait_js(page, "document.querySelector('tr[data-sym=\"MSFT\"]').textContent.includes('RSI 14 below 25')")
    page.get_by_role("button", name="Pause alert MSFT RSI 14 below 25").click()
    wait_js(page, "document.querySelector('tr[data-sym=\"MSFT\"]').textContent.includes('Paused')")
    page.get_by_role("button", name="Delete alert MSFT RSI 14 below 25").click()
    page.get_by_role("button", name="Keep").click()
    assert len(al.list_all()["alerts"]) == 2
    page.get_by_role("button", name="Delete alert MSFT RSI 14 below 25").click()
    page.get_by_role("button", name="Yes, delete").click()
    wait_js(page, "!document.querySelector('tr[data-sym=\"MSFT\"]')")
    assert [a["symbol"] for a in al.list_all()["alerts"]] == ["AAPL"]
    assert not any(u.startswith(("/paper", "/forecast", "/backtest")) for _, u in page.posts)   # nothing trading-related


def test_watchlist_row_opens_a_prefilled_alert_form(page):
    wl.add_symbol(wl.DEFAULT_ID, "NVDA")
    open_view(page, "watchlists")
    wait_js(page, "document.querySelector('tr[data-sym=\"NVDA\"]')")
    page.get_by_role("button", name="Create an alert for NVDA").click()
    wait_js(page, "location.hash === '#/alerts' && document.querySelector('#al-sym') && document.querySelector('#al-sym').value === 'NVDA'")


def test_alert_page_auto_evaluates_when_stale_and_reports_provider_errors(page):
    al.create("FAILX", {"type": "price_above", "threshold": 1})
    al.create("AAPL", {"type": "price_below", "threshold": 1})
    open_view(page, "alerts")
    wait_js(page, "document.querySelector('.al-run') && document.querySelector('.al-run').textContent.includes('Last evaluated')",
            what="the automatic evaluation")
    assert "provider error" in text(page, 'tr[data-sym="FAILX"]')
    assert "Evaluated automatically" in text(page, "main")


def test_alert_errors_and_unreadable_store(page):
    page.route("**/api/v2/alerts?*", lambda r: r.fulfill(status=503, content_type="application/json",
               body=json.dumps({"error": "state_unreadable", "message": "The saved alerts file is not valid JSON. Use Recover."})))
    open_view(page, "alerts")
    wait_js(page, "document.querySelector('.note.err') && document.querySelector('.note.err').textContent.includes('Recover alerts')")
    page.unroute("**/api/v2/alerts?*")
    open_view(page, "alerts")
    wait_js(page, "document.querySelector('#al-sym')")
    page.route("**/api/v2/alerts/evaluate", lambda r: r.fulfill(status=409, content_type="application/json",
               body=json.dumps({"error": "evaluated_recently", "message": "Alerts were evaluated moments ago; try again in 40s."})))
    page.get_by_role("button", name="Evaluate now").click()
    wait_js(page, "[...document.querySelectorAll('.wl-msg.err')].some(e => e.textContent.includes('moments ago'))")
    assert page.get_by_role("button", name="Evaluate now").is_enabled()


# ------------------------------------------------------------------------------------------------------------ presets
def _field(page, label):
    return page.evaluate("""t => { const l = [...document.querySelectorAll('.scr-form label')].find(x => x.textContent === t);
                                   return document.getElementById(l.htmlFor).value; }""", label)


def test_presets_save_load_update_rename_duplicate_delete(page):
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL MSFT", "rsi_max": "55"}})
    wait_js(page, "document.querySelector('#scr-preset')")
    assert "No saved presets yet" in text(page, "#scr-preset")
    page.fill("#scr-preset-name", "Low RSI pair")
    scoped(page, ".scr-presets", "Save as new").click()
    wait_js(page, "[...document.querySelector('#scr-preset').options].some(o => o.text === 'Low RSI pair')")
    p = ps.list_all()["presets"][0]
    assert p["config"] == {"universe": "custom", "filters": {"rsi": {"period": 14, "max": 55.0}}, "symbols": ["AAPL", "MSFT"]}
    page.get_by_role("button", name="Reset filters").click()
    assert _field(page, "Max RSI") == ""
    scoped(page, ".scr-presets", "Load").click()
    wait_js(page, "document.querySelector('.scr-form textarea').value === 'AAPL MSFT'")
    assert _field(page, "Max RSI") == "55"
    # update with a sort taken from the results table
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.scan-sum')", timeout=30)
    page.locator("button.th-sort[data-k='rsi']").click()
    scoped(page, ".scr-presets", "Update").click()
    wait_js(page, "document.querySelector('.scr-presets + .wl-msg').textContent.includes('Updated')")
    assert ps.get(p["id"])["config"]["sort"] == {"key": "rsi", "desc": True}
    # rename, duplicate, delete with confirmation
    page.fill("#scr-preset-name", "Pair")
    scoped(page, ".scr-presets", "Rename").click()
    wait_js(page, "[...document.querySelector('#scr-preset').options].some(o => o.text === 'Pair')")
    scoped(page, ".scr-presets", "Duplicate").click()
    wait_js(page, "[...document.querySelector('#scr-preset').options].some(o => o.text === 'Pair (copy)')")
    scoped(page, ".scr-presets", "Delete…").click()
    scoped(page, ".scr-presets", "Yes, delete").click()
    wait_js(page, "![...document.querySelector('#scr-preset').options].some(o => o.text === 'Pair (copy)')")
    assert [x["name"] for x in ps.list_all()["presets"]] == ["Pair"]


def test_an_invalid_preset_is_flagged_and_not_applied(page):
    w = wl.create("Gone"); wl.add_symbol(w["id"], "AAPL")
    ps.create("Old list", {"universe": "watchlist", "watchlist_id": w["id"], "filters": {"price_min": 5}})
    wl.delete(w["id"])
    open_view(page, "screener")
    wait_js(page, "document.querySelector('#scr-preset') && [...document.querySelector('#scr-preset').options].some(o => o.text === '⚠ Old list')")
    page.select_option("#scr-preset", label="⚠ Old list")
    wait_js(page, "document.querySelector('.scr-presets').textContent.includes('no longer exists')")
    scoped(page, ".scr-presets", "Load").click()
    wait_js(page, "document.querySelector('.scr-presets + .wl-msg.err') && document.querySelector('.scr-presets + .wl-msg.err').textContent.includes('cannot be loaded')")
    assert _field(page, "Min price") == ""


# ------------------------------------------------------------------------------------------------------------ CSV + backup
def test_csv_export_downloads_the_current_results(page):
    open_view(page, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL MSFT FAILX"}})
    wait_js(page, "document.querySelector('.scr-form')")
    page.get_by_role("button", name="Scan", exact=True).click()
    wait_js(page, "document.querySelector('.scan-sum')", timeout=30)
    with page.expect_download() as dl:
        page.get_by_role("button", name="⤓ Export CSV").click()
    d = dl.value
    assert re.fullmatch(r"screener_custom_\d{4}-\d{2}-\d{2}\.csv", d.suggested_filename)
    body = Path(d.path()).read_bytes().decode("utf-8-sig").splitlines()
    assert body[0].startswith("symbol,exchange,currency,status,evaluated_bar,close") and len(body) == 4
    assert body[3].startswith("FAILX,") and ",provider_error," in body[3]
    page.route("**/api/v2/screener/result.csv*", lambda r: r.fulfill(status=404, content_type="application/json",
               body=json.dumps({"error": "not_found", "message": "expired"})))
    page.get_by_role("button", name="⤓ Export CSV").click()
    wait_js(page, "document.querySelector('.scr-export .wl-msg.err') && document.querySelector('.scr-export .wl-msg.err').textContent.includes('expired')")


def test_backup_download_and_restore(page, tmp_path):
    wl.add_symbol(wl.DEFAULT_ID, "AAPL")
    al.create("AAPL", {"type": "price_above", "threshold": 5})
    open_view(page, "settings")
    wait_js(page, "document.querySelector('#ws-restore-file')", what="the backup panel")
    assert "Local disk" in text(page, "main")
    with page.expect_download() as dl:
        page.get_by_role("button", name="⤓ Download backup").click()
    backup = json.loads(Path(dl.value.path()).read_text(encoding="utf-8"))
    assert backup["format"] == "quant-workstation-backup" and dl.value.suggested_filename.startswith("workstation-backup-")
    wl.remove_symbol(wl.DEFAULT_ID, "AAPL")
    f = tmp_path / "b.json"; f.write_text(json.dumps(backup), encoding="utf-8")
    page.set_input_files("#ws-restore-file", str(f))
    assert page.get_by_role("button", name="Restore backup").is_disabled()            # needs the confirmation
    page.check("#ws-restore-ok")
    page.get_by_role("button", name="Restore backup").click()
    wait_js(page, "[...document.querySelectorAll('.wl-msg.ok')].some(e => e.textContent.includes('Restored'))")
    assert wl.get(wl.DEFAULT_ID)["symbols"] == ["AAPL"]
    bad = tmp_path / "bad.json"; bad.write_text("{not json", encoding="utf-8")
    page.set_input_files("#ws-restore-file", str(bad)); page.check("#ws-restore-ok")
    page.get_by_role("button", name="Restore backup").click()
    wait_js(page, "[...document.querySelectorAll('.wl-msg.err')].some(e => e.textContent.includes('not valid JSON'))")


def test_non_persistent_storage_is_announced(page, monkeypatch):
    monkeypatch.setattr(config, "WORKSTATION_STORAGE_DURABLE", "false")
    open_view(page, "alerts")
    wait_js(page, "document.querySelector('.note.warn') && document.querySelector('.note.warn').textContent.includes('not persistent')")
    open_view(page, "watchlists")
    wait_js(page, "document.querySelector('.note.warn') && document.querySelector('.note.warn').textContent.includes('Download a backup in Settings')")


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_phone_layouts_have_no_horizontal_overflow(browser, base_url, theme):
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base = base_url
    try:
        al.create("AAPL", {"type": "price_above", "threshold": 5, }, note="a fairly long note to test wrapping on phones")
        ps.create("Phone preset", {"universe": "custom", "symbols": ["AAPL"]})
        open_view(pg, "alerts", theme=theme)
        wait_js(pg, "document.querySelector('tr[data-sym=\"AAPL\"]') && document.querySelector('.al-run').textContent.includes('Last evaluated')")
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == theme and no_overflow(pg)
        open_view(pg, "screener", storage={"ws.scr": {"universe": "custom", "custom": "AAPL MSFT"}}, theme=theme)
        wait_js(pg, "document.querySelector('#scr-preset') && document.querySelector('#scr-preset').options.length === 2")
        pg.get_by_role("button", name="Scan", exact=True).click()
        wait_js(pg, "document.querySelector('.scan-sum')", timeout=30)
        assert no_overflow(pg)
        open_view(pg, "settings", theme=theme)
        wait_js(pg, "document.querySelector('#ws-restore-file')")
        assert no_overflow(pg) and errors == []
    finally:
        ctx.close()
