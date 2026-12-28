"""The free host stops an idle server. In a browser, against a stand-in for Vercel (vercel.json) and a server that is asleep at
first: the starting page waits and opens the app, gives up after a limit, and an open page waits instead of failing."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import webapp.app as webapp_app
from scripts.verify_deploy_parity import RENDER
from tests.test_v24_vercel_headers import _route

pytest.importorskip("playwright.sync_api")
from tests.test_s3_e2e_workstation import browser  # noqa: E402,F401

PUBLIC = Path(__file__).resolve().parent.parent / "public"
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}


@pytest.fixture
def site():
    client_lock = threading.Lock()

    class Vercel(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            cookies = [c.split("=")[0].strip() for c in self.headers.get("Cookie", "").split(";")]
            dest, extra = _route(path, headers={k.lower(): v for k, v in self.headers.items()}, cookies=cookies)
            if not dest.startswith(RENDER):
                f = PUBLIC / dest.lstrip("/")
                return self.answer(200, f.read_bytes(), {"Content-Type": TYPES[f.suffix], **extra})
            srv.asked.append(path)
            if srv.asleep > 0:
                srv.asleep -= 1
                return self.answer(502, b"<html>Bad Gateway</html>", {"Content-Type": "text/html"})
            with client_lock:
                r = webapp_app.app.test_client().get(self.path)
            self.answer(r.status_code, r.data, {"Content-Type": r.content_type})

        def answer(self, status, body, headers):
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Vercel)
    srv.asleep, srv.asked = 0, []
    srv.url = f"http://localhost:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest.fixture
def pg(browser):  # noqa: F811
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    yield ctx.new_page()
    ctx.close()


def test_cold_start_waits_and_then_opens_the_same_address(pg, site):
    site.asleep = 2
    assert pg.goto(site.url + "/?from=mail#/portfolio").status == 200     # never a bare 502
    pg.wait_for_selector("h1:has-text('Starting the server')", state="visible")
    assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
    pg.wait_for_selector("#view", state="attached")
    assert pg.url == site.url + "/?from=mail#/portfolio"
    assert site.asked[:4] == ["/api/health"] * 3 + ["/"]


def test_warm_start_opens_the_app_at_once_and_the_next_page_skips_the_check(pg, site):
    pg.goto(site.url + "/")
    pg.wait_for_selector("#view", state="attached")
    assert site.asked[:2] == ["/api/health", "/"]
    pg.wait_for_load_state("networkidle")                                 # reads of the first page still count until then
    site.asked.clear()
    pg.reload()
    assert site.asked[0] == "/"


def test_a_server_that_never_starts_ends_in_a_message_and_few_requests(pg, site):
    site.asleep = 10 ** 6
    pg.clock.install()
    pg.goto(site.url + "/login")
    for _ in range(40):
        pg.clock.run_for(5000)
        pg.wait_for_timeout(20)
    assert "has not started" in pg.text_content("#wake-status")
    assert pg.is_visible("#wake-retry") and len(site.asked) <= 32
    n = len(site.asked)
    pg.clock.run_for(60000)
    assert len(site.asked) == n                                           # it really stopped


def test_blocked_cookies_are_explained_instead_of_reloading_for_ever(pg, site):
    pg.add_init_script("Object.defineProperty(document, 'cookie', { get: () => '', set: () => {} })")
    pg.goto(site.url + "/")
    pg.wait_for_selector("text=blocks cookies")
    assert site.asked == ["/api/health"]


def test_an_open_page_waits_for_the_server_with_one_check_for_all_reads(pg, site):
    pg.goto(site.url + "/#/portfolio")
    pg.wait_for_selector("#view", state="attached")
    pg.wait_for_load_state("networkidle")
    site.asked.clear()
    site.asleep = 10 ** 6
    pg.evaluate("location.hash = '#/overview'")
    pg.wait_for_timeout(1500)
    asked = set(site.asked)
    assert len([a for a in asked if a.startswith("/api/v2/")]) >= 2 and "Request failed" not in pg.inner_text("#view")
    site.asleep = 0
    pg.wait_for_timeout(5000)
    pg.wait_for_load_state("networkidle")
    assert site.asked.count("/api/health") == 1, json.dumps(site.asked)
    assert all(site.asked.count(a) == 2 for a in asked if a.startswith("/api/v2/")), json.dumps(site.asked)
    assert "has not started" not in pg.inner_text("#view")
