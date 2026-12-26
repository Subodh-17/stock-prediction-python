"""Phase 2 Playwright E2E UI contracts: active-job resume, lost-job 404 honesty, T9 telemetry, T20a currency UI, T8 render gen, and WCAG target sizing."""
import json
import os

import pytest

if os.environ.get("STOCK_E2E", "1") == "0":
    pytest.skip("STOCK_E2E=0", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from tests.test_s3_e2e_workstation import base_url, browser, wait_js  # noqa: E402,F401
from tests.test_v24_render_race import _fc_payload, _new_page, _release, _seed_storage  # noqa: E402


def test_active_forecast_job_resumes_polling_on_route_return_and_handles_cancel(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/jobs/job-res", "tag": "poll-1", "remaining": 1},
            {"substr": "/api/v2/jobs/job-res", "tag": "poll-2", "remaining": 1},
        ],
    )
    try:
        post_count = {"n": 0}

        def on_post(r):
            post_count["n"] += 1
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-res"}))

        pg.route("**/api/v2/forecast", on_post)
        pg.route("**/api/v2/jobs/job-res", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-res", "status": "done", "result_key": "key-res"})))
        pg.route("**/api/v2/forecast/result?key=key-res", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=291.00, period_start="2026-08-01"))))

        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run'))", what="Forecast mounted")

        pg.click("#run")
        wait_js(pg, "window.__pendingCount('poll-1') === 1", what="poll 1 entered")
        _release(pg, "poll-1", 200, {"id": "job-res", "status": "running", "stage": "training LSTM"})
        wait_js(pg, "window.__pendingCount('poll-2') === 1 && document.querySelector('main').innerText.includes('training LSTM')", what="running stage shown")

        # Navigate away while polling, then navigate BACK to #/forecast -> must auto-resume without duplicate POST
        pg.click('.rail nav a[href="#/alerts"]')
        wait_js(pg, "Boolean(document.getElementById('al-freq'))", what="Alerts loaded")
        pg.click('.rail nav a[href="#/forecast"]')
        wait_js(pg, "document.getElementById('run') && document.getElementById('run').disabled && !document.getElementById('cancel').disabled", what="resumed active job locks run and unlocks cancel")

        _release(pg, "poll-2", 200, {"id": "job-res", "status": "done", "result_key": "key-res"})
        wait_js(pg, "document.querySelector('main').innerText.includes('291.00')", what="resumed job completed and rendered result")
        assert post_count["n"] == 1
        assert not pg.is_disabled("#run")
        assert pg.is_disabled("#cancel")
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_lost_job_404_never_reports_success_and_allows_retry(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/jobs/job-lost", "tag": "poll-lost", "remaining": 1}],
    )
    try:
        pg.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-lost"})))
        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run'))")
        pg.click("#run")
        wait_js(pg, "window.__pendingCount('poll-lost') === 1")
        _release(pg, "poll-lost", 404, {"error": "not_found", "message": "Job was not found"})
        wait_js(pg, "document.querySelector('main').innerText.includes('Job was lost')", what="lost-job 404 error rendered")
        assert pg.evaluate("sessionStorage.getItem('ws.activeJob')") is None
        assert not pg.is_disabled("#run")
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_telemetry_never_reports_verified_for_stale_or_unavailable_quotes(browser, base_url):
    ctx, pg = _new_page(browser, base_url)
    try:
        pg.route("**/api/v2/quote*", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"symbol": "AAPL", "price": 195.0, "freshness": "stale", "is_stale": True, "provider": "yahoo", "quality_flags": []}),
        ))
        pg.route("**/api/v2/research/summary*", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"symbol": "AAPL", "fundamentals": {}, "news": []}),
        ))
        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/overview", wait_until="domcontentloaded")
        wait_js(pg, "document.querySelector('main').innerText.includes('stale (fallback/expired quote)')", what="stale telemetry honesty")
        assert "verified (no flags)" not in pg.locator("main").inner_text()
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_mixed_currency_portfolio_and_risk_ui_contracts(browser, base_url):
    ctx, pg = _new_page(browser, base_url)
    try:
        mixed_positions = [
            {"symbol": "AAPL", "currency": "USD", "quantity": 10, "avg_entry": 180.0, "price": 200.0, "market_value": 2000.0, "unrealized_pnl": 200.0, "quote_freshness": "delayed", "weight_pct": None, "vol_annualized_pct": 22.0, "max_drawdown_1y_pct": -12.0},
            {"symbol": "TCS.NS", "currency": "INR", "quantity": 10, "avg_entry": 3500.0, "price": 4000.0, "market_value": 40000.0, "unrealized_pnl": 5000.0, "quote_freshness": "delayed", "weight_pct": None, "vol_annualized_pct": 18.0, "max_drawdown_1y_pct": -9.0},
        ]
        reason = "Holdings are in more than one currency (INR, USD) and this workstation does not convert currencies, so they cannot be added up."
        pg.route("**/api/v2/portfolio", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({
            "kind": "PAPER (simulated)", "cash": 1000.0, "starting_cash_config": 100000.0,
            "positions": mixed_positions, "currency": None, "equity_estimate": None,
            "equity_available": False, "incomplete": False, "equity_reason": reason,
            "cash_currency_note": "Paper cash has no currency of its own.",
            "equity_note": reason, "trades_today": 0, "retrieved_ts": "2026-12-24T10:00:00Z",
            "live_account": {"connected_via_this_ui": False, "message": "Real broker balances not shown."},
        })))
        pg.route("**/api/v2/risk", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({
            "currency": None, "equity_estimate": None, "equity_available": False, "incomplete": False,
            "equity_reason": reason, "cash": 1000.0, "cash_weight_pct": None, "largest_position_pct": None,
            "positions": mixed_positions, "limits": {"max_position_pct_of_capital": 10.0},
            "trades_today": 0, "note": "Paper portfolio only.",
        })))

        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/portfolio", wait_until="domcontentloaded")
        wait_js(pg, "document.querySelector('main').innerText.includes('Equity total unavailable')", what="Portfolio mixed-currency banner")
        p_txt = pg.locator("main").inner_text()
        assert "USD" in p_txt and "INR" in p_txt

        pg.click('.rail nav a[href="#/risk"]')
        wait_js(pg, "document.querySelector('main').innerText.includes('Equity total unavailable')", what="Risk mixed-currency banner")
        r_txt = pg.locator("main").inner_text()
        assert "—%" not in r_txt
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_render_generation_guard_drops_stale_rejection_and_target_sizes_pass(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[{"substr": "/api/v2/risk", "tag": "slow-risk", "remaining": 1}],
    )
    try:
        pg.route("**/api/v2/quote*", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"symbol": "AAPL", "price": 212.45, "change": 1.85, "change_pct": 0.88, "currency": "USD", "freshness": "delayed", "provider": "fixture"}),
        ))
        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/overview", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('wl'))", what="Overview rendered")

        # Desktop WCAG target check on pills and top bar
        desk_metrics = pg.evaluate("""() => {
            const top = document.querySelector('.top');
            const pills = [...document.querySelectorAll('.pill')].map(el => Math.round(el.getBoundingClientRect().height));
            return { headerH: top ? Math.round(top.getBoundingClientRect().height) : 0, overflow: document.documentElement.scrollWidth > window.innerWidth, minPill: Math.min(...pills) };
        }""")
        assert desk_metrics["headerH"] <= 56
        assert desk_metrics["overflow"] is False
        assert desk_metrics["minPill"] >= 24

        # Start slow /risk fetch then rapidly navigate to Alerts -> reject /risk with 500 -> Alerts must remain intact
        pg.click('.rail nav a[href="#/risk"]')
        wait_js(pg, "window.__pendingCount('slow-risk') === 1")
        pg.click('.rail nav a[href="#/alerts"]')
        wait_js(pg, "Boolean(document.getElementById('al-freq'))")
        pg.fill("#al-sym", "GEN_KEEP")
        _release(pg, "slow-risk", 500, {"error": "boom", "message": "stale risk boom"})
        wait_js(pg, "window.__pendingCount('slow-risk') === 0")
        pg.evaluate("() => new Promise(r => setTimeout(r, 0))")
        assert pg.input_value("#al-sym") == "GEN_KEEP"
        assert "stale risk boom" not in pg.locator("main").inner_text()

        # Mobile 390x844 check (open mobile nav drawer + open mobile top-controls drawer + check visible pills & zero overflow)
        pg.set_viewport_size({"width": 390, "height": 844})
        pg.click("#nav-toggle")
        pg.click('.rail nav a[href="#/overview"]')
        wait_js(pg, "Boolean(document.getElementById('wl'))")
        pg.click("#top-ctl-btn")
        wait_js(pg, "[...document.querySelectorAll('.pill')].some(el => el.getBoundingClientRect().height > 0)", what="mobile pills visible")
        mob_metrics = pg.evaluate("""() => ({
            overflow: document.documentElement.scrollWidth > window.innerWidth,
            pills: [...document.querySelectorAll('.pill')]
                .map(el => Math.round(el.getBoundingClientRect().height))
                .filter(h => h > 0),
        })""")
        assert mob_metrics["overflow"] is False
        assert mob_metrics["pills"] and all(h >= 36 for h in mob_metrics["pills"]), mob_metrics
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_p2_transient_status_failure_preserves_active_job_and_recovers(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/jobs/job-blip", "tag": "poll-blip-1", "remaining": 1},
            {"substr": "/api/v2/jobs/job-blip", "tag": "poll-blip-2", "remaining": 1},
        ],
    )
    try:
        pg.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-blip"})))
        pg.route("**/api/v2/forecast/result?key=key-blip", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=295.00, period_start="2026-08-01"))))

        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run'))")
        pg.click("#run")

        wait_js(pg, "window.__pendingCount('poll-blip-1') === 1", what="first poll entered")
        _release(pg, "poll-blip-1", 502, {"error": "bad_gateway", "message": "temporary upstream"})

        # A single transient status-check error must NOT wipe ws.activeJob and must retry automatically.
        wait_js(pg, "window.__pendingCount('poll-blip-2') === 1", what="retried poll after 502")
        saved = pg.evaluate("JSON.parse(sessionStorage.getItem('ws.activeJob'))")
        assert saved and saved["id"] == "job-blip"

        _release(pg, "poll-blip-2", 200, {"id": "job-blip", "status": "done", "result_key": "key-blip"})
        wait_js(pg, "document.querySelector('main').innerText.includes('295.00')", what="recovered job completed")
        assert pg.evaluate("sessionStorage.getItem('ws.activeJob')") is None
        assert not pg.is_disabled("#run")
        assert pg.is_disabled("#cancel")
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_p2_stale_run_failure_does_not_clear_newer_active_job(browser, base_url):
    ctx, pg = _new_page(
        browser, base_url,
        gate_rules=[
            {"substr": "/api/v2/forecast", "tag": "post-stale-1", "remaining": 1},
            {"substr": "/api/v2/jobs/job-new-2", "tag": "poll-new-2", "remaining": 1},
        ],
    )
    try:
        pg.route("**/api/v2/forecast", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-new-2"})))
        pg.route("**/api/v2/jobs/job-new-2", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-new-2", "status": "done", "result_key": "key-new-2"})))
        pg.route("**/api/v2/forecast/result?key=key-new-2", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=312.00, period_start="2026-09-01"))))

        _seed_storage(pg, base_url)
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run'))")

        pg.click("#run")
        wait_js(pg, "window.__pendingCount('post-stale-1') === 1")
        pg.click('.rail nav a[href="#/alerts"]')
        wait_js(pg, "Boolean(document.getElementById('al-freq'))")
        pg.click('.rail nav a[href="#/forecast"]')
        wait_js(pg, "Boolean(document.getElementById('run')) && !document.getElementById('run').disabled")

        pg.click("#run")
        wait_js(pg, "window.__pendingCount('poll-new-2') === 1")
        _release(pg, "post-stale-1", 500, {"error": "stale_failure"})
        wait_js(pg, "window.__pendingCount('post-stale-1') === 0")
        pg.evaluate("() => new Promise(r => setTimeout(r, 0))")

        active = pg.evaluate("JSON.parse(sessionStorage.getItem('ws.activeJob'))")
        assert active and active["id"] == "job-new-2"
        assert pg.is_disabled("#run")
        assert not pg.is_disabled("#cancel")

        _release(pg, "poll-new-2", 200, {"id": "job-new-2", "status": "done", "result_key": "key-new-2"})
        wait_js(pg, "document.querySelector('main').innerText.includes('312.00')")
        assert pg.evaluate("sessionStorage.getItem('ws.activeJob')") is None
        assert not pg.is_disabled("#run")
        assert pg.console_errors == []
    finally:
        ctx.close()


