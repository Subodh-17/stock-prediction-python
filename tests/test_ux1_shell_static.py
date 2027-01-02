"""UX sprint 1 (workstation shell & navigation foundation): static contracts, no browser needed.

Browser behaviour is covered by tests/test_ux1_shell_e2e.py (Playwright, skipped when no browser is available);
these checks run everywhere, including CI without Chromium.
"""
import re
from pathlib import Path

import pytest
from tests.ui_source import ws_source

ROOT = Path(__file__).resolve().parent.parent
JS = ws_source()
CSS = (ROOT / "public/static/ws.css").read_text(encoding="utf-8")
TPL = (ROOT / "webapp/templates/workstation.html").read_text(encoding="utf-8")
PUB = (ROOT / "public/index.html").read_text(encoding="utf-8")


def _shell(html):
    """The shared shell markup (rail + tape + command bar), without the Flask-only signed-in user block."""
    seg = html[html.index('<div class="brand">'):html.index("</header>")]
    return re.sub(r"\s*\{% if session\.get\('user'\) %\}.*?\{% endif %\}", "", seg, flags=re.S).replace("\r\n", "\n")


def _dialog(html):
    return html[html.index('<dialog id="kbd-help"'):html.index("</dialog>")].replace("\r\n", "\n")


def test_flask_and_vercel_pages_share_the_same_shell_and_dialog():
    assert _shell(TPL) == _shell(PUB), "rail/tape/command bar drifted between workstation.html and public/index.html"
    assert _dialog(TPL) == _dialog(PUB)


@pytest.mark.parametrize("html", [TPL, PUB], ids=["flask", "vercel"])
def test_shell_makes_no_fixed_status_claims(html):
    # The brand dot and rail footer are filled from measured API state and /api/v2/meta.
    assert 'title="Operational"' not in html
    assert "Live Trading OFF" not in html and ">Paper</dd>" not in html
    assert 'id="rft-mode">Checking…<' in html and 'id="rft-safe">Checking…<' in html
    assert 'id="brand-dot"' in html and 'id="rft-fresh"' in html
    assert "Institutional" not in html


def test_ws_js_has_no_fixed_trading_or_telemetry_claims():
    for claim in ("'Live Trading OFF'", "Active Monitoring", "SIMULATED (Paper Trading)", "Disabled (Server Safety Gate)"):
        assert claim not in JS, claim
    body = JS[JS.index("function tradingStatus()"):JS.index("function updateRailFooter(q)")]
    assert "live_trading_enabled_in_env" in body and "live_orders_via_this_api" in body
    assert "Checking…" in body, "before /meta answers the footer must say so, not assume paper"


@pytest.mark.parametrize("html", [TPL, PUB], ids=["flask", "vercel"])
def test_market_tape_is_exposed_and_pausable(html):
    tape = html[html.index('<div class="ticker-tape"'):html.index("<!-- Top command bar -->")]
    assert 'aria-hidden="true"' not in tape.split(">", 1)[0], "the tape holds real controls; it must not be hidden from AT"
    assert 'id="tape-toggle"' in tape and 'aria-pressed="false"' in tape


def test_tape_items_state_freshness_and_use_roving_tabindex():
    body = JS[JS.index("function buildTickerTape(quotes)"):JS.index("async function loadTape()")]
    assert re.search(r"h\(\s*'button'", body) and "FRESH[q.freshness]" in body
    assert "'tick-half tick-dup', 'aria-hidden': 'true'" in body, "the marquee duplicate must be hidden from AT"
    assert "tabindex: dup ? '-1'" in body
    assert "Mixed freshness" in body


def test_tape_motion_can_be_stopped():
    assert ".ticker-tape.paused .ticker-scroll { animation-play-state: paused; }" in CSS
    assert ".ticker-tape:has(:focus-visible) .ticker-scroll { animation: none; }" in CSS   # keyboard focus only
    m = re.search(r"@media \(prefers-reduced-motion: reduce\) \{\s*\.ticker-scroll \{ animation: none; \}", CSS)
    assert m, "reduced-motion users must get a static tape"


def test_navigation_shortcuts_match_the_rail_and_the_help_dialog():
    keys = dict(re.findall(r"(\w): '(\w+)'", JS[JS.index("const NAV_KEYS"):].split("};", 1)[0]))
    assert len(keys) == 16   # Sprint 3: g w, g n; Sprint 4: g l (Alerts); Sprint 5: g i (Portfolio Intelligence); Sprint 6: g t (Research Workspace); V25: g c (Cosmic Insights)
    for html in (TPL, PUB):
        for letter, route in keys.items():
            assert f'href="#/{route}" aria-keyshortcuts="g {letter}"' in html, (letter, route)
        rows = re.findall(r"<kbd>g</kbd> <kbd>(\w)</kbd>", _dialog(html))
        assert sorted(rows) == sorted(keys), "help dialog lists a different set of g-shortcuts"


def test_shortcuts_never_fire_while_typing_or_with_modifiers():
    body = JS[JS.index("document.addEventListener('keydown'"):]
    body = body[:body.index("});") + 3]
    assert "e.ctrlKey || e.metaKey || e.altKey" in body
    assert "/^(INPUT|TEXTAREA|SELECT)$/" in body and "isContentEditable" in body
    assert "dialog[open]" in body


def test_form_controls_keep_a_visible_keyboard_focus_ring():
    assert ".inp:focus-visible, .sel:focus-visible { outline: 2px solid var(--acc);" in CSS
    # must come after the older rules that removed the outline
    assert CSS.index(".inp:focus-visible, .sel:focus-visible") > CSS.index(".sel:focus { border-color: var(--acc); outline: none; }")


def test_page_title_uses_the_visible_section_label():
    assert "Research Terminal`" not in JS
    assert "document.title = `${navLabel(name)}" in JS
