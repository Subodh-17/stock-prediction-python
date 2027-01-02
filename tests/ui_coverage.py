"""Measures how many lines of the website's scripts the browser tests run: PYTHONPATH=tests pytest -p ui_coverage ...

Uses the browser's own counters. They are read before every navigation and close, because both discard them.
"""
import functools
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from playwright import sync_api

STATIC = Path(__file__).resolve().parent.parent / "public" / "static"
_sessions: dict = {}                                                        # page -> its debugging session
_ran: dict[str, bytearray] = defaultdict(bytearray)                         # script -> 1 for every character that ran


def _watch(page):
    cdp = page.context.new_cdp_session(page)
    cdp.send("Profiler.enable")
    cdp.send("Profiler.startPreciseCoverage", {"callCount": False, "detailed": True})
    _sessions[page] = cdp
    return page


def _collect(pages):
    for page in pages:
        if page not in _sessions or page.is_closed():
            continue
        for script in _sessions[page].send("Profiler.takePreciseCoverage")["result"]:
            path = urlsplit(script["url"]).path
            if not path.startswith("/static/") or not path.endswith(".js"):
                continue
            end = max(r["endOffset"] for f in script["functions"] for r in f["ranges"])
            hit = bytearray(end)
            for function in script["functions"]:                            # outer functions and ranges come first
                for r in function["ranges"]:
                    hit[r["startOffset"]:r["endOffset"]] = bytes([r["count"] > 0]) * (r["endOffset"] - r["startOffset"])
            old = _ran[path[len("/static/"):]]
            old.extend(bytes(max(0, end - len(old))))
            _ran[path[len("/static/"):]] = bytearray(a | b for a, b in zip(old, hit.ljust(len(old), b"\0"), strict=True))


def _before(cls, name, pages):
    original = getattr(cls, name)

    @functools.wraps(original)
    def wrapped(self, *args, **kwargs):
        _collect(pages(self))
        return original(self, *args, **kwargs)
    setattr(cls, name, wrapped)


def pytest_configure():
    for cls in (sync_api.Browser, sync_api.BrowserContext):
        original = cls.new_page
        cls.new_page = lambda self, *a, _original=original, **k: _watch(_original(self, *a, **k))
    for name in ("goto", "reload", "close"):
        _before(sync_api.Page, name, lambda page: [page])
    _before(sync_api.BrowserContext, "close", lambda context: context.pages)
    _before(sync_api.Browser, "close", lambda browser: [p for c in browser.contexts for p in c.pages])


def pytest_terminal_summary(terminalreporter):
    total = ran = 0
    terminalreporter.section("website scripts run by the browser tests")
    for path in sorted(STATIC.rglob("*.js")):
        name = path.relative_to(STATIC).as_posix()
        if "vendor" in name or ".min." in name:
            continue
        hit, at, lines, covered = _ran[name], 0, 0, 0
        for line in path.read_bytes().decode("utf-8").splitlines(keepends=True):
            code = line.strip()
            if code and not code.startswith(("//", "/*", "*")):
                start = at + len(line) - len(line.lstrip())
                lines += 1
                covered += any(hit[start:start + len(code)])
            at += len(line)
        total, ran = total + lines, ran + covered
        terminalreporter.write_line(f"{name:32} {lines:6} lines {100 * covered / max(lines, 1):5.1f}%")
    terminalreporter.write_line(f"{'total':32} {total:6} lines {100 * ran / max(total, 1):5.1f}%")
