"""V25 browser tests: forecast recovery after a failed request, dashboard panels, and Cosmic Market Insights."""
import json
import os
from urllib.parse import parse_qs, urlparse

import pytest

if os.environ.get("STOCK_E2E", "1") == "0":
    pytest.skip("STOCK_E2E=0", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from tests.test_s3_e2e_workstation import base_url, browser, page, wait_js  # noqa: E402,F401
from tests.test_v24_render_race import _fc_payload, _new_page, _seed_storage  # noqa: E402


def _json(status, body):
    return lambda r: r.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def _main_has(pg, text, what):
    wait_js(pg, f"document.querySelector('main').innerText.includes({json.dumps(text)})", what=what)


def test_a_finished_forecast_survives_one_failed_result_request(browser, base_url):
    ctx, pg = _new_page(browser, base_url)
    try:
        calls = {"n": 0}

        def result(r):
            calls["n"] += 1
            _json(*((503, {"error": "busy", "message": "Busy"}) if calls["n"] == 1 else (200, _fc_payload(price=233.00))))(r)
        pg.route("**/api/v2/forecast", _json(200, {"id": "job-x"}))
        pg.route("**/api/v2/jobs/job-x", _json(200, {"id": "job-x", "status": "done", "stage": "done", "result_key": "key-x"}))
        pg.route("**/api/v2/forecast/result?key=key-x", result)
        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "document.getElementById('run') && !document.getElementById('run').disabled", what="forecast form")
        pg.click("#run")
        _main_has(pg, "Busy", "the failed request is reported")
        pg.click("main .note.err button")
        _main_has(pg, "233.00", "Retry loads the finished forecast")
        assert pg.evaluate("sessionStorage.getItem('ws.activeJob')") is None
    finally:
        ctx.close()


def test_a_lost_job_does_not_hide_the_last_saved_forecast(browser, base_url):
    ctx, pg = _new_page(browser, base_url)
    try:
        pg.route("**/api/v2/jobs/gone", _json(404, {"error": "not_found", "message": "No such job"}))
        pg.route("**/api/v2/forecast/result?key=saved", _json(200, _fc_payload(price=207.50)))
        _seed_storage(pg, base_url, "saved")
        pg.evaluate("sessionStorage.setItem('ws.activeJob', JSON.stringify({id: 'gone', symbol: 'AAPL', t0: Date.now()}))")
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        _main_has(pg, "207.50", "the saved forecast is shown")
        assert pg.evaluate("sessionStorage.getItem('ws.activeJob')") is None
    finally:
        ctx.close()


# ------------------------------------------------------------------------------------------------ Cosmic Market Insights
@pytest.fixture
def cosmic_on(monkeypatch):
    monkeypatch.setenv("COSMIC_ENABLED", "true")


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("on", [False, True])
def test_the_cosmic_page_can_be_found_only_when_it_is_switched_on(page, monkeypatch, on, width):
    monkeypatch.setenv("COSMIC_ENABLED", "true") if on else monkeypatch.delenv("COSMIC_ENABLED", raising=False)
    calls = []
    page.on("request", lambda r: calls.append(r.url) if "/api/v2/cosmic" in r.url else None)
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(page.base + "/#/overview")
    wait_js(page, "document.getElementById('rft-mode').textContent.startsWith('Paper')", what="server settings loaded")
    if width == 390:
        page.click("#nav-toggle")
    assert page.is_visible('.rail nav a[href="#/settings"]')
    assert page.is_visible('.rail nav a[href="#/cosmic"]') is on
    assert page.get_by_text("ENTERTAINMENT", exact=True).is_visible() is on
    if width == 390:
        page.click("#nav-close")
    page.keyboard.press("?")
    assert page.is_visible("#kbd-help tr:has-text('Settings')") and page.is_visible("#kbd-help tr:has-text('Astrology Stock Insights')") is on
    page.keyboard.press("Escape")
    page.keyboard.press("g"), page.keyboard.press("c")
    page.wait_for_timeout(300)
    assert page.url.endswith("#/cosmic" if on else "#/overview")
    page.goto(page.base + "/?direct=1#/cosmic")                       # an old bookmark
    if on:
        page.wait_for_selector("#cz-disclaimer")
    else:
        wait_js(page, "document.title.startsWith('Market Overview')", what="the overview opens instead")
        assert page.locator("#cz-disclaimer").count() == 0 and calls == []
    assert page.console_errors == []


