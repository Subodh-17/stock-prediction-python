"""Milestone S-2: UI integrity checks for the research-terminal workstation.

Root causes pinned here (all observed in a real browser before the fix):
  * The theme bootstrap was an inline <script>, which the app's own CSP (script-src 'self') blocks:
    a console error on every load and a possible flash of the wrong theme.
  * The prediction interval was passed to lineChart() as two one-point line series. A single point
    cannot be stroked, so the legend listed "Interval Low/High (80%)" while nothing was drawn.
  * Interval coverage was hard-coded as "80%" in five places instead of using the server's
    nominal_coverage (evaluation.INTERVAL_LEVEL).
  * The UI carried a third-party brand ("Bloomberg Edition") as its product name.
  * The Vercel copy (public/) and the Flask copy (webapp/static) are maintained by hand and must not drift.
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STATIC_FILES = ["ws.js", "ws.css", "style.css", "theme-init.js", "job_poll.js"]
PAGES = [ROOT / "public" / "index.html", ROOT / "webapp" / "templates" / "workstation.html"]
WS_JS = ROOT / "public" / "static" / "ws.js"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", STATIC_FILES)
def test_vercel_and_flask_static_copies_are_identical(name):
    a, b = ROOT / "public" / "static" / name, ROOT / "webapp" / "static" / name
    assert a.exists() and b.exists(), name
    assert _read(a).replace("\r\n", "\n") == _read(b).replace("\r\n", "\n"), f"{name} drifted between public/ and webapp/static/"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_pages_have_no_inline_script_or_event_handlers(page):
    html = _read(page)
    inline = [m for m in re.finditer(r"<script\b([^>]*)>", html, re.I) if "src=" not in m.group(1)]
    assert not inline, f"{page.name}: inline <script> is blocked by CSP script-src 'self'"
    assert not re.search(r"\son[a-z]+\s*=\s*\"", html), f"{page.name}: inline event handler attribute"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_theme_is_applied_by_an_external_script_in_head(page):
    html = _read(page)
    head = html.split("</head>", 1)[0]
    assert "theme-init.js" in head, f"{page.name}: theme bootstrap must load in <head> to avoid a flash"


def test_served_workstation_page_is_csp_compliant():
    from webapp.app import app
    r = app.test_client().get("/")
    assert r.status_code == 200
    csp = r.headers.get("Content-Security-Policy", "")
    assert "script-src 'self'" in csp
    html = r.get_data(as_text=True)
    assert "/static/theme-init.js" in html
    assert not [m for m in re.finditer(r"<script\b([^>]*)>", html, re.I) if "src=" not in m.group(1)]
    assert app.test_client().get("/static/theme-init.js").status_code == 200


@pytest.mark.parametrize("path", [
    ROOT / "public" / "index.html", ROOT / "webapp" / "templates" / "workstation.html",
    ROOT / "public" / "static" / "ws.js", ROOT / "public" / "static" / "ws.css", ROOT / "public" / "static" / "style.css",
], ids=lambda p: p.name)
def test_ui_does_not_borrow_a_third_party_brand(path):
    assert "bloomberg" not in _read(path).lower()


def test_interval_coverage_is_never_hard_coded():
    js = _read(WS_JS)
    # The only "80%" allowed is inside the comment that explains the rule.
    hits = [ln for ln in js.splitlines() if "80%" in ln and not ln.lstrip().startswith("//")]
    assert not hits, hits
    assert "nominal_coverage" in js


def test_prediction_interval_is_drawn_as_a_range_not_one_point_series():
    js = _read(WS_JS)
    assert "Interval Low" not in js and "Interval High" not in js
    assert re.search(r"lineChart\(chartBox,\s*\{[^}]*\branges\b", js, re.S), "forecast chart must pass the interval as `ranges`"
    assert "for (const r of ranges)" in js, "lineChart must draw ranges"


def test_unspecified_exchange_is_not_shown_as_a_symbol_prefix():
    js = _read(WS_JS)
    assert "${q.exchange || ''}:" not in js, "use symLabel(q): US/UNSPECIFIED must not render as 'US/UNSPECIFIED:AAPL'"
    assert "for ${hist.instrument.key}`" not in js, "chart data-table caption must use symLabel(hist.instrument)"
    assert "const symLabel" in js and "const exchLabel" in js


def test_interval_level_still_comes_from_the_evaluation_module():
    import evaluation
    assert 0 < evaluation.INTERVAL_LEVEL < 1
