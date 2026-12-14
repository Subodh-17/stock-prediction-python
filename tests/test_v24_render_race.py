"""V24 T1 (V24-N1): Deterministic regression tests for saved-forecast restore races across views & forecast runs.

Covers:
  - H: Saved forecast restore completes while user is on Alerts -> zero form wipe; Backtest -> redraws.
  - T1-A: Saved forecast restore completes on #/ai -> Generate Commentary enables (omission fix); 404 preserves disabled.
  - A..F: Ordered, in-flight, mid-poll, 404-while-running, out-of-order restores, and late stale restores vs VIEWS.forecast run().
  - G: Navigating Forecast -> AI -> Alerts during restore keeps Alerts intact and updates AI & Forecast immediately.

Uses deterministic in-page fetch promise gates (window.__pending) with zero timing sleeps or Playwright route deadlocks.
"""
import json
import os

import pytest

if os.environ.get("STOCK_E2E", "1") == "0":
    pytest.skip("STOCK_E2E=0", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from tests.test_s3_e2e_workstation import base_url, browser, wait_js  # noqa: E402,F401  (fixtures used by name)

META_ENABLED = {
    "trading": {"live_trading_enabled_in_env": False, "live_orders_via_this_api": False},
    "forecasting": {"enabled": True},
    "features": {"ai_configured_count": 1},
}

AI_CONFIGURED = {
    "providers": [{
        "id": "openai",
        "label": "OpenAI",
        "model": "gpt-4o-mini",
        "model_env": "OPENAI_MODEL",
        "state": "untested",
    }]
}

NET_GATE_SCRIPT = """
(() => {
  const origFetch = window.fetch.bind(window);
  window.__gateRules = window.__gateRules || [];
  window.__pending = window.__pending || [];
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const rule = window.__gateRules.find(r => url.includes(r.substr) && r.remaining !== 0);
    if (rule) {
      if (typeof rule.remaining === 'number') rule.remaining -= 1;
      return new Promise((resolve, reject) => {
        window.__pending.push({
          tag: rule.tag || rule.substr,
          url,
          resolveStatus: (status, body) => resolve(new Response(JSON.stringify(body), {
            status,
            headers: { 'Content-Type': 'application/json' },
          })),
          rejectErr: (msg) => reject(new Error(msg || 'network error')),
        });
      });
    }
    return origFetch(input, init);
  };
  window.__releaseTag = (tag, status, body) => {
    const idx = window.__pending.findIndex(p => p.tag === tag);
    if (idx < 0) return false;
    const [entry] = window.__pending.splice(idx, 1);
    entry.resolveStatus(status, body);
    return true;
  };
  window.__pendingCount = (tag) => window.__pending.filter(p => !tag || p.tag === tag).length;
})();
"""

WATCH_ALERTS_FORM = """
window.addEventListener('DOMContentLoaded', () => {
  window.__n1 = { seen: false, lost: 0 };
  new MutationObserver(() => {
    const el = document.getElementById('al-sym');
    if (el) window.__n1.seen = true;
    else if (window.__n1.seen) { window.__n1.lost++; window.__n1.seen = false; }
  }).observe(document.documentElement, { childList: true, subtree: true });
});
"""


def _fc_payload(price=210.50, period_start="2025-11-01", period_end="2026-11-20", disclaimer="Synthetic T1 test"):
    return {
        "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "NASDAQ", "currency": "USD"},
        "as_of_bar": period_end,
        "horizon": "next trading day",
        "data_provider": "yahoo",
        "last_close": 200.0,
        "final_price": price,
        "pct_change": round((price / 200.0 - 1.0) * 100.0, 2),
        "target": {"lstm": "return", "currency": "USD", "adjustment": "adjusted"},
        "weights_used": {"linear_regression": 0.5, "lstm": 0.5, "ai": 0.0},
        "components": {"linear_regression": price - 1.0, "lstm": price + 1.0},
        "interval": {"status": "unavailable", "message": "test fixture"},
        "heuristic_confidence_legacy": {"label": "low", "note": "test"},
        "training": {
            "data_first_bar": "2024-01-02",
            "data_last_bar": period_end,
            "train_rows": 150,
            "test_rows": 50,
            "lookback": 30,
            "train_test_split": 0.8,
            "seed": 42,
            "lstm_source": "test",
            "epochs": 1,
            "lstm_training_data_ends": "2025-10-31",
            "first_evaluated_date": period_start,
        },
        "timings_ms": {"total": 42},
        "generated_ts": "2026-11-20T21:00:00Z",
        "evaluation_summary": f"Eval {period_start} to {period_end}",
        "disclaimer": disclaimer,
        "evaluation": {
            "period": {"start": period_start, "end": period_end},
            "series": [
                {"date": "2026-11-19", "actual": 199.0},
                {"date": period_end, "actual": 200.0},
            ],
        },
    }


def _new_page(browser, base_url, gate_rules=None, extra_script=None):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    pg.console_errors = []
    pg.on("console", lambda m: pg.console_errors.append(m.text) if m.type == "error" else None)
    pg.on("pageerror", lambda e: pg.console_errors.append(f"pageerror: {e}"))
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base_url) else r.abort())
    pg.route("**/api/v2/meta", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(META_ENABLED)))
    pg.route("**/api/v2/ai/status", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(AI_CONFIGURED)))
    init_rules = json.dumps(gate_rules or [])
    pg.add_init_script(script=f"window.__gateRules = {init_rules};\n{NET_GATE_SCRIPT}")
    if extra_script:
        pg.add_init_script(script=extra_script)
    return ctx, pg


