"""S6: the static demo in public/demo works with no server, sends nothing anywhere, and never shows a market price as real."""
import json
import re
import subprocess
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts import export_demo  # noqa: E402
from tests.ui_source import ws_source  # noqa: E402

VERCEL = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
PAGES = {"overview": "Market Overview", "research": "Instrument Research", "forecast": "Forecast Lab",
         "evaluation": "Model Evaluation", "portfolio": "Portfolio"}


@pytest.fixture(scope="module")
def data():
    return json.loads((ROOT / "public/demo/data.json").read_text(encoding="utf-8"))


def _strings(x, key=""):
    if isinstance(x, dict):
        for k, v in x.items():
            yield from _strings(v, k)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v, key)
    elif isinstance(x, str):
        yield key, x


def _route(path):
    """The first vercel.json route that matches, as Vercel picks it: (file under public/, headers)."""
    for r in VERCEL["routes"]:
        m = re.fullmatch(r["src"], path)
        if m:
            return r["dest"].replace("$1", m.group(1) if m.groups() else ""), r.get("headers", {})


def test_the_demo_is_served_as_files_and_never_reaches_the_app():
    for path in ("/demo", "/demo/data.json", "/static/ws/core.js"):
        assert _route(path)[0].startswith("/"), path
    assert _route("/api/v2/meta")[0].startswith("https://")


def test_every_recorded_price_is_the_invented_one(data):
    for sym in export_demo.SYMBOLS:
        bars = export_demo.bars(export_demo.yahoo(sym))
        chart = data[f"/chart?symbol={sym}&timeframe=1d&range=2y&sma=20,50"]["bars"]
        assert [b["c"] for b in chart] == pytest.approx(list(bars["Close"]), abs=1e-3), sym
        assert data[f"/quote?symbol={sym}"]["price"] == pytest.approx(bars["Close"].iloc[-1], abs=0.01), sym


def test_the_recording_names_no_real_source_and_holds_nothing_private(data):
    for key, text in _strings(data):
        if key.endswith("provider"):
            assert text == "synthetic", key
        if key != "yahoo_symbol":
            assert "yahoo" not in text.lower() and "yfinance" not in text.lower(), (key, text[:200])
        assert not re.search(r"[A-Za-z]:\\|/home/|/Users/|/tmp/", text), (key, text[:200])
    assert data["/meta"]["csrf_token"] == "" and data["/auth/status"].get("csrf_token", "") == ""


def test_the_demo_page_is_the_normal_page_plus_the_banner_and_one_script():
    normal = (ROOT / "public/index.html").read_text(encoding="utf-8")
    assert (ROOT / "public/demo/index.html").read_text(encoding="utf-8") == export_demo.page(normal)
    assert "/demo/" not in normal and "/demo/" not in ws_source()


def test_the_recording_still_has_the_shape_the_app_answers_with():
    r = subprocess.run([sys.executable, "scripts/export_demo.py", "--check"], cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]


# ------------------------------------------------------------------------------------------------ in a browser, no server
class _Vercel(SimpleHTTPRequestHandler):
    """Serves the files vercel.json names, with the headers it names. There is no app here, so other paths are 404."""
    def do_GET(self):
        self.path, self.extra = _route(self.path.split("?")[0])
        super().do_GET()

    def end_headers(self):
        for k, v in self.extra.items():
            self.send_header(k, v)
        super().end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Vercel, directory=str(ROOT / "public")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


pytest.importorskip("playwright.sync_api")
from tests.test_s3_e2e_workstation import browser, wait_js  # noqa: F401


@pytest.fixture(params=[1440, 390])
def pg(request, browser, site):  # noqa: F811
    ctx = browser.new_context(viewport={"width": request.param, "height": 844})
    p = ctx.new_page()
    p.asked, p.errors, p.width = [], [], request.param
    p.on("request", lambda r: p.asked.append(r.url) if not r.url.startswith("data:") else None)
    p.on("console", lambda m: p.errors.append(m.text) if m.type == "error" else None)
    p.on("pageerror", lambda e: p.errors.append(str(e)))
    p.goto(site + "/demo")
    wait_js(p, "document.getElementById('rft-mode').textContent.startsWith('Paper')", what="recorded settings loaded")
    yield p
    ctx.close()


