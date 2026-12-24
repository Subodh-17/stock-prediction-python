"""Verify vercel.json static cache-control and non-API security headers match Flask's security headers."""
import json
import pathlib

import webapp.app as webapp_app

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_vercel_json_static_cache_and_security_headers_match_flask():
    cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    rules = {h["source"]: {hdr["key"]: hdr["value"] for hdr in h["headers"]} for h in cfg["headers"]}

    static_hdrs = rules.get("/static/(.*)", {})
    assert static_hdrs.get("Cache-Control") == "public, max-age=0, must-revalidate"

    page_hdrs = rules.get("/((?!api/).*)", {})
    flask_resp = webapp_app.app.test_client().get("/")
    assert flask_resp.status_code == 200

    for key in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
        assert page_hdrs.get(key) == flask_resp.headers.get(key), f"Header mismatch on {key}"
