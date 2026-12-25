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
    # Stage 2.2E (UX-02, UX-06, UX-12): accessible mobile drawer, <= 100px compact sticky top bar, persistent .rail-footer, >= 40px touch targets.
    for vp in ((390, 844), (768, 1024)):
        page.set_viewport_size({"width": vp[0], "height": vp[1]})
        goto(page, "settings", symbol="AAPL")
        closed = page.evaluate("""() => {
            const top = document.querySelector('header.top');
            const tr = top.getBoundingClientRect();
            const rft = document.querySelector('.rail-footer');
            return {
                mobCur: (document.getElementById('mob-cur-sec') || {}).textContent.trim(),
                topH: Math.round(tr.height * 10) / 10,
                topPos: getComputedStyle(top).position,
                navBtnH: Math.round(document.getElementById('nav-toggle').getBoundingClientRect().height),
                ctlBtnH: Math.round(document.getElementById('top-ctl-btn').getBoundingClientRect().height),
                symH: Math.round(document.getElementById('sym').getBoundingClientRect().height),
                rftVisible: rft && rft.getBoundingClientRect().height > 0 && getComputedStyle(rft).display !== 'none',
                rftMode: document.getElementById('rft-mode').textContent,
                rftSafe: document.getElementById('rft-safe').textContent,
            };
        }""")
        assert closed["mobCur"] == "Settings", closed
        assert closed["topH"] <= 100 and closed["topPos"] == "sticky", closed
        assert closed["rftVisible"] and closed["rftMode"] != "Checking…", closed
        assert closed["navBtnH"] >= 40 and closed["ctlBtnH"] >= 40 and closed["symH"] >= 40, closed
        assert page.locator("#theme-sel").is_hidden()
        assert page.locator("#kbd-btn").is_hidden()

        # Open accessible Navigation Drawer: all 4 groups visible, focus moves to #nav-close, Tab trap & Escape work
        page.click("#nav-toggle")
        wait_js(page, "document.getElementById('rail-nav').classList.contains('open')")
        drawer = page.evaluate("""() => {
            const nav = document.getElementById('rail-nav');
            const grps = [...nav.querySelectorAll('.grp')].filter(g => getComputedStyle(g).display !== 'none').length;
            const links = [...nav.querySelectorAll('a')].filter(a => !a.hidden && getComputedStyle(a).display !== 'none');
            const cur = nav.querySelector('a[aria-current="page"]');
            return {
                activeId: (document.activeElement || {}).id,
                grps,
                minLinkH: Math.min(...links.map(a => Math.round(a.getBoundingClientRect().height))),
                curBottom: Math.round(cur.getBoundingClientRect().bottom),
                navH: nav.getBoundingClientRect().height,
            };
        }""")
        assert drawer["activeId"] == "nav-close", drawer
        assert drawer["grps"] == 4 and drawer["minLinkH"] >= 44, drawer
        assert drawer["curBottom"] <= drawer["navH"] + 1, drawer

        # Verify keyboard focus trap wraps cleanly from #nav-close (Shift+Tab) -> last link & Escape restores #nav-toggle
        page.keyboard.press("Shift+Tab")
        assert page.evaluate("document.activeElement.getAttribute('href')") == "#/settings"
        # E3: clicking a non-focusable drawer heading must keep Tab trap & Escape active
        page.click("#rail-nav .grp")
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") == "nav-close"
        page.keyboard.press("Escape")
        wait_js(page, "!document.getElementById('rail-nav').classList.contains('open')")
        assert page.evaluate("document.activeElement.id") == "nav-toggle"

        # Backdrop click closes drawer, and clicking a link navigates & closes drawer
        page.click("#nav-toggle")
        wait_js(page, "document.getElementById('rail-nav').classList.contains('open')")
        page.locator("#nav-backdrop").click(position={"x": vp[0] - 10, "y": 200})
        wait_js(page, "!document.getElementById('rail-nav').classList.contains('open')")

        page.click("#nav-toggle")
        wait_js(page, "document.getElementById('rail-nav').classList.contains('open')")
        page.click("#rail-nav a[href='#/overview']")
        wait_js(page, "location.hash === '#/overview' && !document.getElementById('rail-nav').classList.contains('open')")

        # Expand secondary Controls drawer: exposes theme, refresh, pills at touch target heights
        page.click("#top-ctl-btn")
        wait_js(page, "document.getElementById('top-secondary').classList.contains('open')")
        for sel in ("#theme-sel", "#refresh", "#refresh-now"):
            assert page.locator(sel).is_visible(), sel
            assert page.evaluate(f"document.querySelector({json.dumps(sel)}).getBoundingClientRect().height >= 40"), sel
        assert no_horizontal_overflow(page)
        page.click("#top-ctl-btn")
    shot(page, "ux1_phone_settings")
    assert not page.console_errors, page.console_errors


