"""Focused regression tests for the Vercel -> Render same-origin proxy configuration."""
from __future__ import annotations

import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
RENDER_ORIGIN = "https://stock-prediction-python-api-wxbu.onrender.com"


def _load_vercel() -> dict:
    return json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))


def _resolve_route(routes: list[dict], path: str) -> tuple[dict, str]:
    for r in routes:
        m = re.fullmatch(r["src"], path)
        if m:
            dest = r["dest"]
            for idx, grp in enumerate(m.groups(), start=1):
                dest = dest.replace(f"${idx}", grp)
            return r, dest
    raise AssertionError(f"No route matched {path!r}")


def test_vercel_json_is_valid_static_plus_render_proxy():
    cfg = _load_vercel()
    assert cfg["version"] == 2
    assert cfg["outputDirectory"] == "public"
    assert cfg.get("cleanUrls") is False
    assert "functions" not in cfg, "Unused serverless functions must not be configured"
    assert "redirects" not in cfg, "No external or conflicting redirects should be defined"
    assert "rewrites" not in cfg, "Do not mix routes with rewrites in vercel.json"

    routes = cfg["routes"]
    assert len(routes) == 4
    catch_all = routes[-1]
    assert catch_all["src"] == "^/(.*)$"
    assert catch_all["dest"] == f"{RENDER_ORIGIN}/$1"
    # Ensure no user-controlled scheme or host (zero open-proxy SSRF surface).
    assert catch_all["dest"].startswith(f"{RENDER_ORIGIN}/")


@pytest.mark.parametrize("path,expected_dest", [
    ("/static/ws.js", "/static/ws.js"),
    ("/static/ws.css", "/static/ws.css"),
    ("/static/cosmic.js", "/static/cosmic.js"),
    ("/static/theme-init.js", "/static/theme-init.js"),
    ("/demo", "/demo/index.html"),
    ("/demo/", "/demo/index.html"),
    ("/demo/demo.js", "/demo/demo.js"),
    ("/demo/data.json", "/demo/data.json"),
    ("/", f"{RENDER_ORIGIN}/"),
    ("/login", f"{RENDER_ORIGIN}/login"),
    ("/logout", f"{RENDER_ORIGIN}/logout"),
    ("/api/health", f"{RENDER_ORIGIN}/api/health"),
    ("/api/ready", f"{RENDER_ORIGIN}/api/ready"),
    ("/api/v2/auth/status", f"{RENDER_ORIGIN}/api/v2/auth/status"),
    ("/api/v2/meta", f"{RENDER_ORIGIN}/api/v2/meta"),
    ("/api/index", f"{RENDER_ORIGIN}/api/index"),
    ("//evil.com", f"{RENDER_ORIGIN}//evil.com"),
    ("/demo-other", f"{RENDER_ORIGIN}/demo-other"),
    ("/static", f"{RENDER_ORIGIN}/static"),
])
def test_route_resolution_preserves_static_demo_and_proxies_app_to_render(path: str, expected_dest: str):
    cfg = _load_vercel()
    _, dest = _resolve_route(cfg["routes"], path)
    assert dest == expected_dest
    if dest.startswith("http"):
        assert dest.startswith(f"{RENDER_ORIGIN}/")


def test_static_and_demo_security_headers_match_flask():
    import webapp.app as webapp_app

    cfg = _load_vercel()
    static_route, _ = _resolve_route(cfg["routes"], "/static/ws.js")
    assert static_route["headers"]["Cache-Control"] == "public, max-age=0, must-revalidate"
    assert static_route["headers"]["X-Content-Type-Options"] == "nosniff"

    flask_resp = webapp_app.app.test_client().get("/")
    for demo_path in ("/demo", "/demo/", "/demo/demo.js"):
        route, _ = _resolve_route(cfg["routes"], demo_path)
        hdrs = route["headers"]
        assert hdrs["Cache-Control"] == "public, max-age=0, must-revalidate"
        for key in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
            assert hdrs.get(key) == flask_resp.headers.get(key), f"{demo_path} header mismatch on {key}"


def test_vercelignore_excludes_unused_api_and_internal_dirs():
    lines = {ln.strip() for ln in (ROOT / ".vercelignore").read_text(encoding="utf-8").splitlines() if ln.strip()}
    for required in ("api/", "tests/", "scripts/", "docs/", "reports/", "outputs/", "checkpoints/", "data/"):
        assert required in lines


def test_public_demo_and_static_assets_exist():
    for rel in (
        "public/static/ws.js",
        "public/static/ws.css",
        "public/static/cosmic.js",
        "public/static/cosmic.css",
        "public/static/theme-init.js",
        "public/demo/index.html",
        "public/demo/demo.js",
        "public/demo/data.json",
    ):
        assert (ROOT / rel).is_file(), f"Missing {rel}"


def test_render_origin_check_allows_vercel_production_and_rejects_evil_origin(monkeypatch):
    import webapp.app as webapp_app

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://stock-prediction-python.vercel.app")
    assert webapp_app.is_origin_allowed(
        "https://stock-prediction-python.vercel.app",
        "stock-prediction-python-api-wxbu.onrender.com",
        "https",
    ) is True
    assert webapp_app.is_origin_allowed(
        "https://evil.example",
        "stock-prediction-python-api-wxbu.onrender.com",
        "https",
    ) is False
    assert webapp_app.is_origin_allowed(
        "http://stock-prediction-python.vercel.app",
        "stock-prediction-python-api-wxbu.onrender.com",
        "https",
    ) is False
    assert webapp_app.is_origin_allowed(
        "https://stock-prediction-python.vercel.app.evil.com",
        "stock-prediction-python-api-wxbu.onrender.com",
        "https",
    ) is False