def _seed_storage(pg, base_url, fkey=None):
    pg.goto(base_url + "/static/theme-init.js", wait_until="domcontentloaded")
    pg.evaluate(
        """(fk) => {
            localStorage.clear();
            sessionStorage.clear();
            localStorage.setItem('ws.symbol', JSON.stringify('AAPL'));
            if (fk) sessionStorage.setItem('ws.fkey', JSON.stringify({ symbol: 'AAPL', key: fk }));
        }""",
        fkey,
    )


def _release(pg, tag, status, body):
    ok = pg.evaluate("([t, s, b]) => window.__releaseTag(t, s, b)", [tag, status, body])
    assert ok, f"Expected gated fetch for tag={tag!r} to be pending"


# --------------------------------------------------------------------------- H: Alerts intact & Backtest redraws
def test_restored_forecast_does_not_redraw_the_alerts_form(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=fake-n1", "tag": "restore-alerts", "remaining": 1}],
        extra_script=WATCH_ALERTS_FORM,
    )
    try:
        _seed_storage(pg, base_url, "fake-n1")
        pg.goto(base_url + "/#/alerts", wait_until="domcontentloaded")
        wait_js(pg, "document.getElementById('al-freq') && window.__pendingCount('restore-alerts') === 1", what="Alerts form + pending restore")
        pg.fill("#al-sym", "MSFT_TYPED")
        _release(pg, "restore-alerts", 200, _fc_payload())
        wait_js(pg, "window.__pendingCount('restore-alerts') === 0", what="restore settled")
        assert pg.evaluate("window.__n1") == {"seen": True, "lost": 0}
        assert pg.input_value("#al-sym") == "MSFT_TYPED"
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_restored_forecast_still_redraws_a_view_that_uses_it(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=fake-bt", "tag": "restore-bt", "remaining": 1}],
    )
    try:
        _seed_storage(pg, base_url, "fake-bt")
        pg.goto(base_url + "/#/backtest", wait_until="domcontentloaded")
        wait_js(pg, "window.__pendingCount('restore-bt') === 1", what="pending backtest restore")
        _release(pg, "restore-bt", 200, _fc_payload(period_start="2025-11-01"))
        wait_js(pg, "[...document.querySelectorAll('input')].some(i => i.value === '2025-11-01')", what="Backtest redrawn")
        assert pg.console_errors == []
    finally:
        ctx.close()