@pytest.mark.parametrize("vp", [(390, 844), (768, 1024)], ids=["phone_390", "portrait_768"])
def test_mobile_scrolled_sticky_header_keeps_mode_and_api_visible(page, vp):
    # Stage 2.2E E1 remediation: #api-state, #api-dot, and #trade-mode remain visible inside sticky .top
    # on phone/portrait-tablet viewports even with #top-secondary collapsed and after scrolling down.
    page.set_viewport_size({"width": vp[0], "height": vp[1]})
    goto(page, "overview", symbol="AAPL")
    wait_js(page, "document.getElementById('api-state').textContent === 'API reachable'")
    wait_js(page, "document.getElementById('trade-mode').textContent === 'Paper trading only'")
    assert page.locator("#theme-sel").is_hidden()

    page.evaluate("window.scrollTo(0, 900)")
    wait_js(page, "window.scrollY >= 400", what="vertical scroll")
    scrolled = page.evaluate("""() => {
        const top = document.querySelector('header.top').getBoundingClientRect();
        const strip = document.getElementById('sys-strip').getBoundingClientRect();
        const dot = document.getElementById('api-dot').getBoundingClientRect();
        const api = document.getElementById('api-state');
        const apiR = api.getBoundingClientRect();
        const tm = document.getElementById('trade-mode');
        const tmR = tm.getBoundingClientRect();
        const inView = (r) => r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight && r.right <= window.innerWidth;
        return {
            scrollY: window.scrollY,
            secOpen: document.getElementById('top-secondary').classList.contains('open'),
            topTop: Math.round(top.top),
            topH: Math.round(top.height * 10) / 10,
            stripOk: inView(strip) && strip.bottom <= top.bottom + 1,
            dotOk: inView(dot),
            apiOk: inView(apiR),
            tmOk: inView(tmR),
            apiText: api.textContent.trim(),
            tmText: tm.textContent.trim(),
        };
    }""")
    assert not scrolled["secOpen"] and scrolled["scrollY"] >= 400, scrolled
    assert scrolled["topTop"] <= 1 and scrolled["topH"] <= 100, scrolled
    assert scrolled["stripOk"] and scrolled["dotOk"] and scrolled["apiOk"] and scrolled["tmOk"], scrolled
    assert scrolled["apiText"] == "API reachable" and scrolled["tmText"] == "Paper trading only", scrolled
    assert no_horizontal_overflow(page)
    assert not page.console_errors, page.console_errors

    # Also verify honest API error reporting remains visible while scrolled with Controls collapsed.
    def _fail_api(r):
        r.fulfill(status=503, content_type="application/json", body='{"error":"x","message":"down"}')
    page.route("**/api/v2/**", _fail_api)
    page.fill("#sym", "MSFT")
    page.click("#symform button[type='submit']")
    wait_js(page, "document.getElementById('api-state').textContent === 'API error (5xx)'")
    assert page.locator("#api-state").is_visible() and page.locator("#trade-mode").is_visible()
    page.unroute("**/api/v2/**", _fail_api)


