"""
verify_deploy_parity.py -- check that production serves a given release (read-only; GET requests only).

Why: the frontend (Vercel) and the API (Render) are deployed separately, so one can be updated without the other. On
2026-12-25 neither was hosted and both addresses below answered 404: replace them when the new hosts exist. A release is
live only when BOTH hosts serve the release commit's files. Deployed bytes are compared with the Git blobs of that commit
(LF line endings), not with the working tree (which may be checked out with CRLF).

    python scripts/verify_deploy_parity.py                 # compare production with HEAD
    python scripts/verify_deploy_parity.py --ref d6f0f6a   # or with a specific commit

Exit code 0 = every file matches, health & auth status agree across both hosts, and `/api/v2/meta` enforces the active auth model (401 when auth is enabled, 200 when disabled); 1 = a mismatch, auth drift, or an unreachable host.
No credentials are used, stored, or printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.request

VERCEL = "https://stock-prediction-python.vercel.app"
RENDER = "https://stock-prediction-python-api-wxbu.onrender.com"
# (host label, URL path, file in the repository at the release commit)
FILES = (
    ("vercel", "/", "public/index.html"),
    ("vercel", "/static/ws.js", "public/static/ws.js"),
    ("vercel", "/static/ws.css", "public/static/ws.css"),
    ("vercel", "/static/theme-init.js", "public/static/theme-init.js"),
    ("vercel", "/static/cosmic.js", "public/static/cosmic.js"),
    ("vercel", "/static/cosmic.css", "public/static/cosmic.css"),
    ("render", "/static/ws.js", "webapp/static/ws.js"),
    ("render", "/static/ws.css", "webapp/static/ws.css"),
    ("render", "/static/theme-init.js", "webapp/static/theme-init.js"),
    ("render", "/static/cosmic.js", "webapp/static/cosmic.js"),
    ("render", "/static/cosmic.css", "webapp/static/cosmic.css"),
)


def _get(url: str, timeout: float = 60.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "quant-workstation-release-check", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:            # noqa: S310 - fixed https hosts
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(65536)
        except Exception:  # noqa: BLE001
            return e.code, b""
    except Exception as e:  # noqa: BLE001
        return 0, str(type(e).__name__).encode()


def _json_dict(body: bytes) -> dict | None:
    try:
        data = json.loads(body or b"")
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _blob(ref: str, path: str) -> bytes:
    return subprocess.run(["git", "show", f"{ref}:{path}"], check=True, capture_output=True).stdout


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--vercel", default=VERCEL)
    ap.add_argument("--render", default=RENDER)
    ap.add_argument("--require-auth", action="store_true",
                    help="fail if /api/v2/auth/status reports auth_enabled=false")
    ap.add_argument("--require-commit", action="store_true",
                    help="fail if /api/health commit does not match git rev-parse --ref")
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
    auth_modes = {}
    for host in hosts:
        h_status, h_body = _get(hosts[host] + "/api/health")
        h_json = _json_dict(h_body)
        h_commit = (h_json or {}).get("commit")
        commit_ok = (not a.require_commit) or (isinstance(h_commit, str) and h_commit == sha)
        h_ok = h_status == 200 and h_json is not None and h_json.get("status") == "ok" and commit_ok
        ok &= h_ok
        served_health = (f"ok ({h_commit[:12]})" if isinstance(h_commit, str) else "ok") if h_ok else (f"commit={h_commit}" if h_commit and not commit_ok else "-")
        rows.append({"host": host, "path": "/api/health", "http": h_status,
                     "expected": f"200 + {sha[:12]}" if a.require_commit else "200 + ok",
                     "served": served_health, "match": h_ok})

        a_status, a_body = _get(hosts[host] + "/api/v2/auth/status")
        a_json = _json_dict(a_body)
        auth_enabled = a_json.get("auth_enabled") if a_json is not None else None
        a_ok = (
            a_status == 200
            and a_json is not None
            and isinstance(auth_enabled, bool)
            and isinstance(a_json.get("authenticated"), bool)
            and isinstance(a_json.get("csrf_token"), str)
            and bool(a_json.get("csrf_token"))
            and (not auth_enabled or a_json.get("authenticated") is False)
            and (not a.require_auth or auth_enabled is True)
        )
        ok &= a_ok
        if a_ok:
            auth_modes[host] = auth_enabled
        rows.append({"host": host, "path": "/api/v2/auth/status", "http": a_status,
                     "expected": "200 + auth=True" if a.require_auth else "200 + auth_status",
                     "served": f"auth={auth_enabled}" if (a_json is not None and isinstance(auth_enabled, bool)) else "-",
                     "match": a_ok})

        m_status, m_body = _get(hosts[host] + "/api/v2/meta")
        m_json = _json_dict(m_body)
        if not a_ok:
            meta_ok = False
            expected_meta = "valid auth_status"
            served_meta = "-"
        elif auth_enabled:
            meta_ok = m_status == 401 and m_json is not None and m_json.get("error") == "unauthorized"
            expected_meta = "401 (auth required)"
            served_meta = "401 unauthorized" if meta_ok else "-"
        else:
            meta_ok = m_status == 200 and m_json is not None and "api_version" in m_json
            expected_meta = "200 + api_version"
            served_meta = "ok" if meta_ok else "-"
        ok &= meta_ok
        rows.append({"host": host, "path": "/api/v2/meta", "http": m_status, "expected": expected_meta,
                     "served": served_meta, "match": meta_ok})
    if len(set(auth_modes.values())) > 1:
        ok = False
        rows.append({"host": "parity", "path": "/api/v2/auth/status", "http": 200, "expected": "same auth_enabled",
                     "served": ",".join(f"{k}={v}" for k, v in sorted(auth_modes.items())), "match": False})
    print(f"Release {sha[:12]} ({a.ref})")
    for r in rows:
        print(f"  {'OK ' if r['match'] else 'BAD'} {r['host']:7} {r['path']:22} http={r['http']:<3} expected={r['expected']:20} served={r['served']}")
    print("RESULT:", "both hosts serve this release" if ok else "MISMATCH -- see BAD rows")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