# --------------------------------------------------------------------------- T1-A: #/ai enablement & 404 preservation
def test_t1a_ai_view_enables_after_saved_forecast_restored_and_preserves_disabled_on_404(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=ai-key", "tag": "restore-ai", "remaining": 1}],
        extra_script=WATCH_ALERTS_FORM,
    )
    try:
        _seed_storage(pg, base_url, "ai-key")
        pg.goto(base_url + "/#/ai", wait_until="domcontentloaded")
        wait_js(
            pg,
            "document.getElementById('gen') && window.__pendingCount('restore-ai') === 1",
            what="AI view drawn before restore resolves",
        )
        assert pg.is_disabled("#gen"), "Expected #gen initially disabled before restore completes"
        assert "Run a forecast first." in pg.locator("main").inner_text()

        _release(pg, "restore-ai", 200, _fc_payload(price=244.00))
        wait_js(pg, "document.getElementById('gen') && !document.getElementById('gen').disabled", what="AI Generate Commentary enabled after restore")
        assert "Run a forecast first." not in pg.locator("main").inner_text()

        # Navigate to Alerts and confirm clean form draw without spurious redraw
        pg.goto(base_url + "/#/alerts", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('al-freq'))", what="Alerts drawn")
        pg.fill("#al-sym", "AI_KEEP")
        assert pg.evaluate("window.__n1") == {"seen": True, "lost": 0}
        assert pg.input_value("#al-sym") == "AI_KEEP"
        assert pg.console_errors == []
    finally:
        ctx.close()

    # Verify 404 stale forecast preserves disabled state cleanly on #/ai without removing valid UX fallback
    ctx2, pg2 = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=stale-ai-key", "tag": "restore-ai-404", "remaining": 1}],
    )
    try:
        _seed_storage(pg2, base_url, "stale-ai-key")
        pg2.goto(base_url + "/#/ai", wait_until="domcontentloaded")
        wait_js(pg2, "document.getElementById('gen') && window.__pendingCount('restore-ai-404') === 1")
        _release(pg2, "restore-ai-404", 404, {"error": "not_found"})
        wait_js(pg2, "sessionStorage.getItem('ws.fkey') === null", what="stale ws.fkey cleared on 404")
        assert pg2.is_disabled("#gen")
        assert "Run a forecast first." in pg2.locator("main").inner_text()
        assert pg2.console_errors == []
    finally:
        ctx2.close()