@pytest.mark.parametrize("vp", [(1440, 900), (1024, 768)], ids=["desktop", "tablet"])
def test_desktop_and_tablet_keep_full_header_controls(page, vp):
    page.set_viewport_size({"width": vp[0], "height": vp[1]})
    goto(page, "overview", symbol="AAPL")
    for sel in ("#theme-sel", "#refresh", "#refresh-now", "#kbd-btn", "#tape-toggle"):
        assert page.locator(sel).is_visible(), sel
    assert no_horizontal_overflow(page)
    assert not page.console_errors, page.console_errors


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_classic_pages_resolve_shared_sans_font(browser, base_url, theme):
    # Stage 2.2B.1 F1 regression: style.css must inherit --sans from tokens.css rather than cycling to serif.
    ctx = browser.new_context(viewport={"width": 1280, "height": 820}, color_scheme=theme)
    pg = ctx.new_page()
    try:
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
        pg.goto(base_url + "/static/theme-init.js")
        pg.evaluate("t => localStorage.setItem('ws.theme', JSON.stringify(t))", theme)
        for path in ("/login", "/predict/claim/missing-f1-check"):
            pg.goto(base_url + path, wait_until="domcontentloaded")
            info = pg.evaluate("""() => {
                const root = getComputedStyle(document.documentElement);
                const body = getComputedStyle(document.body);
                const pEl = document.querySelector('main p');
                return {
                    theme: document.documentElement.getAttribute('data-theme'),
                    sansVar: root.getPropertyValue('--sans').trim(),
                    bodyFont: body.fontFamily,
                    pFont: pEl ? getComputedStyle(pEl).fontFamily : body.fontFamily,
                };
            }""")
            assert info["theme"] == theme, (path, info)
            assert info["sansVar"] and "Segoe UI" in info["sansVar"], (path, info)
            for fam in (info["bodyFont"], info["pFont"]):
                low = fam.lower()
                assert not low.startswith("times") and "serif" not in low.split(",")[0], (path, fam)
                assert any(k in low for k in ("segoe ui", "sf pro", "system-ui", "helvetica neue", "arial")), (path, fam)
    finally:
        ctx.close()


def test_mobile_footer_kv_pairs_and_classic_return_links(browser, base_url):
    # Stage 2.2B.2: phone footer Session key/value pair stays on same row (F4) & classic error has Workstation return link.
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    pg = ctx.new_page()
    try:
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
        pg.goto(base_url + "/#/overview", wait_until="domcontentloaded")
        wait_js(pg, "document.getElementById('rft-session') && document.getElementById('rft-session').textContent.length > 0")
        pair = pg.evaluate("""() => {
            const dts = Array.from(document.querySelectorAll('.rail-footer dt'));
            const sessDt = dts.find(d => d.textContent.trim().startsWith('Session'));
            const sessDd = document.getElementById('rft-session');
            const r1 = sessDt.getBoundingClientRect(), r2 = sessDd.getBoundingClientRect();
            return { dtTop: r1.top, ddTop: r2.top, sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth };
        }""")
        assert abs(pair["dtTop"] - pair["ddTop"]) <= 4, pair
        assert pair["sw"] <= pair["cw"] + 1, pair

        pg.goto(base_url + "/login", wait_until="domcontentloaded")
        assert pg.locator("a.topbar-link").count() == 0
        assert pg.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")

        pg.goto(base_url + "/predict/claim/missing-f1-check", wait_until="domcontentloaded")
        link = pg.locator("a.topbar-link")
        assert link.count() == 1 and "#/forecast" in (link.get_attribute("href") or "")
        assert pg.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
    finally:
        ctx.close()


def test_stage22c_landmarks_topbar_pills_and_portfolio_ux(browser, base_url):
    # Stage 2.2C: single <header> landmark, compact <= 56px top bar on desktop, dynamic pills, inline reset confirm & CSV card.
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    try:
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
        # Override watchlists dynamically for this context to verify #top-pills hydration (UX-15)
        pg.route("**/api/v2/watchlists", lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "default_id": "default",
                "watchlists": [{"id": "default", "name": "Default", "revision": 1, "symbols": ["RELIANCE.NS", "TSLA", "GOOGL"]}],
            }),
        ))
        pg.goto(base_url + "/#/portfolio", wait_until="domcontentloaded")
        wait_js(pg, "document.querySelector('#view h1') && /Portfolio/.test(document.querySelector('#view h1').textContent)")
        wait_js(pg, "Array.from(document.querySelectorAll('#top-pills .pill')).some(b => b.dataset.sym === 'RELIANCE.NS')")

        metrics = pg.evaluate("""() => {
            const headers = Array.from(document.querySelectorAll('header'));
            const top = document.querySelector('header.top');
            const topRect = top ? top.getBoundingClientRect() : { height: 999 };
            const signOutBtns = Array.from(document.querySelectorAll('.rail-footer .rft-auth:not([hidden]) button'));
            return {
                headerCount: headers.length,
                headerClass: headers[0] ? headers[0].className : '',
                topHeight: Math.round(topRect.height * 10) / 10,
                visibleSignOutButtons: signOutBtns.length,
                pills: Array.from(document.querySelectorAll('#top-pills .pill')).map(b => b.dataset.sym),
                sw: document.documentElement.scrollWidth,
                cw: document.documentElement.clientWidth,
            };
        }""")
        assert metrics["headerCount"] == 1 and "top" in metrics["headerClass"], metrics
        assert metrics["topHeight"] <= 56.5, metrics
        assert metrics["visibleSignOutButtons"] <= 1, metrics
        assert metrics["pills"][:3] == ["RELIANCE.NS", "TSLA", "GOOGL"], metrics
        assert metrics["sw"] <= metrics["cw"] + 1, metrics

        # Inline reset confirmation (no blocking window.confirm) + dedicated CSV export panel (UX-14)
        assert "Trade log & audit exports" in pg.inner_text("#view")
        pg.click("button:has-text('Reset paper portfolio')")
        wait_js(pg, "Boolean(document.querySelector('#paper-reset-confirm button'))")
        assert "Confirm reset" in pg.inner_text("#paper-reset-confirm")
        pg.click("#paper-reset-confirm button:has-text('Cancel')")
        wait_js(pg, "!document.querySelector('#paper-reset-confirm button')")

        # Research Workspace context strip still owns #rw-sym and has only 1 <header>
        pg.goto(base_url + "/#/workspace", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('rw-sym'))")
        assert pg.evaluate("document.querySelectorAll('header').length") == 1
    finally:
        ctx.close()