def test_cosmic_page_works_without_birth_details_then_saves_and_deletes_them(page, cosmic_on):
    import config
    from cosmic import DISCLAIMER
    pg, orders = page, []
    pg.on("request", lambda r: orders.append(r.url) if r.method != "GET" and "/cosmic/" not in r.url else None)
    pg.goto(pg.base + "/#/overview")
    pg.keyboard.press("g"), pg.keyboard.press("c")
    pg.wait_for_selector(".cz-wheel")
    assert pg.is_visible("#cz-disclaimer") and pg.inner_text("#cz-disclaimer") == DISCLAIMER
    assert "Astrology Stock Insights" in pg.inner_text("main h1")
    pg.wait_for_selector(".cz-card")
    assert pg.locator(".cz-card").count() == 11
    pg.wait_for_selector("#cz-history table tbody tr")
    assert pg.locator("#cz-history table tbody tr").count() == 7
    pg.click("#cz-history button:has-text('14 days')")
    wait_js(pg, "document.querySelectorAll('#cz-history table tbody tr').length === 14", what="14-day history")
    pg.locator("#cz-history button:has-text('Inspect themes')").last.click()
    wait_js(pg, "document.getElementById('cz-themes').innerText.includes('Viewing historical themes')", what="historical themes loaded")
    pg.click("#cz-themes button:has-text('Back to today')")
    wait_js(pg, "document.getElementById('cz-themes').innerText.includes('Today’s sky themes')", what="back to today")
    assert pg.locator(".cz-day").count() == 7 and "you do not need to" in pg.inner_text("main")
    pg.select_option("#cz-sign", "Leo")
    assert "Leo: Warm" in pg.inner_text(".cz-reading")
    pg.fill("#cz-date", "1991-07-04")
    pg.click("text=Save birth details")                              # no consent: the browser stops the form
    assert not os.path.exists(config.COSMIC_PROFILE_PATH)
    pg.check("#cz-consent")
    pg.click("text=Save birth details")
    _main_has(pg, "Birth details saved.", "the profile is saved")
    assert "Sun in Cancer" in pg.inner_text("main") and "Add your birth" not in pg.inner_text(".cz-hero")
    assert "Pisces or Aries" in pg.inner_text("main") or "Aquarius or Pisces" in pg.inner_text("main")   # Moon, time unknown
    pg.click("text=Delete birth details")
    pg.click("text=Yes, delete")
    _main_has(pg, "Birth details deleted from this server and this browser.", "the profile is deleted")
    assert not os.path.exists(config.COSMIC_PROFILE_PATH) and pg.input_value("#cz-date") == ""
    assert pg.evaluate("localStorage.getItem('ws.cosmicSign')") == "null" and pg.input_value("#cz-sign") == ""
    assert orders == [] and pg.console_errors == []


@pytest.mark.parametrize("width", [390, 768, 1440])
def test_cosmic_page_never_scrolls_sideways_and_keeps_fields_inside(page, width, cosmic_on):
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(page.base + "/#/cosmic")
    page.wait_for_selector(".cz-wheel"), page.wait_for_selector("#cz-lon"), page.wait_for_selector(".cz-card")
    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    assert page.evaluate("[...document.querySelectorAll('.cz-form input,.cz-form select')].every(e => e.getBoundingClientRect().right <= e.closest('.bd').getBoundingClientRect().right)")


def test_cosmic_page_keeps_the_disclaimer_when_the_server_fails(page, cosmic_on):
    page.route("**/api/v2/cosmic*", _json(503, {"error": "ephemeris_unavailable", "message": "Planet positions are unavailable."}))
    page.goto(page.base + "/#/cosmic")
    _main_has(page, "Planet positions are unavailable.", "the failure is explained")
    assert page.is_visible("#cz-disclaimer") and page.locator(".cz-wheel").count() == 0


# ------------------------------------------------------------------------------------------------------------- dashboard
def _quote(symbol, price, prev=100.0, freshness="delayed", **extra):
    return {"symbol": symbol, "exchange": "US/UNSPECIFIED", "currency": "USD", "price": price, "prev_close": prev, "low": 90.0, "high": 110.0,
            "freshness": freshness, "is_stale": freshness == "stale", "provider": "test", "source_ts": "2026-01-05T15:00:00+00:00", **extra}


