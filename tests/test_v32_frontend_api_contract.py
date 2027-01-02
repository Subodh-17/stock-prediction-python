"""Every address the browser code asks for exists in the API, with the method it uses. The website and the API are released separately."""
import re
from pathlib import Path

import pytest
from werkzeug.exceptions import MethodNotAllowed, NotFound

import webapp.app as webapp_app
from tests.ui_source import WS_FILES

STATIC = Path(webapp_app.app.static_folder)
CALL = re.compile(r"\b(api|downloadFrom|apiUrl|fetchT|fetch)\((['`])(/.*?)\2(.*)")


def _calls():
    for path in (*WS_FILES, STATIC / "cosmic.js", STATIC / "job_poll.js"):
        for line in path.read_text(encoding="utf-8").splitlines():
            for m in CALL.finditer(line):
                fn, path, rest = m[1], m[3], m[4]
                path = re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", "1", path.split("?")[0].split("${force")[0])
                path = path if path.startswith("/api/") else "/api/v2" + path
                method = re.match(r"[^;]*?['\"](PUT|DELETE|POST)['\"]", rest)
                yield fn, path, method[1] if method and fn == "api" else None


CALLS = sorted(set(_calls()), key=str)


def test_the_calls_are_found():
    assert len(CALLS) > 60 and {"PUT", "DELETE"} <= {c[2] for c in CALLS}


@pytest.mark.parametrize("fn,path,method", CALLS)
def test_the_api_has_this_address(fn, path, method):
    routes = webapp_app.app.url_map.bind("localhost")
    allowed = []
    for m in [method] if method else ["GET", "POST"]:
        try:
            routes.match(path, method=m)
            allowed.append(m)
        except (NotFound, MethodNotAllowed):
            pass
    assert allowed, f"{method or 'GET/POST'} {path}"