# --------------------------------------------------------------------------- Scenarios A, B, C: Sequential vs In-Flight vs Mid-Poll
def test_t1b_restore_before_run_and_inflight_during_run_polling(browser, base_url):
    # Scenario A: Saved forecast restore finishes BEFORE a new run starts
    ctx_a, pg_a = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=old-a", "tag": "restore-a", "remaining": 1}],
    )
    try:
        pg_a.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-a"})))
        pg_a.route("**/api/v2/jobs/job-a", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-a", "status": "done", "result_key": "new-a"})))
        pg_a.route("**/api/v2/forecast/result?key=new-a", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=275.00, period_start="2026-01-01"))))

        _seed_storage(pg_a, base_url, "old-a")
        pg_a.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg_a, "window.__pendingCount('restore-a') === 1")
        _release(pg_a, "restore-a", 200, _fc_payload(price=188.00, period_start="2025-01-01"))
        wait_js(pg_a, "document.querySelector('main').innerText.includes('188.00')", what="old restore rendered")

        pg_a.click("#run")
        wait_js(pg_a, "document.querySelector('main').innerText.includes('275.00')", what="new run A rendered")
        assert json.loads(pg_a.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-a"
        assert pg_a.console_errors == []
    finally:
        ctx_a.close()

    # Scenarios B & C: Restore is still in flight when run() starts AND resolves DURING run()'s polling phase
    ctx_c, pg_c = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/forecast/result?key=old-c", "tag": "restore-c", "remaining": 1},
            {"substr": "/api/v2/jobs/job-c", "tag": "poll-c-1", "remaining": 1},
            {"substr": "/api/v2/jobs/job-c", "tag": "poll-c-2", "remaining": 1},
        ],
    )
    try:
        pg_c.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-c"})))
        pg_c.route("**/api/v2/jobs/job-c", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-c", "status": "done", "result_key": "new-c"})))
        pg_c.route("**/api/v2/forecast/result?key=new-c", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=299.25, period_start="2026-03-01"))))

        _seed_storage(pg_c, base_url, "old-c")
        pg_c.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg_c, "window.__pendingCount('restore-c') === 1", what="old restore in flight")

        # Start new run while restore-c is in flight; pause on first poll to confirm polling phase entered
        pg_c.click("#run")
        wait_js(pg_c, "window.__pendingCount('poll-c-1') === 1", what="first poll queued")
        _release(pg_c, "poll-c-1", 200, {"id": "job-c", "status": "running", "stage": "training LSTM"})
        wait_js(pg_c, "document.querySelector('main').innerText.includes('running: training LSTM')", what="polling status visible")

        # Now release stale restore-c right inside the polling phase!
        _release(pg_c, "restore-c", 200, _fc_payload(price=111.11, period_start="2021-01-01"))
        wait_js(pg_c, "window.__pendingCount('poll-c-2') === 1", what="poll #2 reached without detaching status")
        # Confirm status remained connected & old price never wiped polling UI
        main_txt = pg_c.locator("main").inner_text()
        assert "running: training LSTM" in main_txt
        assert "111.11" not in main_txt

        _release(pg_c, "poll-c-2", 200, {"id": "job-c", "status": "done", "result_key": "new-c"})
        wait_js(pg_c, "document.querySelector('main').innerText.includes('299.25')", what="new run completed after mid-poll stale restore")
        assert "111.11" not in pg_c.locator("main").inner_text()
        assert json.loads(pg_c.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-c"
        assert pg_c.console_errors == []
    finally:
        ctx_c.close()


# --------------------------------------------------------------------------- Scenario D: Stale restore returns 404 during/after run()
def test_t1b_stale_restore_404_after_run_starts_cannot_clear_ws_fkey_or_detach_poll(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/forecast/result?key=old-d", "tag": "restore-d", "remaining": 1},
            {"substr": "/api/v2/jobs/job-d", "tag": "poll-d-1", "remaining": 1},
            {"substr": "/api/v2/jobs/job-d", "tag": "poll-d-2", "remaining": 1},
        ],
    )
    try:
        pg.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-d"})))
        pg.route("**/api/v2/jobs/job-d", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-d", "status": "done", "result_key": "new-d"})))
        pg.route("**/api/v2/forecast/result?key=new-d", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=315.40, period_start="2026-04-01"))))

        _seed_storage(pg, base_url, "old-d")
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "window.__pendingCount('restore-d') === 1")

        pg.click("#run")
        wait_js(pg, "window.__pendingCount('poll-d-1') === 1")
        _release(pg, "poll-d-1", 200, {"id": "job-d", "status": "running", "stage": "fitting LR"})
        wait_js(pg, "document.querySelector('main').innerText.includes('fitting LR')")

        # Stale restore returns 404 after new run started
        _release(pg, "restore-d", 404, {"error": "not_found"})
        wait_js(pg, "window.__pendingCount('poll-d-2') === 1", what="poll #2 still alive after stale 404")
        assert "no longer held by the server" not in pg.locator("main").inner_text()

        _release(pg, "poll-d-2", 200, {"id": "job-d", "status": "done", "result_key": "new-d"})
        wait_js(pg, "document.querySelector('main').innerText.includes('315.40')")
        assert "no longer held by the server" not in pg.locator("main").inner_text()
        assert json.loads(pg.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-d"
        assert pg.console_errors == []
    finally:
        ctx.close()


# --------------------------------------------------------------------------- Scenario F: Stale restore resolves AFTER new run completes
def test_t1b_stale_restore_resolving_after_run_completes_is_ignored(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=old-f", "tag": "restore-f", "remaining": 1}],
    )
    try:
        pg.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-f"})))
        pg.route("**/api/v2/jobs/job-f", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-f", "status": "done", "result_key": "new-f"})))
        pg.route("**/api/v2/forecast/result?key=new-f", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=333.00, period_start="2026-05-01"))))

        _seed_storage(pg, base_url, "old-f")
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "window.__pendingCount('restore-f') === 1")

        # Complete the new run cleanly BEFORE old-f ever resolves
        pg.click("#run")
        wait_js(pg, "document.querySelector('main').innerText.includes('333.00')", what="new run completed first")
        assert json.loads(pg.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-f"

        # Now late stale restore resolves with 200
        _release(pg, "restore-f", 200, _fc_payload(price=101.00, period_start="2019-01-01"))
        # Flush promise microtasks + macrotask turn to verify DOM & state stayed immune
        pg.evaluate("() => new Promise(r => setTimeout(r, 0))")
        assert "333.00" in pg.locator("main").inner_text()
        assert "101.00" not in pg.locator("main").inner_text()
        assert json.loads(pg.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-f"
        assert pg.console_errors == []
    finally:
        ctx.close()


# --------------------------------------------------------------------------- Scenario E: Two restores resolve out of order
def test_t1b_two_restores_resolving_out_of_order_keep_latest(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/forecast/result?key=key-1", "tag": "restore-1", "remaining": 1},
            {"substr": "/api/v2/forecast/result?key=key-2", "tag": "restore-2", "remaining": 1},
        ],
    )
    try:
        auth_state = {"authenticated": True}
        pg.route("**/api/v2/auth/status", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"auth_enabled": True, "authenticated": auth_state["authenticated"], "user": "admin" if auth_state["authenticated"] else None, "csrf_token": "tok"}),
        ))

        def handle_logout(r):
            auth_state["authenticated"] = False
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

        def handle_login(r):
            auth_state["authenticated"] = True
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "user": "admin", "csrf_token": "tok2"}))

        pg.route("**/api/v2/auth/logout", handle_logout)
        pg.route("**/api/v2/auth/login", handle_login)

        _seed_storage(pg, base_url, "key-1")
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "window.__pendingCount('restore-1') === 1", what="first restore in flight")

        # Sign out (increments _forecastRestoreSeq), seed newer key-2, sign back in -> triggers second restore!
        pg.click("#rft-auth-box button:has-text('Sign Out')")
        wait_js(pg, "Boolean(document.getElementById('auth-modal'))", what="auth modal shown")
        pg.evaluate("sessionStorage.setItem('ws.fkey', JSON.stringify({ symbol: 'AAPL', key: 'key-2' }))")
        pg.fill("#auth-p", "secret")
        pg.click("#auth-modal button[type='submit']")
        wait_js(pg, "window.__pendingCount('restore-2') === 1", what="second restore in flight while first still pending")

        # Resolve #2 FIRST, then resolve stale #1 SECOND
        _release(pg, "restore-2", 200, _fc_payload(price=255.00, period_start="2026-06-01"))
        wait_js(pg, "document.querySelector('main').innerText.includes('255.00')", what="second restore rendered")
        _release(pg, "restore-1", 200, _fc_payload(price=123.00, period_start="2018-01-01"))
        pg.evaluate("() => new Promise(r => setTimeout(r, 0))")

        assert "255.00" in pg.locator("main").inner_text()
        assert "123.00" not in pg.locator("main").inner_text()
        assert json.loads(pg.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "key-2"
        assert pg.console_errors == []
    finally:
        ctx.close()


# --------------------------------------------------------------------------- Scenario G: Navigate Forecast <-> AI <-> Alerts during restoration
def test_t1_navigate_between_forecast_ai_and_alerts_during_restoration(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/forecast/result?key=nav-key", "tag": "restore-nav", "remaining": 1}],
        extra_script=WATCH_ALERTS_FORM,
    )
    try:
        _seed_storage(pg, base_url, "nav-key")
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "window.__pendingCount('restore-nav') === 1", what="restore in flight on forecast")

        # Navigate Forecast -> AI -> Alerts while restore-nav is in flight
        pg.click('.rail nav a[href="#/ai"]')
        wait_js(pg, "document.getElementById('gen') && document.getElementById('gen').disabled", what="AI initially disabled")
        pg.click('.rail nav a[href="#/alerts"]')
        wait_js(pg, "Boolean(document.getElementById('al-freq'))", what="Alerts rendered")
        pg.fill("#al-sym", "NAV_KEEP")

        # Resolve restore while user is on unrelated Alerts view
        _release(pg, "restore-nav", 200, _fc_payload(price=288.80, period_start="2026-07-01"))
        wait_js(pg, "window.__pendingCount('restore-nav') === 0")
        assert pg.evaluate("window.__n1") == {"seen": True, "lost": 0}
        assert pg.input_value("#al-sym") == "NAV_KEEP"

        # Navigate to AI -> Commentary immediately enabled
        pg.click('.rail nav a[href="#/ai"]')
        wait_js(pg, "document.getElementById('gen') && !document.getElementById('gen').disabled", what="AI enabled on nav")

        # Navigate to Forecast -> restored forecast rendered
        pg.click('.rail nav a[href="#/forecast"]')
        wait_js(pg, "document.querySelector('main').innerText.includes('288.80')", what="Forecast rendered on nav")
        assert pg.console_errors == []
    finally:
        ctx.close()


