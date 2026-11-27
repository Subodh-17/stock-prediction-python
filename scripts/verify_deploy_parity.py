"""
verify_deploy_parity.py -- check that production serves a given release (read-only; GET requests only).

Why: Render deploys `main` from GitHub automatically, but the Vercel project for the static frontend is NOT connected to
the repository (no Vercel check or deployment record exists on any commit), so a push does not update it. A release is
live only when BOTH hosts serve the release commit's files. Deployed bytes are compared with the Git blobs of that commit
(LF line endings), not with the working tree (which may be checked out with CRLF).

    python scripts/verify_deploy_parity.py                 # compare production with HEAD
    python scripts/verify_deploy_parity.py --ref d6f0f6a   # or with a specific commit

Exit code 0 = every file matches and the API answers through both hosts; 1 = a mismatch or an unreachable host.
No credentials are used or needed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.request

VERCEL = "https://stockpredictionpython.vercel.app"
RENDER = "https://stock-prediction-python-api-ga16.onrender.com"
# (host label, URL path, file in the repository at the release commit)
FILES = (
    ("vercel", "/", "public/index.html"),
    ("vercel", "/static/ws.js", "public/static/ws.js"),
    ("vercel", "/static/ws.css", "public/static/ws.css"),
    ("vercel", "/static/theme-init.js", "public/static/theme-init.js"),
    ("render", "/static/ws.js", "webapp/static/ws.js"),
    ("render", "/static/ws.css", "webapp/static/ws.css"),
)


def _get(url: str, timeout: float = 60.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "quant-workstation-release-check", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:            # noqa: S310 - fixed https hosts
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:  # noqa: BLE001
        return 0, str(type(e).__name__).encode()


def _blob(ref: str, path: str) -> bytes:
    return subprocess.run(["git", "show", f"{ref}:{path}"], check=True, capture_output=True).stdout


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--vercel", default=VERCEL)
    ap.add_argument("--render", default=RENDER)
    a = ap.parse_args(argv)
    sha = subprocess.run(["git", "rev-parse", a.ref], check=True, capture_output=True, text=True).stdout.strip()
    hosts = {"vercel": a.vercel.rstrip("/"), "render": a.render.rstrip("/")}
    rows, ok = [], True
    for host, path, repo_path in FILES:
        want = hashlib.sha256(_blob(sha, repo_path)).hexdigest()
        status, body = _get(hosts[host] + path)
        got = hashlib.sha256(body).hexdigest() if status == 200 else None
        match = got == want
        ok &= match
        rows.append({"host": host, "path": path, "http": status, "expected": want[:16], "served": (got or "-")[:16],
                     "match": match})
    for host in hosts:
        status, body = _get(hosts[host] + "/api/v2/meta")
        try:
            api_ok = status == 200 and "api_version" in json.loads(body or b"{}")
        except ValueError:
            api_ok = False
        ok &= api_ok
        rows.append({"host": host, "path": "/api/v2/meta", "http": status, "expected": "200 + api_version",
                     "served": "ok" if api_ok else "-", "match": api_ok})
    print(f"Release {sha[:12]} ({a.ref})")
    for r in rows:
        print(f"  {'OK ' if r['match'] else 'BAD'} {r['host']:7} {r['path']:22} http={r['http']:<3} expected={r['expected']:18} served={r['served']}")
    print("RESULT:", "both hosts serve this release" if ok else "MISMATCH -- see BAD rows")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
