"""Milestone S-2b: the workstation must not display states it has not checked.

Root causes pinned here (observed in a real browser before the fix):
  * The header always read "SYSTEM OPERATIONAL" and "PAPER TRADING ONLY": fixed strings in the HTML,
    shown even when the API was unreachable.
  * setSymbol() renders the overview before loadQuote() resolves, and the quote's arrival only refreshed
    the header strip. The overview kept a "no instrument selected" hero with Load buttons next to the
    loaded instrument's chart (contradictory state, plus three redundant instrument pickers).
  * The header provenance was one long run-on line of five timestamps.
  * A forecast restored after a reload was dropped silently when the server no longer held it (404 after a
    restart): the user's result disappeared without explanation.
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PAGES = [ROOT / "public" / "index.html", ROOT / "webapp" / "templates" / "workstation.html"]
JS = (ROOT / "public" / "static" / "ws.js").read_text(encoding="utf-8")


def _fn(name: str) -> str:
    """Source of a top-level `function name(...) {...}` (brace-matched)."""
    m = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", JS)
    assert m, f"function {name} not found"
    i = JS.index("{", m.end()); depth = 0
    for j in range(i, len(JS)):
        depth += {"{": 1, "}": -1}.get(JS[j], 0)
        if depth == 0:
            return JS[m.start(): j + 1]
    raise AssertionError(name)


# --------------------------------------------------------------------------- status strip
@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_status_strip_has_no_fixed_operational_claims(page):
    html = page.read_text(encoding="utf-8")
    assert "SYSTEM OPERATIONAL" not in html and "PAPER TRADING ONLY" not in html
    assert 'id="api-state"' in html and 'id="trade-mode"' in html and 'id="api-dot"' in html


def test_api_wrapper_reports_real_connectivity():
    api = _fn("api")
    assert "setApiState('down')" in api, "a network failure must mark the API unreachable"
    assert re.search(r"setApiState\(r\.status >= 500 \? 'degraded' : 'ok'\)", api)


def test_trading_mode_label_comes_from_server_meta():
    strip = _fn("renderSysStrip")
    assert "live_orders_via_this_api" in strip
    assert "Trading mode unknown" in strip, "before /meta answers, the mode must be unknown, not assumed"


def test_meta_contract_used_by_the_status_strip():
    from webapp.app import app
    meta = app.test_client().get("/api/v2/meta").get_json()
    assert meta["trading"]["live_orders_via_this_api"] is False


# --------------------------------------------------------------------------- overview state
def test_overview_hero_is_refreshed_when_the_quote_arrives():
    assert "refreshOverviewHero()" in _fn("renderStrip")
    hero = _fn("overviewHero")
    assert "id: 'ov-hero'" in hero and "Loading quote" in hero


def test_no_decorative_hero_or_duplicate_pickers_when_no_instrument_is_selected():
    hero = _fn("overviewHero")
    assert "Quant Workstation Terminal" not in JS
    assert "Load AAPL" not in JS and "Load NSE:TCS" not in JS
    assert "hidden: true" in hero


# --------------------------------------------------------------------------- provenance
@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_header_provenance_container_can_hold_a_disclosure(page):
    assert '<div id="prov"' in page.read_text(encoding="utf-8"), "#prov must be a block element (contains <details>)"


def test_header_provenance_is_summary_plus_disclosure():
    strip = _fn("renderStrip")
    assert "provenanceShort(q)" in strip and "'details'" in strip and "provenance(q)" in strip
    short = _fn("provenanceShort")
    assert "observed" in short and "retrieved" in short


# --------------------------------------------------------------------------- expired forecast
def test_expired_forecast_is_reported_not_dropped_silently():
    assert "silently start fresh" not in JS
    assert re.search(r"e\.status === 404\)\s*\{\s*S\.forecastExpired", JS)
    assert "S.forecastExpired && S.forecastExpired.symbol === S.symbol" in JS
    assert "no longer held by the server" in JS


def test_server_returns_404_for_an_unknown_forecast_key():
    """The UI's expired-result message depends on this status code."""
    from webapp.app import app
    assert app.test_client().get("/api/v2/forecast/result?key=does-not-exist").status_code == 404