def _dashboard(pg, watch, portfolio=None, alerts=None):
    """Route every dashboard source. `watch` holds the quotes of the default watchlist; the tape is empty."""
    def quotes(r):
        asked = parse_qs(urlparse(r.request.url).query)["symbols"][0].split(",")
        found = {q["symbol"]: q for q in watch}
        _json(200, {"quotes": [found.get(s) or (_quote(s, 105.0) if s.startswith("^") else _quote(s, None, freshness="unavailable")) for s in asked]})(r)
    pg.route("**/api/v2/quotes?*", quotes)
    pg.route("**/api/v2/watchlists", _json(200, {"default_id": "w", "revision": 1, "limits": {}, "watchlists": [
        {"id": "w", "name": "Main", "symbols": [q["symbol"] for q in watch], "count": len(watch), "revision": 1, "is_default": True}]}))
    pg.route("**/api/v2/portfolio", portfolio or _json(200, {"cash": 1000.0, "currency": "USD", "equity_available": True, "equity_estimate": 1000.0,
                                                            "incomplete": False, "positions": [], "trades_today": 0}))
    pg.route("**/api/v2/alerts?*", alerts or _json(200, {"alerts": [], "history": [], "last_run": None}))
    pg.goto(pg.base + "/#/overview")


def _panel(pg, title):
    return pg.locator("section.pan", has=pg.locator("h2", has_text=title))


def test_movers_rank_only_current_quotes_and_say_what_they_cover(page):
    _dashboard(page, [_quote("UPA", 101.0), _quote("UPB", 109.0), _quote("DOWN", 95.0), _quote("FLAT", 100.0), _quote("OLD", 150.0, freshness="stale")])
    _main_has(page, "4 symbols ranked.", "movers")
    movers = _panel(page, "Gainers and losers")
    assert movers.locator("li a").all_inner_texts() == ["UPB", "UPA", "DOWN"]
    assert "Not the whole market" in movers.inner_text() and "Delayed" in movers.locator("li").first.inner_text()


def test_index_band_shows_level_change_range_and_freshness(page):
    _dashboard(page, [_quote("UPA", 101.0)])
    page.wait_for_selector(".ov-index")
    assert page.locator(".ov-index").count() == 6
    first = page.locator(".ov-index").first
    assert all(t in first.inner_text() for t in ("S&P 500", "105.00", "+5.00%", "Delayed"))
    assert first.locator(".ov-range").get_attribute("aria-label") == "Day range 90.00 to 110.00"
    assert first.locator(".ov-range i").get_attribute("style") == "left:75.0%"


def test_a_position_at_break_even_shows_neither_gain_nor_loss(page):
    body = {"cash": 900.0, "currency": "USD", "equity_available": True, "equity_estimate": 1000.0, "incomplete": False, "trades_today": 1, "starting_cash_config": 1000.0,
            "retrieved_ts": "2026-01-05T15:00:00+00:00", "live_account": {"connected_via_this_ui": False, "message": ""}, "positions": [
                {"symbol": "UPA", "quantity": 1, "currency": "USD", "avg_entry": 100.0, "price": 100.0, "market_value": 100.0, "unrealized_pnl": -0.0000001, "quote_freshness": "delayed"}]}
    _dashboard(page, [_quote("UPA", 100.0)], portfolio=_json(200, body))
    _main_has(page, "Unrealized gain or loss", "portfolio summary")
    assert "■ USD 0.00" in _panel(page, "Paper portfolio").inner_text()
    page.goto(page.base + "/#/portfolio")
    _main_has(page, "■ USD 0.00", "the positions table")
    assert "▼" not in page.inner_text("main table")


def test_an_unpriced_position_is_never_summed(page):
    body = {"cash": 900.0, "currency": None, "equity_available": False, "equity_estimate": None, "equity_reason": "No usable quote for UPA.", "incomplete": True, "trades_today": 1,
            "positions": [{"symbol": "UPA", "currency": "USD", "unrealized_pnl": None, "quote_freshness": "unavailable"}]}
    _dashboard(page, [_quote("UPA", 100.0)], portfolio=_json(200, body))
    _main_has(page, "No usable quote for UPA.", "the reason")
    assert _panel(page, "Paper portfolio").inner_text().count("Not available") == 2


