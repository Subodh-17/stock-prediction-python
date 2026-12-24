"""V25 browser tests: forecast recovery after a failed request, dashboard panels, and Cosmic Market Insights."""
import json
import os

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
def test_cosmic_page_works_without_birth_details_then_saves_and_deletes_them(page):
    import config
    from cosmic import DISCLAIMER
    pg, orders = page, []
    pg.on("request", lambda r: orders.append(r.url) if r.method != "GET" and "/cosmic/" not in r.url else None)
    pg.goto(pg.base + "/#/overview")
    pg.keyboard.press("g"), pg.keyboard.press("c")
    pg.wait_for_selector(".cz-wheel")
    assert pg.is_visible("#cz-disclaimer") and pg.inner_text("#cz-disclaimer") == DISCLAIMER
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
def test_cosmic_page_never_scrolls_sideways_and_keeps_fields_inside(page, width):
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(page.base + "/#/cosmic")
    page.wait_for_selector(".cz-wheel"), page.wait_for_selector("#cz-lon")
    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    assert page.evaluate("[...document.querySelectorAll('.cz-form input,.cz-form select')].every(e => e.getBoundingClientRect().right <= e.closest('.bd').getBoundingClientRect().right)")


def test_cosmic_page_keeps_the_disclaimer_when_the_server_fails(page):
    page.route("**/api/v2/cosmic*", _json(503, {"error": "ephemeris_unavailable", "message": "Planet positions are unavailable."}))
    page.goto(page.base + "/#/cosmic")
    _main_has(page, "Planet positions are unavailable.", "the failure is explained")
    assert page.is_visible("#cz-disclaimer") and page.locator(".cz-wheel").count() == 0
