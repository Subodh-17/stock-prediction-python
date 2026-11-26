"""UX sprint 1 (workstation shell & navigation foundation): browser tests in real Chrome via Playwright, offline.

Reuses the S-3 harness (tests/test_s3_e2e_workstation.py): the real Flask app and /api/v2 routes on 127.0.0.1, a fake
"yahoo" quote provider returning one fixed DELAYED quote, fixture history bars, no news; the browser aborts every
request that is not to the local test server. Skips (does not fail) without Playwright/Chrome; opt-out STOCK_E2E=0.
"""
import json

import pytest

pytest.importorskip("playwright.sync_api")
from tests.test_s3_e2e_workstation import (  # noqa: E402,F401  (fixtures are used by name)
    base_url, browser, page, goto, wait_js, no_horizontal_overflow, shot)


def text(pg, sel):
    return pg.evaluate("s => (document.querySelector(s) || {}).textContent || ''", sel)


# ------------------------------------------------------------------------------------------- shell status
def test_rail_and_brand_status_come_from_the_server(page):
    goto(page, "overview", symbol="AAPL")
    wait_js(page, "document.getElementById('rft-mode').textContent === 'Paper (simulated)'", what="footer from /meta")
    assert text(page, "#rft-safe") == "Disabled on server"
    wait_js(page, "/Delayed/.test(document.getElementById('rft-fresh').textContent)", what="quote freshness in footer")
    assert text(page, "#rft-session").startswith("regular · AAPL")
    wait_js(page, "document.getElementById('brand-dot').classList.contains('ok-label')")
    assert page.get_attribute("#brand-dot", "aria-label") == "API status: API reachable"
    kv = text(page, "#ov-health-kv")
    assert "Paper (simulated)" in kv and "Disabled on server" in kv and "API reachable" in kv
    assert "Active Monitoring" not in page.inner_text("body") and "Live Trading OFF" not in page.inner_text("body")
    assert not page.console_errors, page.console_errors


def test_rail_reports_live_trading_when_the_server_enables_it(page):
    def meta(route):
        resp = route.fetch()
        body = resp.json()
        body["trading"]["live_trading_enabled_in_env"] = True
        route.fulfill(response=resp, body=json.dumps(body), content_type="application/json")
    page.route("**/api/v2/meta", meta)
    goto(page, "overview", symbol="AAPL")
    wait_js(page, "document.getElementById('rft-safe').textContent === 'Enabled on server'")
    assert "warn-label" in page.get_attribute("#rft-safe", "class")
    assert "gated classic flow" in page.get_attribute("#rft-safe", "title")
    assert text(page, "#rft-mode") == "Paper (simulated)"              # this API still never routes live orders
    wait_js(page, "/Enabled on server/.test(document.getElementById('ov-health-kv').textContent)")


def test_footer_states_without_instrument_and_on_quote_failure(page):
    goto(page, "overview")                                              # no instrument selected
    wait_js(page, "document.getElementById('rft-mode').textContent !== 'Checking…'")
    assert text(page, "#rft-session") == "No instrument" and text(page, "#rft-fresh") == "—"
    page.route("**/api/v2/quote?*", lambda r: r.fulfill(status=503, content_type="application/json",
                                                         body='{"error":"x","message":"provider down"}'))
    page.click("#top-pills .pill[data-sym='MSFT']")
    wait_js(page, "/Unavailable/.test(document.getElementById('rft-fresh').textContent)", what="unavailable quote state")
    assert "dn-label" in page.get_attribute("#rft-fresh", "class")
    # The brand dot mirrors the status strip, i.e. the most recent API response (here a later 200 for history).
    assert page.evaluate("""() => document.getElementById('brand-dot').className.replace('status-dot', '').trim()
                                  === document.getElementById('api-state').className.trim()""")


# ------------------------------------------------------------------------------------------- market tape
def test_tape_labels_freshness_and_is_one_keyboard_stop(page):
    goto(page, "overview", symbol="AAPL")
    wait_js(page, "document.querySelectorAll('#ticker-scroll .tick-item').length > 0", what="tape items")
    assert text(page, "#tape-label") == "MARKETS · DELAYED"
    real = page.locator("#ticker-scroll .tick-half:not(.tick-dup) .tick-item")
    n = real.count()
    assert n >= 5
    labels = real.evaluate_all("els => els.map(e => e.getAttribute('aria-label'))")
    assert all("Delayed" in (l or "") for l in labels), labels
    assert real.evaluate_all("els => els.map(e => e.getAttribute('tabindex'))").count("0") == 1
    dup = page.locator("#ticker-scroll .tick-dup")
    assert dup.get_attribute("aria-hidden") == "true"
    assert set(dup.locator(".tick-item").evaluate_all("els => els.map(e => e.getAttribute('tabindex'))")) == {"-1"}

    real.first.focus()
    assert page.evaluate("getComputedStyle(document.getElementById('ticker-scroll')).animationName") == "none"
    page.keyboard.press("ArrowRight")
    second = labels[1].split(" ")[0]
    assert page.evaluate("document.activeElement.getAttribute('aria-label')").startswith(second)
    page.keyboard.press("End")
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == labels[-1]
    page.keyboard.press("Home")
    page.keyboard.press("ArrowRight")
    page.keyboard.press("Enter")                                         # loads that instrument
    wait_js(page, f"document.getElementById('sym').value === {json.dumps(second)}", what="tape item loads its symbol")
    assert not page.console_errors, page.console_errors


