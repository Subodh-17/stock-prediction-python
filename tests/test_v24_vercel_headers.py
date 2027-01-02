"""Vercel serves the demo and /static itself, with the headers Flask would have set, and forwards the rest to Render."""
import json
import pathlib
import re

import pytest

import webapp.app as webapp_app
from scripts.verify_deploy_parity import FILES, RENDER

ROOT = pathlib.Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))


def _route(path, method="GET", headers=None, cookies=()):
    """The first route that applies, as Vercel picks it. Without headers it is a script's request, not a page opened in a browser."""
    headers = headers or {}
    for r in CFG["routes"]:
        m = re.fullmatch(r["src"], path)
        if (m and method in r.get("methods", [method]) and all(re.fullmatch(c["value"], headers.get(c["key"], "")) for c in r.get("has", []))
                and not any(c["key"] in cookies for c in r.get("missing", []))):
            return r["dest"].replace("$1", m.group(1) if m.groups() else ""), r.get("headers", {})


def test_vercel_json_static_cache_and_security_headers_match_flask():
    assert _route("/static/ws/core.js")[1].get("Cache-Control") == "public, max-age=0, must-revalidate"

    flask_resp = webapp_app.app.test_client().get("/")
    assert flask_resp.status_code == 200

    for key in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
        for path in ("/demo", "/demo/", "/demo/demo.js", "/wake/wake.js"):
            assert _route(path)[1].get(key) == flask_resp.headers.get(key), f"Header mismatch on {path} {key}"


@pytest.mark.parametrize("path", ["/demo", "/demo/", "/demo/demo.js", "/demo/data.json", "/static/ws/core.js", "/static/cosmic.css"])
def test_the_demo_and_static_files_come_from_the_published_folder(path):
    assert (ROOT / CFG["outputDirectory"] / _route(path)[0].lstrip("/")).is_file()


def test_a_page_from_before_the_split_still_gets_its_script():
    # Vercel is updated before the server: until then the server's page asks for the old single file, which only it still has.
    assert _route("/static/ws.js")[0] == "https://stock-prediction-python-api-wxbu.onrender.com/static/ws.js"


def test_the_release_check_compares_only_files_vercel_serves_itself():
    for host, path, repo_path in FILES:
        if host == "vercel":
            assert CFG["outputDirectory"] + _route(path)[0] == repo_path


@pytest.mark.parametrize("path", ["/", "/login", "/api/ready", "/api/v2/auth/status", "/api/index", "//evil.example", "/@evil.example",
                                  "/demo-other", "/static"])
def test_everything_else_goes_to_the_render_server_and_nowhere_else(path):
    """Vercel builds this repository from Git, so without this a merge would swap the live site for a second, separate app."""
    assert _route(path) == (RENDER + path, {})
    assert "functions" not in CFG and "api/" in (ROOT / ".vercelignore").read_text(encoding="utf-8").split()


PAGE = {"sec-fetch-dest": "document"}


@pytest.mark.parametrize("path", ["/", "/login", "/results", "/predict/claim/abc"])
def test_a_page_opened_before_the_server_is_known_to_be_awake_shows_the_starting_page(path):
    dest, headers = _route(path, headers=PAGE)
    assert dest == "/wake/index.html" and headers["Cache-Control"] == "no-store"
    assert headers["Content-Security-Policy"] == _route("/demo")[1]["Content-Security-Policy"]
    assert _route(path, headers=PAGE, cookies=("server_awake",)) == (RENDER + path, {})


@pytest.mark.parametrize("path", ["/wake/", "/wake/index.html"])
def test_the_starting_page_is_not_a_page_of_its_own(path):
    """It reloads its own address once the server is awake; served there again, it would reload for ever."""
    assert _route(path, headers=PAGE)[0] == "/wake/index.html"
    assert _route(path, headers=PAGE, cookies=("server_awake",)) == (RENDER + path, {})


@pytest.mark.parametrize("path,method,headers", [("/login", "POST", PAGE), ("/trade/execute", "POST", PAGE), ("/api/health", "GET", PAGE),
                                                 ("/api/v2/meta", "GET", {"sec-fetch-dest": "empty"}), ("/export/csv", "GET", PAGE)])
def test_forms_api_calls_and_downloads_never_get_the_starting_page(path, method, headers):
    assert _route(path, method, headers) == (RENDER + path, {})