def test_stage22d_screener_alerts_backtest_settings_ai_and_health_ergonomics(browser, base_url):
    # Stage 2.2D E2E contracts: Screener sticky CTA + collapsible filter groups, Alerts wide grid + S.symbol prefill,
    # Backtest 3 fieldsets, Settings unclipped file picker, AI single replaceable status slot, Health top Refresh button.
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    try:
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
        pg.route("**/api/v2/forecast/result*", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"symbol": "AAPL", "evaluation": {"period": {"start": "2025-11-01", "end": "2026-11-20"}}}),
        ))
        pg.route("**/api/v2/ai/status", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"providers": [{"id": "openai", "label": "OpenAI", "model": "gpt-4o-mini", "model_env": "OPENAI_MODEL", "state": "untested"}]}),
        ))
        pg.route("**/api/v2/ai/test", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"ok": True, "latency_ms": 25, "available_models": ["gpt-4o-mini"]}),
        ))
        pg.route("**/api/v2/meta", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"trading": {"live_trading_enabled_in_env": False, "live_orders_via_this_api": False}, "forecasting": {"enabled": True}, "features": {"ai_configured_count": 1}}),
        ))
        pg.goto(base_url + "/static/theme-init.js", wait_until="domcontentloaded")
        pg.evaluate("""() => {
            localStorage.setItem('ws.symbol', JSON.stringify('AAPL'));
            sessionStorage.setItem('ws.fkey', JSON.stringify({symbol: 'AAPL', key: 'fake-22d'}));
        }""")

        # 1. Alerts pre-fills S.symbol and renders wide Trigger select without cramped 190px clipping (UX-08)
        pg.goto(base_url + "/#/alerts", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('al-freq'))")
        al = pg.evaluate("""() => ({
            sym: document.getElementById('al-sym').value,
            freqW: document.getElementById('al-freq').getBoundingClientRect().width,
            hasWide: document.getElementById('al-freq').closest('.al-fld-wide') !== null,
        })""")
        assert al["sym"] == "AAPL" and al["hasWide"] and al["freqW"] >= 260, al

        # 2. Screener CTA bar sits above the 900px fold + 5 collapsible filter groups (UX-10)
        pg.goto(base_url + "/#/screener", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.querySelector('.scr-cta-bar button.pri'))")
        scr = pg.evaluate("""() => {
            const br = document.querySelector('.scr-cta-bar button.pri').getBoundingClientRect();
            const grps = Array.from(document.querySelectorAll('details.scr-grp'));
            return { top: br.top, bottom: br.bottom, grps: grps.length, openGrps: grps.filter(g => g.open).length };
        }""")
        assert scr["top"] >= 0 and scr["bottom"] <= 900 and scr["grps"] == 5 and scr["openGrps"] == 2, scr

        # 3. Backtest groups 9 parameters into 3 semantic fieldsets (UX-13)
        pg.goto(base_url + "/#/backtest", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.querySelector('.bt-grid'))")
        assert pg.locator(".bt-grid fieldset.scr-grp").count() == 3

        # 4. Settings wide file input & metadata banner (UX-13)
        pg.goto(base_url + "/#/settings", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('ws-restore-meta'))")
        assert pg.evaluate("document.getElementById('ws-restore-file').getBoundingClientRect().width") >= 300

        # 5. AI Research uses single replaceable status slot (UX-09/2.2D)
        pg.goto(base_url + "/#/ai", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.querySelector(\"button\")) && /Test connection/.test(document.body.innerText)")
        pg.click("button:has-text('Test connection')")
        wait_js(pg, "document.querySelectorAll('#ai-test-status .note').length === 1")
        pg.click("button:has-text('Test connection')")
        wait_js(pg, "document.querySelectorAll('#ai-test-status .note').length === 1")

        # 6. Health Refresh sits cleanly in header beside h1
        pg.goto(base_url + "/#/health", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.querySelector('.page-head button'))")
        hd = pg.evaluate("() => ({ h1: document.querySelector('.page-head h1').getBoundingClientRect().top, btn: document.querySelector('.page-head button').getBoundingClientRect().top })")
        assert abs(hd["h1"] - hd["btn"]) <= 20, hd
    finally:
        ctx.close()



def test_native_browser_form_posts_login_and_classic_predict_work(browser, base_url, monkeypatch):
    # F-BE-01: real Chromium HTML <form method="POST"> submissions (/login and #/forecast -> /predict)
    # must send same-origin Origin (never 'null') and succeed while invalid CSRF tokens still return 403.
    from werkzeug.security import generate_password_hash
    import config
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "operator")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash("StrongPass!123"))
    monkeypatch.setattr(config, "LSTM_EPOCHS", 1)

    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    try:
        pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())

        # 1. Native /login POST in real Chromium
        pg.goto(base_url + "/login", wait_until="domcontentloaded")
        pg.fill("#username", "operator")
        pg.fill("#password", "StrongPass!123")
        seen = {}
        def _on_req(req):
            if req.method == "POST" and ("/login" in req.url or "/predict" in req.url):
                seen[req.url.split("?")[0].rsplit("/", 1)[-1]] = req.headers.get("origin")
        def _on_resp(resp):
            if resp.request.method == "POST" and ("/login" in resp.url or "/predict" in resp.url):
                seen[resp.url.split("?")[0].rsplit("/", 1)[-1] + "_status"] = resp.status
        pg.on("request", _on_req)
        pg.on("response", _on_resp)

        pg.click("button[type='submit']")
        pg.wait_for_url(base_url + "/", timeout=15000)
        wait_js(pg, "document.querySelector('header.top') !== null")
        assert seen.get("login_status") in (200, 302), seen
        assert seen.get("login") == base_url, seen

        # 2. Native Classic full-report /predict POST from #/forecast in real Chromium -> /results
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "document.getElementById('api-state').textContent !== 'Checking API…'")
        pg.fill("#sym", "AAPL")
        pg.click("#symform button[type='submit']")
        wait_js(pg, "document.querySelector('#quote .px') !== null")
        pg.locator("#view details:has-text('Classic full report')").click()
        wait_js(pg, '''document.querySelector("#view form[action='/predict'] button") !== null''')
        pg.fill("#view form[action='/predict'] input[name='epochs']", "1")
        pg.click("#view form[action='/predict'] button[type='submit']")
        pg.wait_for_url("**/results", timeout=60000)
        pg.wait_for_load_state("domcontentloaded")
        assert seen.get("predict") == base_url, seen
        assert seen.get("predict_status") in (200, 202), seen
        assert pg.locator(".tw").count() >= 1
        assert pg.locator("a[href*='#/forecast']").count() >= 1

        # 3. Negative check: tampered CSRF token on classic /predict in Chromium must still be rejected (403)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "document.querySelector('#view details') !== null")
        pg.locator("#view details:has-text('Classic full report')").click()
        wait_js(pg, '''document.querySelector("#view form[action='/predict'] input[name='csrf_token']") !== null''')
        pg.evaluate('''document.querySelector("#view form[action='/predict'] input[name='csrf_token']").value = "tampered-token"''')
        with pg.expect_response(lambda r: r.url.endswith("/predict") and r.request.method == "POST") as resp_info:
            pg.click("#view form[action='/predict'] button[type='submit']")
        assert resp_info.value.status == 403
    finally:
        ctx.close()
