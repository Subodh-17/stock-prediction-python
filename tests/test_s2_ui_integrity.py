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
import hashlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PAGES = [ROOT / "public" / "index.html", ROOT / "webapp" / "templates" / "workstation.html"]
WS_JS = ROOT / "public" / "static" / "ws.js"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


TEXT_SUFFIXES = {".js", ".css", ".html", ".json", ".svg", ".txt", ".map"}


def _tree_digests(root: Path) -> dict:
    """SHA-256 of every file under root, keyed by its relative path. Text files are hashed with CRLF folded to LF,
    which is the Git blob that ships: a Windows checkout (autocrlf) would otherwise differ from CI for no reason."""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            out[p.relative_to(root).as_posix()] = hashlib.sha256(
                data.replace(b"\r\n", b"\n") if p.suffix.lower() in TEXT_SUFFIXES else data).hexdigest()
    return out


def test_vercel_and_flask_static_trees_are_identical():
    # V24 T2 (AC-FE-01): every file, not a hand-kept list, so a file added to one copy only is caught too.
    pub, fla = _tree_digests(ROOT / "public" / "static"), _tree_digests(ROOT / "webapp" / "static")
    assert "ws.js" in pub, "public/static/ws.js missing: wrong ROOT?"
    assert sorted(pub) == sorted(fla), {"only in public/static": sorted(set(pub) - set(fla)),
                                        "only in webapp/static": sorted(set(fla) - set(pub))}
    drifted = sorted(name for name in pub if pub[name] != fla[name])
    assert not drifted, f"drifted between public/static and webapp/static: {drifted}"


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


def test_stylesheets_have_no_cyclic_custom_properties():
    # Prevents guaranteed-invalid CSS variables such as `--sans: var(--sans, ...)`
    for name in ("tokens.css", "style.css", "ws.css"):
        css = _read(ROOT / "webapp" / "static" / name)
        cycles = [
            m.group(1)
            for m in re.finditer(r"(--[\w-]+)\s*:([^;{}]+)", css)
            if re.search(rf"var\(\s*{re.escape(m.group(1))}\b", m.group(2))
        ]
        assert not cycles, f"{name} defines self-referential custom property: {cycles}"
    base_html = _read(ROOT / "webapp" / "templates" / "base.html")
    assert base_html.index("tokens.css") < base_html.index("style.css")


def _extract_token_map(css: str, selector_regex: str) -> dict:
    m = re.search(selector_regex, css, re.S)
    assert m, f"Missing CSS block: {selector_regex}"
    return {
        k: re.sub(r"\s*,\s*", ",", re.sub(r"\s+", " ", v.strip().replace('"', "'")))
        for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", m.group(1))
    }


def test_tokens_css_matches_ws_css():
    # Stage 2.2B.2 (Review F5 guardrail): shared tokens across Classic and SPA must not drift.
    tok_css = _read(ROOT / "webapp" / "static" / "tokens.css")
    ws_css = _read(ROOT / "webapp" / "static" / "ws.css")
    for sel in (r":root\s*\{([^}]+)\}", r':root\[data-theme="light"\]\s*\{([^}]+)\}'):
        t_vars = _extract_token_map(tok_css, sel)
        w_vars = _extract_token_map(ws_css, sel)
        for k in sorted(set(t_vars) & set(w_vars)):
            assert t_vars[k] == w_vars[k], f"{sel} drift on {k}: tokens.css={t_vars[k]!r} vs ws.css={w_vars[k]!r}"


def test_ws_css_respects_11px_typography_floor():
    # Stage 2.2B.2 (UX-11) & Stage 2.2C (B3): micro-text in ws.css and style.css must stay >= 11px.
    ws_css = _read(ROOT / "webapp" / "static" / "ws.css")
    small = re.findall(r"(?:font-size\s*:|font\s*:\s*\d+\s+)(?:9|10)px\b", ws_css)
    assert not small, f"Found sub-11px font literals in ws.css: {small}"
    style_css = _read(ROOT / "webapp" / "static" / "style.css")
    px_small = [m.group(0) for m in re.finditer(r"font-size\s*:\s*([0-9.]+)px\b", style_css) if float(m.group(1)) < 11.0]
    rem_small = [m.group(0) for m in re.finditer(r"font-size\s*:\s*([0-9.]+)rem\b", style_css) if float(m.group(1)) * 16.0 < 11.0]
    assert not px_small and not rem_small, f"Found sub-11px font literals in style.css: {px_small + rem_small}"


def test_stage22c_landmarks_inline_confirm_and_bridges():
    # UX-05: SPA panels/cards must not nest additional <header>/<footer> tags under <header class="top">
    js = _read(WS_JS)
    css = _read(ROOT / "webapp" / "static" / "ws.css")
    assert "h('header'" not in js and "h('footer'" not in js
    assert ".pan > .pan-hd" in css and ".pan > .pan-ft" in css
    # UX-14: no blocking browser window.confirm() calls in ws.js
    assert not re.search(r"(?<![.\w:])confirm\s*\(", js)
    # UX-04: predict_wait.html bridges back to Forecast Lab
    wait_html = _read(ROOT / "webapp" / "templates" / "predict_wait.html")
    assert "#/forecast" in wait_html
    # UX-07 / UX-15 / Review F2 contracts
    assert "equityMissingNote" in js
    assert "DEFAULT_TOP_PILLS" in js
    assert "rft-session-auth" in js
    assert "Trade log & audit exports" in js


def test_stage22d_form_ergonomics_prochart_and_status_slots():
    # Stage 2.2D static contracts: Screener sticky CTA/disclosures, Alerts wide grid, Backtest 3 groups, Settings file UI, AI & Health ergonomics.
    js = _read(WS_JS)
    css = _read(ROOT / "webapp" / "static" / "ws.css")
    assert ".scr-cta-bar" in css and ".scr-sum" in css
    assert ".al-fld-wide" in css and ".bt-grid" in css
    assert ".ws-restore-box" in css and ".ws-file-input" in css and ".page-head" in css
    assert "st.prepend(" not in js
    assert "id: 'ai-test-status'" in js
    assert "id: 'ws-restore-meta'" in js
    assert "Moving Averages & Trend" in js
    assert "Strategy & thresholds" in js and "Costs & execution" in js and "Held-out window" in js


def test_stage22e_mobile_drawer_and_touch_contracts():
    # Stage 2.2E static contracts: accessible mobile nav drawer, backdrop, Controls collapse & 40-44px touch rules.
    js = _read(WS_JS)
    css = _read(ROOT / "webapp" / "static" / "ws.css")
    tpl = _read(ROOT / "webapp" / "templates" / "workstation.html")
    pub = _read(ROOT / "public" / "index.html")
    for html in (tpl, pub):
        assert 'id="nav-toggle"' in html and 'id="rail-nav"' in html
        assert 'id="nav-close"' in html and 'id="nav-backdrop"' in html
        assert 'id="top-ctl-btn"' in html and 'id="top-secondary"' in html
    assert "z-index: auto" in css and ".nav-backdrop" in css and ".top-secondary.open" in css
    assert "setDrawer" in js and "drawer-open" in js and "mob-cur-sec" in js