def _open(p, name):
    p.evaluate("n => { location.hash = '#/' + n; }", name)
    wait_js(p, f"document.querySelector('#view h1') && document.querySelector('#view h1').textContent.includes({PAGES[name]!r})", what=name)
    wait_js(p, "!document.querySelector('#view .loading, #view [aria-busy=true]')", what=f"{name} finished loading")


def test_every_page_in_the_menu_loads_with_the_banner_and_no_server(pg, site):
    menu = pg.eval_on_selector_all(".rail nav a", "a => a.filter(x => !x.hidden).map(x => x.getAttribute('href').slice(2))")
    assert sorted(menu) == sorted(PAGES)
    assert not pg.is_visible("#api-state") and not pg.is_visible("#brand-dot")      # there is no API to be "reachable"
    if pg.width == 1440:
        assert pg.evaluate("document.querySelector('#rft-fresh').getBoundingClientRect().bottom"
                           " <= document.querySelector('#demo-banner').getBoundingClientRect().top")
    for name in PAGES:
        _open(pg, name)
        for sym in (None, "NSE:TCS") if name in ("overview", "research") else (None,):
            if sym:
                pg.evaluate("s => { document.querySelector('#sym').value = s; document.querySelector('#symform').requestSubmit(); }", sym)
                wait_js(pg, "document.querySelector('#rft-session').textContent.includes('TCS')", what="quote for TCS")
                pg.wait_for_timeout(500)
            assert pg.is_visible("#demo-banner") and "synthetic prices" in pg.inner_text("#demo-banner").lower()
            text = pg.inner_text("#view")
            assert "not in this demo" not in text.lower() and "unavailable. try" not in text.lower(), (name, sym)
            assert pg.locator("#view .note.err").count() == 0, (name, sym, text[:500])
            assert pg.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, name
        if name == "research":
            pg.reload()                                               # back to the example instrument with its forecast
            wait_js(pg, "document.getElementById('rft-mode').textContent.startsWith('Paper')", what="reloaded")
    assert "Verdict" in (_open(pg, "evaluation") or pg.inner_text("#view"))
    assert all(u.startswith(site) for u in pg.asked) and not [u for u in pg.asked if "/api/" in u]
    assert pg.errors == []


def test_saving_and_running_say_read_only_demo(pg):
    _open(pg, "portfolio")
    before = pg.inner_text("#view table")
    pg.select_option("#oside", "BUY"); pg.fill("#osym", "AAPL"); pg.fill("#oqty", "1"); pg.check("input[name=cf]")
    pg.click("text=Place simulated order")
    wait_js(pg, "document.querySelector('#view').textContent.includes('Read-only demo')", what="the order is refused")
    assert pg.inner_text("#view table") == before
    _open(pg, "forecast")
    pg.click("#view button[type=submit]")
    wait_js(pg, "document.querySelector('#view').textContent.includes('Read-only demo')", what="the forecast is refused")


def test_pages_and_downloads_outside_the_demo_say_so(pg):
    for name in ("workspace", "watchlists", "screener", "alerts", "intelligence", "risk", "health", "settings"):
        pg.evaluate("n => { location.hash = '#/' + n; }", name)
        wait_js(pg, "document.querySelector('#view').textContent.includes('Not in this demo')", what=name)
    _open(pg, "portfolio")
    pg.click("text=Export trade log CSV")
    wait_js(pg, "document.querySelector('#view').textContent.includes('Not in this demo')", what="the download is explained")


def test_an_unknown_symbol_says_it_is_not_in_the_demo(pg):
    _open(pg, "research")
    pg.evaluate("() => { document.querySelector('#sym').value = 'IBM'; document.querySelector('#symform').requestSubmit(); }")
    wait_js(pg, "document.querySelector('#view').textContent.includes('Not in this demo')", what="a plain explanation")
