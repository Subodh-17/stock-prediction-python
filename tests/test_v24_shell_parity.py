"""V24 T3 (AC-FE-02): the Vercel page is the Flask page minus an explicit, reviewed list of server-only parts.

public/index.html and webapp/templates/workstation.html are kept by hand and had drifted (V24-F04). Every allowed
difference is listed below; anything else that differs fails. Each rule must match exactly once, so a rule that no
longer applies fails too instead of hiding new drift.

Decision D5 (Option B): Vercel serves no classic server-rendered flow, because /predict, /trade, /export and /login
exist only on Flask and 404 on Vercel. Decision D4: the dead root index.html (V24-N5) is deleted.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (why, pattern in workstation.html, replacement that yields public/index.html)
ALLOWED = [
    ("CSRF token is rendered by Flask; Vercel fetches it from /api/v2/auth/status",
     r'content="\{\{ csrf_token\(\) \}\}"', 'content=""'),
    ("Flask builds static URLs; Vercel serves /static directly",
     r"\{\{ url_for\('static', filename='([\w./-]+)'\) \}\}", r"/static/\1"),
    ("signed-in user and logout form: Flask session only",
     r"\n *\{% if session\.get\('user'\) %\}.*?\{% endif %\}", ""),
    ("no-JS text points to the classic form, which only Flask has (D5)",
     r" The classic server-rendered\n\s*form is available below\.", ""),
    ("classic forecast template posts to /predict, Flask only (D5)",
     r"\{# Classic server-rendered flow[^\n]*#\}\n<template id=\"classic-form\">.*?</template>\n\n", ""),
    ("no-JS classic form posts to /predict, Flask only (D5)",
     r"<noscript>\n  <form method=\"post\".*?</noscript>\n\n", ""),
]


def _text(rel):
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_vercel_page_is_the_flask_page_minus_the_allowed_server_parts():
    flask = _text("webapp/templates/workstation.html")
    for why, pattern, repl in ALLOWED:
        flask, n = re.subn(pattern, repl, flask, flags=re.S)
        assert n >= 1, f"allow-list rule matched nothing, remove or fix it: {why}"
        if "url_for" not in pattern:
            assert n == 1, f"allow-list rule matched {n} times: {why}"
    assert "{{" not in flask and "{%" not in flask and "{#" not in flask, "Jinja left outside the allow-list"
    assert flask == _text("public/index.html")


def test_vercel_page_has_no_flask_only_routes():
    pub = _text("public/index.html")
    for route in ('action="/predict"', 'action="/trade', 'action="/login"', 'action="/logout"', 'href="/export'):
        assert route not in pub, f"{route} only exists on Flask and 404s on Vercel (D5)"


def test_dead_root_index_html_is_gone():
    assert not (ROOT / "index.html").exists(), "root index.html is dead code (V24-N5, D4): Vercel serves public/"