def test_tape_pause_is_remembered(page):
    goto(page, "overview", symbol="AAPL")
    wait_js(page, "document.querySelectorAll('#ticker-scroll .tick-item').length > 0")
    assert page.get_attribute("#tape-toggle", "aria-pressed") == "false"
    page.click("#tape-toggle")                                            # mouse click: focus is not :focus-visible
    assert page.get_attribute("#tape-toggle", "aria-pressed") == "true"
    assert page.get_attribute("#tape-toggle", "aria-label") == "Resume market tape"
    page.mouse.move(5, 600)                                               # hover also pauses; measure without it
    scroll = "getComputedStyle(document.getElementById('ticker-scroll'))"
    # Paused in place: still animated (not reset to the start), just not moving.
    assert page.evaluate(scroll + ".animationName") != "none"
    assert page.evaluate(scroll + ".animationPlayState") == "paused"
    goto(page, "overview", symbol="AAPL", clear=False)
    assert page.get_attribute("#tape-toggle", "aria-pressed") == "true"


def test_reduced_motion_gets_a_static_tape(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    pg = ctx.new_page()
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.base, pg.console_errors = base_url, []
    try:
        goto(pg, "overview", symbol="AAPL")
        wait_js(pg, "document.querySelectorAll('#ticker-scroll .tick-item').length > 0")
        assert pg.evaluate("getComputedStyle(document.getElementById('ticker-scroll')).animationName") == "none"
        assert pg.locator("#tape-toggle").is_hidden() and pg.locator(".tick-dup").is_hidden()
    finally:
        ctx.close()


# ------------------------------------------------------------------------------------------- keyboard
def test_keyboard_shortcuts_navigate_and_respect_text_fields(page):
    goto(page, "overview", symbol="AAPL")
    page.locator("#view h1").click()                                       # focus on page content, not a field
    page.keyboard.press("/")
    assert page.evaluate("document.activeElement.id") == "sym"
    assert page.evaluate("document.activeElement.selectionEnd - document.activeElement.selectionStart") == 4
    page.keyboard.press("g"); page.keyboard.press("f")                     # typed into the field, NOT a shortcut
    assert page.evaluate("location.hash") == "#/overview"
    assert page.input_value("#sym") == "gf"
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement.id") != "sym"
    page.fill("#sym", "AAPL")
    page.locator("#view h1").click()

    page.keyboard.press("g"); page.keyboard.press("f")
    wait_js(page, "location.hash === '#/forecast'")
    wait_js(page, "document.querySelector('#view h1').textContent === 'Forecast Lab'")
    assert page.title() == "Forecast Lab · AAPL · Quant Workstation"
    assert page.get_attribute(".rail nav a[href='#/forecast']", "aria-current") == "page"
    page.keyboard.press("g"); page.keyboard.press("k")
    wait_js(page, "location.hash === '#/risk'")
    page.keyboard.press("Control+g")                                       # modifiers never start a shortcut
    page.keyboard.press("o")
    page.wait_for_timeout(200)
    assert page.evaluate("location.hash") == "#/risk"
    assert not page.console_errors, page.console_errors


def test_shortcut_dialog_traps_focus_and_restores_it(page):
    goto(page, "overview", symbol="AAPL")
    page.focus("#refresh-now")
    page.keyboard.press("Shift+Slash")                                     # "?"
    wait_js(page, "document.getElementById('kbd-help').open")
    assert page.evaluate("document.activeElement.id") == "kbd-close"
    assert page.locator("#kbd-help").get_by_role("cell", name="Forecast Lab").count() == 1
    page.keyboard.press("g"); page.keyboard.press("o")                     # shortcuts are off while the dialog is open
    assert page.evaluate("location.hash") == "#/overview"
    page.keyboard.press("Escape")
    wait_js(page, "!document.getElementById('kbd-help').open")
    assert page.evaluate("document.activeElement.id") == "refresh-now"
    page.click("#kbd-btn")
    wait_js(page, "document.getElementById('kbd-help').open")
    page.click("#kbd-close")
    wait_js(page, "!document.getElementById('kbd-help').open")
    assert page.evaluate("document.activeElement.id") == "kbd-btn"
    assert not page.console_errors, page.console_errors


# ------------------------------------------------------------------------------------------- responsive
def test_phone_nav_keeps_the_current_section_visible(page):
    page.set_viewport_size({"width": 390, "height": 844})
    goto(page, "settings", symbol="AAPL")                                   # last tab in the strip
    box = page.evaluate("""() => { const a = document.querySelector('.rail nav a[aria-current="page"]'),
        n = document.querySelector('.rail nav'), r = a.getBoundingClientRect(), q = n.getBoundingClientRect();
        return { left: r.left, right: r.right, navLeft: q.left, navRight: q.right, scrolled: n.scrollLeft }; }""")
    assert box["scrolled"] > 0 and box["left"] >= box["navLeft"] - 1 and box["right"] <= box["navRight"] + 1, box
    for sel in ("#theme-sel", "#refresh", "#refresh-now"):                 # phone keeps every header control
        assert page.locator(sel).is_visible(), sel
    assert page.locator("#kbd-btn").is_hidden()
    assert no_horizontal_overflow(page)
    shot(page, "ux1_phone_settings")
    assert not page.console_errors, page.console_errors


@pytest.mark.parametrize("vp", [(1440, 900), (1024, 768)], ids=["desktop", "tablet"])
def test_desktop_and_tablet_keep_full_header_controls(page, vp):
    page.set_viewport_size({"width": vp[0], "height": vp[1]})
    goto(page, "overview", symbol="AAPL")
    for sel in ("#theme-sel", "#refresh", "#refresh-now", "#kbd-btn", "#tape-toggle"):
        assert page.locator(sel).is_visible(), sel
    assert no_horizontal_overflow(page)
    assert not page.console_errors, page.console_errors
