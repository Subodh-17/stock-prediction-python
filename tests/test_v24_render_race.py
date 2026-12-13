"""V24-N1 (root cause of the flaky Alerts e2e, V24-F15): a restored forecast must not redraw an unrelated view.

restoreSavedForecast() fetches this tab's last forecast after load. It used to call render() whatever view was open,
so a view that had already drawn its form (Alerts) was wiped and drawn again while the user or a test was using it.
Only the views that read S.forecast (overview, research, forecast, evaluation, backtest) need the redraw.

Method: a MutationObserver counts how often #al-sym disappears after it first appeared ("lost"). The forecast result
is delayed so it lands after the form is drawn. Reproduction: docs/v24_independent_review/f15_render_race_repro.py.
"""
import json
import os
import time

import pytest

if os.environ.get("STOCK_E2E", "1") == "0":
    pytest.skip("STOCK_E2E=0", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from tests.test_s3_e2e_workstation import base_url, browser, wait_js  # noqa: E402,F401  (fixtures are used by name)

FORECAST_DELAY_S = 0.6
RESTORED = {"symbol": "AAPL", "evaluation": {"period": {"start": "2025-11-01", "end": "2026-11-20"}}}
WATCH_ALERTS_FORM = """() => { window.__n1 = {seen: false, lost: 0};
  new MutationObserver(() => { const el = document.getElementById('al-sym');
    if (el) window.__n1.seen = true; else if (window.__n1.seen) { window.__n1.lost++; window.__n1.seen = false; } })
  .observe(document.documentElement, {childList: true, subtree: true}); }"""


def _open(browser, base_url, route, saved_forecast):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())

    def slow_forecast(r):
        time.sleep(FORECAST_DELAY_S)
        r.fulfill(status=200, content_type="application/json", body=json.dumps(RESTORED))
    pg.route("**/api/v2/forecast/result*", slow_forecast)
    pg.goto(base_url + "/static/theme-init.js", wait_until="domcontentloaded")
    pg.evaluate("""(fk) => { localStorage.clear(); sessionStorage.clear();
        localStorage.setItem('ws.symbol', JSON.stringify('AAPL'));
        if (fk) sessionStorage.setItem('ws.fkey', JSON.stringify({symbol: 'AAPL', key: 'fake-n1'})); }""", saved_forecast)
    pg.add_init_script(script="window.addEventListener('DOMContentLoaded', " + WATCH_ALERTS_FORM + ");")
    pg.goto(base_url + "/#/" + route, wait_until="domcontentloaded")
    return ctx, pg


def test_restored_forecast_does_not_redraw_the_alerts_form(browser, base_url):
    ctx, pg = _open(browser, base_url, "alerts", saved_forecast=True)
    try:
        wait_js(pg, "Boolean(document.getElementById('al-freq'))", what="Alerts form drawn")
        pg.wait_for_timeout(int(FORECAST_DELAY_S * 1000) + 1500)   # the restore has landed by now
        assert pg.evaluate("window.__n1") == {"seen": True, "lost": 0}
    finally:
        ctx.close()


def test_restored_forecast_still_redraws_a_view_that_uses_it(browser, base_url):
    # Backtest reads S.forecast: before the restore it shows "No forecast yet", after it the form carries the
    # restored evaluation period. Guards against fixing N1 by dropping the redraw altogether.
    ctx, pg = _open(browser, base_url, "backtest", saved_forecast=True)
    try:
        wait_js(pg, "[...document.querySelectorAll('input')].some(i => i.value === '2025-11-01')", timeout=15,
                what="Backtest redrawn with the restored forecast's evaluation period")
    finally:
        ctx.close()
