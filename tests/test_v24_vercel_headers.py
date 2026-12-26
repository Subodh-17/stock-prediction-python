"""Files Vercel serves without Flask (the demo and /static) carry the headers Flask would have set."""
import json
import pathlib

import webapp.app as webapp_app

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_vercel_json_static_cache_and_security_headers_match_flask():
    cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    rules = {r["src"]: r.get("headers", {}) for r in cfg["routes"]}

    static_hdrs = rules.get("/static/(.*)", {})
    assert static_hdrs.get("Cache-Control") == "public, max-age=0, must-revalidate"

    flask_resp = webapp_app.app.test_client().get("/")
    assert flask_resp.status_code == 200

    for key in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
        for src in ("/demo", "/demo/(.*)"):
            assert rules[src].get(key) == flask_resp.headers.get(key), f"Header mismatch on {src} {key}"
    assert cfg["routes"][-1] == {"src": "/(.*)", "dest": "/api/index"}, "everything else goes through Flask, which adds its own"