# --------------------------------------------------------------------------- Off-view run() completion & stale finally isolation
def test_t1b_offview_run_completion_updates_ai_without_redrawing_alerts(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/forecast/result?key=new-off-ai", "tag": "res-off-ai", "remaining": 1},
            {"substr": "/api/v2/forecast/result?key=new-off-al", "tag": "res-off-al", "remaining": 1},
        ],
        extra_script=WATCH_ALERTS_FORM,
    )
    try:
        call_n = {"n": 0}

        def handle_post(r):
            call_n["n"] += 1
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": f"job-off-{call_n['n']}"}))

        pg.route("**/api/v2/forecast", handle_post)
        pg.route("**/api/v2/jobs/job-off-1", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-off-1", "status": "done", "result_key": "new-off-ai"})))
        pg.route("**/api/v2/jobs/job-off-2", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-off-2", "status": "done", "result_key": "new-off-al"})))

        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run'))", what="Forecast view loaded")

        # Run #1: leave Forecast for AI while final /forecast/result is in flight -> AI must enable!
        pg.click("#run")
        wait_js(pg, "window.__pendingCount('res-off-ai') === 1", what="result fetch #1 in flight")
        pg.click('.rail nav a[href="#/ai"]')
        wait_js(pg, "document.getElementById('gen') && document.getElementById('gen').disabled", what="AI initially disabled")
        _release(pg, "res-off-ai", 200, _fc_payload(price=340.00, period_start="2026-08-01"))
        wait_js(pg, "document.getElementById('gen') && !document.getElementById('gen').disabled", what="AI enabled after off-view run completion")
        assert json.loads(pg.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-off-ai"

        # Run #2: leave Forecast for Alerts while final /forecast/result is in flight -> Alerts form must NOT redraw!
        pg.click('.rail nav a[href="#/forecast"]')
        wait_js(pg, "document.querySelector('main').innerText.includes('340.00')", what="run #1 rendered on Forecast")
        pg.click("#run")
        wait_js(pg, "window.__pendingCount('res-off-al') === 1", what="result fetch #2 in flight")
        pg.click('.rail nav a[href="#/alerts"]')
        wait_js(pg, "Boolean(document.getElementById('al-freq'))", what="Alerts rendered")
        pg.fill("#al-sym", "OFFVIEW_KEEP")
        _release(pg, "res-off-al", 200, _fc_payload(price=355.00, period_start="2026-09-01"))
        wait_js(pg, "window.__pendingCount('res-off-al') === 0")
        pg.evaluate("() => new Promise(r => setTimeout(r, 0))")
        assert pg.evaluate("window.__n1") == {"seen": True, "lost": 0}
        assert pg.input_value("#al-sym") == "OFFVIEW_KEEP"
        assert json.loads(pg.evaluate("sessionStorage.getItem('ws.fkey')"))["key"] == "new-off-al"
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_t1b_stale_run_finally_does_not_corrupt_active_run_controls(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/forecast", "tag": "post-run-1", "remaining": 1},
            {"substr": "/api/v2/jobs/job-run-2", "tag": "poll-run-2", "remaining": 1},
        ],
    )
    try:
        pg.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-run-2"})))
        pg.route("**/api/v2/jobs/job-run-2", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-run-2", "status": "done", "result_key": "new-run-2"})))
        pg.route("**/api/v2/forecast/result?key=new-run-2", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=360.00, period_start="2026-10-01"))))

        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run'))")

        # Start run #1 (gated at POST /forecast), navigate Alerts -> Forecast, then start run #2 (gated mid-poll with #cancel enabled)
        pg.click("#run")
        wait_js(pg, "window.__pendingCount('post-run-1') === 1", what="run #1 POST gated")
        pg.click('.rail nav a[href="#/alerts"]')
        wait_js(pg, "Boolean(document.getElementById('al-freq'))")
        pg.click('.rail nav a[href="#/forecast"]')
        wait_js(pg, "Boolean(document.getElementById('run')) && !document.getElementById('run').disabled")

        pg.click("#run")
        wait_js(pg, "window.__pendingCount('poll-run-2') === 1", what="run #2 entered poll")
        assert pg.is_disabled("#run"), "run #2 should disable #run"
        assert not pg.is_disabled("#cancel"), "run #2 should enable #cancel"

        # Fail stale run #1 -> its finally block must NOT re-enable #run or disable #cancel on active run #2
        _release(pg, "post-run-1", 500, {"error": "stale_failure"})
        wait_js(pg, "window.__pendingCount('post-run-1') === 0")
        pg.evaluate("() => new Promise(r => setTimeout(r, 0))")
        assert pg.is_disabled("#run"), "stale run #1 finally must not re-enable #run during active run #2"
        assert not pg.is_disabled("#cancel"), "stale run #1 finally must not disable #cancel during active run #2"

        # Now let run #2 finish normally
        _release(pg, "poll-run-2", 200, {"id": "job-run-2", "status": "done", "result_key": "new-run-2"})
        wait_js(pg, "document.querySelector('main').innerText.includes('360.00')", what="run #2 rendered")
        assert not pg.is_disabled("#run")
        assert pg.is_disabled("#cancel")
        assert pg.console_errors == []
    finally:
        ctx.close()