def test_p2_resume_after_15m_claims_finished_job_and_reload_keeps_run_enabled(browser, base_url):
    ctx, pg = _new_page(browser, base_url)
    try:
        pg.route("**/api/v2/jobs/job-aged-done", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"id": "job-aged-done", "status": "done", "result_key": "key-aged-done"})))
        pg.route("**/api/v2/forecast/result?key=key-aged-done", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(_fc_payload(price=298.50, period_start="2026-08-15"))))
        pg.route("**/api/v2/forecast/result?key=old-fkey", lambda r: r.fulfill(status=404, content_type="application/json", body=json.dumps({"error": "not_found"})))

        _seed_storage(pg, base_url, fkey="old-fkey")
        # Active job older than 15 minutes must still be checked once and claimed if already finished.
        pg.evaluate("""() => {
            sessionStorage.setItem('ws.activeJob', JSON.stringify({
                id: 'job-aged-done',
                symbol: 'AAPL',
                t0: Date.now() - (20 * 60 * 1000),
            }));
        }""")
        pg.goto(base_url + "/#/forecast", wait_until="domcontentloaded")
        wait_js(pg, "document.querySelector('main').innerText.includes('298.50')", what="finished >15m job claimed on reload")
        assert pg.evaluate("sessionStorage.getItem('ws.activeJob')") is None
        assert not pg.is_disabled("#run")
        assert pg.is_disabled("#cancel")

        # Reload with an active job that fails persistently (502 x 4) AND a stale ws.fkey -> #run must NOT stay permanently disabled
        pg.route("**/api/v2/jobs/job-persistent-err", lambda r: r.fulfill(status=502, content_type="application/json", body=json.dumps({"error": "upstream", "message": "down"})))
        pg.evaluate("""() => {
            sessionStorage.setItem('ws.fkey', JSON.stringify({ symbol: 'AAPL', key: 'old-fkey' }));
            sessionStorage.setItem('ws.activeJob', JSON.stringify({ id: 'job-persistent-err', symbol: 'AAPL', t0: Date.now() }));
        }""")
        pg.reload(wait_until="domcontentloaded")
        wait_js(pg, "Boolean(document.getElementById('run')) && !document.getElementById('run').disabled", what="run button re-enabled after persistent failure on reload")
        assert pg.evaluate("JSON.parse(sessionStorage.getItem('ws.activeJob')).id") == "job-persistent-err"
        unexpected_errors = [e for e in pg.console_errors if "502 (Bad Gateway)" not in e]
        assert unexpected_errors == []
    finally:
        ctx.close()