def test_one_failing_panel_does_not_hide_the_others_and_can_be_retried(page):
    calls = []

    def alerts(r):
        calls.append(1)
        _json(*((503, {"error": "storage", "message": "Alerts file is busy."}) if len(calls) == 1 else (200, {"history": [
            {"symbol": "UPA", "description": "Price above 100", "bar": "2026-01-02"}], "last_run": None, "alerts": [{"enabled": True}, {"enabled": False}]})))(r)
    _dashboard(page, [_quote("UPA", 101.0)], alerts=alerts)
    _main_has(page, "Alerts file is busy.", "the failed panel")
    assert "Estimated value" in page.inner_text("main") and page.locator(".ov-index").count() == 6
    _panel(page, "Alerts").locator("button", has_text="Retry").click()
    _main_has(page, "1 of 2 alerts are on.", "the retried panel")
    assert "Price above 100" in _panel(page, "Alerts").inner_text()


@pytest.mark.parametrize("freshness, is_open", [("stale", True), ("delayed", False)])
def test_quote_details_open_by_themselves_only_when_something_is_wrong(page, freshness, is_open):
    page.route("**/api/v2/quote?*", _json(200, _quote("AAPL", 101.0, freshness=freshness)))
    _dashboard(page, [_quote("AAPL", 101.0, freshness=freshness)])
    page.fill("#sym", "AAPL")
    page.press("#sym", "Enter")
    page.wait_for_selector(".ov-quote", state="attached")
    page.wait_for_function("open => document.querySelector('.ov-quote').open === open", arg=is_open)


# ------------------------------------------------------------------------------------------------ theme, order and cancel
def _forecast_page(browser, base_url, scheme):
    ctx, pg = _new_page(browser, base_url)
    pg.emulate_media(color_scheme=scheme)
    pg.route("**/api/v2/forecast/result?key=saved", _json(200, _fc_payload()))
    _seed_storage(pg, base_url, "saved")
    pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
    wait_js(pg, "document.querySelector('main canvas') && document.querySelector('#fe')", what="the chart and the form")
    return ctx, pg


@pytest.mark.parametrize("before, after", [("light", "dark"), ("dark", "light")])
def test_a_system_theme_change_recolours_the_chart_and_leaves_the_form_alone(browser, base_url, before, after):
    pixels = "document.querySelector('main canvas').toDataURL()"
    ctx, pg = _forecast_page(browser, base_url, after)                         # what the chart must look like: drawn fresh in the new theme
    wanted = pg.evaluate(pixels)
    ctx.close()
    ctx, pg = _forecast_page(browser, base_url, before)
    try:
        old = pg.evaluate(pixels)
        assert old != wanted
        pg.fill("#fe", "37"), pg.focus("#fe")
        pg.evaluate("""() => { window.draws = 0; window.field = document.querySelector('#fe');
            for (const c of document.querySelectorAll('canvas')) { const f = c.redraw; c.redraw = () => { window.draws++; f(); }; } }""")
        pg.emulate_media(color_scheme=after)
        wait_js(pg, f"document.documentElement.dataset.theme === {after!r}", what="the new theme")
        pg.wait_for_timeout(400)
        assert pg.evaluate(pixels) == wanted                                   # lines, axis labels and grid
        assert pg.evaluate("[draws, document.querySelector('#fe') === field, document.activeElement === field, field.value]") == [1, True, True, "37"]
        legend = pg.evaluate("[...document.querySelectorAll('main .legend .sw')].map(e => getComputedStyle(e).borderTopColor)")
        assert legend and pg.console_errors == []
    finally:
        ctx.close()


def test_a_system_theme_change_recolours_the_main_price_chart(page):
    from tests.test_s3_e2e_workstation import goto
    drawn = "() => { const c = document.querySelector('.pc-stage canvas'); return c && !c.hidden && c.height > 200 ? c.toDataURL() : null; }"

    def fresh(scheme):
        page.emulate_media(color_scheme=scheme)
        goto(page, "research", symbol="AAPL")
        wait_js(page, f"({drawn})()", what="the price chart")
        page.wait_for_timeout(500)
        return page.evaluate(drawn)
    dark, light = fresh("dark"), fresh("light")
    assert dark != light
    page.emulate_media(color_scheme="dark")
    page.wait_for_timeout(500)
    assert page.evaluate(drawn) == dark


