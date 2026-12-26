"""Vercel serves the demo and /static itself, with the headers Flask would have set, and forwards the rest to Render."""
import json
import pathlib
import re

import pytest

import webapp.app as webapp_app
from scripts.verify_deploy_parity import FILES, RENDER

ROOT = pathlib.Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))


def _route(path):
    for r in CFG["routes"]:
        m = re.fullmatch(r["src"], path)
        if m:
            return r["dest"].replace("$1", m.group(1) if m.groups() else ""), r.get("headers", {})


def test_vercel_json_static_cache_and_security_headers_match_flask():
    assert _route("/static/ws.js")[1].get("Cache-Control") == "public, max-age=0, must-revalidate"

    flask_resp = webapp_app.app.test_client().get("/")
    assert flask_resp.status_code == 200

    for key in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
        for path in ("/demo", "/demo/", "/demo/demo.js"):
            assert _route(path)[1].get(key) == flask_resp.headers.get(key), f"Header mismatch on {path} {key}"


@pytest.mark.parametrize("path", ["/demo", "/demo/", "/demo/demo.js", "/demo/data.json", "/static/ws.js", "/static/cosmic.css"])
def test_the_demo_and_static_files_come_from_the_published_folder(path):
    assert (ROOT / CFG["outputDirectory"] / _route(path)[0].lstrip("/")).is_file()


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