def _order_form(page, quantity):
    from tests.test_s3_e2e_workstation import goto
    goto(page, "portfolio", symbol="AAPL")
    page.wait_for_selector("#oqty")
    page.fill("#oqty", quantity), page.check("input[name=cf]")
    held = []
    page.route("**/api/v2/paper/order", lambda r: held.append(r))                           # the order stays in flight until the test lets it go
    return held


@pytest.mark.parametrize("how", ["mouse", "keyboard"])
def test_an_order_in_flight_cannot_be_sent_twice(page, how):
    held = _order_form(page, "3")

    def held_shares():
        return sum(p["quantity"] for p in page.request.get(page.base + "/api/v2/portfolio").json()["positions"])
    owned = held_shares()
    button = page.locator("button", has_text="Place simulated order")
    if how == "mouse":
        button.dblclick()
        button.click(force=True)
    else:
        page.focus("#oqty")
        for _ in range(3):
            page.keyboard.press("Enter")
    page.wait_for_timeout(300)
    assert len(held) == 1 and button.is_disabled()
    held[0].continue_()                                                        # the real server fills it
    _main_has(page, "Price source: yahoo", "the confirmation, still there after the page is redrawn")
    assert held_shares() == owned + 3 and page.input_value("#oqty") == "" and len(held) == 1


def test_a_filled_order_still_says_so_when_the_page_cannot_be_refreshed(page):
    held = _order_form(page, "3")
    page.locator("button", has_text="Place simulated order").click()
    page.wait_for_timeout(200)
    page.route("**/api/v2/portfolio", _json(503, {"error": "busy", "message": "Server is busy."}))
    held[0].continue_()
    _main_has(page, "Server is busy.", "the refresh failed")
    assert "Price source: yahoo" in page.inner_text("main")                             # or the user would order again


def test_a_refused_order_can_be_corrected_and_sent_again(page):
    held = _order_form(page, "3")
    page.locator("button", has_text="Place simulated order").click()
    page.wait_for_timeout(200)
    _json(400, {"error": "rejected", "message": "Over the limit."})(held[0])
    _main_has(page, "Over the limit.", "the refusal")
    assert page.input_value("#oqty") == "3" and page.locator("button", has_text="Place simulated order").is_enabled()


def test_a_failed_cancel_stays_visible_and_can_be_repeated(browser, base_url):
    ctx, pg = _new_page(browser, base_url)
    try:
        job, cancels = {"status": "running"}, []

        def cancel(r):
            cancels.append(1)
            if len(cancels) == 1:
                return _json(503, {"error": "busy", "message": "Server is busy."})(r)
            _json(200, {"cancel_requested": True, "note": "Cancellation is checked between stages."})(r)
        pg.route("**/api/v2/forecast", _json(200, {"id": "job-c"}))
        pg.route("**/api/v2/jobs/job-c", lambda r: _json(200, {"id": "job-c", "stage": "training", **job})(r))
        pg.route("**/api/v2/jobs/job-c/cancel", cancel)
        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "document.getElementById('run') && !document.getElementById('run').disabled", what="forecast form")
        pg.click("#run")
        _main_has(pg, "running: training", "the run has started")
        pg.click("#cancel")
        _main_has(pg, "Not cancelled. Server is busy.", "the failure")
        pg.wait_for_timeout(3500)                                              # two more progress updates
        assert "Not cancelled. Server is busy." in pg.inner_text("main") and pg.is_enabled("#cancel")
        pg.click("#cancel")
        _main_has(pg, "Cancellation is checked between stages.", "the request was accepted")
        assert "Not cancelled." not in pg.inner_text("main") and pg.is_disabled("#cancel")
        job["status"] = "cancelled"
        _main_has(pg, "Cancelled.", "the end of the run")
        assert "Cancellation is checked" not in pg.inner_text("main") and pg.is_enabled("#run") and len(cancels) == 2
    finally:
        ctx.close()
