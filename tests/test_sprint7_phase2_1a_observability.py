"""Sprint 7 Phase 2 Gate 2.1A regression tests: runtime memory telemetry,
/api/v2/health auth & schema guarantees, no secret leakage, and
auth-compatible deployment parity verification.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]

import config  # noqa: E402
import runtime_telemetry  # noqa: E402


def _enable_prod_auth(monkeypatch, password: str = "StrongObsPass!99"):
    from webapp import api_v2, app as webapp_app

    api_v2._hits.clear()
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin", raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash(password), raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD", "", raising=False)
    return webapp_app, password


def test_runtime_telemetry_reads_live_process_rss_and_valid_schema():
    rss_mb, source = runtime_telemetry.read_process_rss_mb()
    assert isinstance(rss_mb, float) and rss_mb > 5.0
    assert source in {"proc_self_status", "psutil", "win32_working_set"}

    snap = runtime_telemetry.get_runtime_snapshot()
    assert snap["kind"] == "process_point_in_time_snapshot"
    assert snap["read_only"] is True
    assert snap["scope"] == "responding_process_only"
    assert snap["memory_available"] is True
    assert snap["memory_rss_mb"] == rss_mb
    assert snap["memory_source"] == source
    assert isinstance(snap["process_uptime_seconds"], float) and snap["process_uptime_seconds"] >= 0.0
    assert "long-term memory stability" in snap["limitations"]
    assert "readiness" in snap["limitations"]


def test_proc_self_status_parser_reads_vmrss_in_mb(monkeypatch):
    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/self/status":
            return io.StringIO("Name:\tgunicorn\nPid:\t1234\nVmPeak:\t  300000 kB\nVmRSS:\t  231424 kB\n")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    rss_mb = runtime_telemetry._read_proc_self_status_rss_mb()
    assert rss_mb == 226.0

    monkeypatch.setattr(
        runtime_telemetry,
        "_PROBES",
        (("proc_self_status", runtime_telemetry._read_proc_self_status_rss_mb),),
    )
    assert runtime_telemetry.read_process_rss_mb() == (226.0, "proc_self_status")


def test_runtime_telemetry_gracefully_handles_unavailable_and_invalid_probes(monkeypatch):
    monkeypatch.setattr(
        runtime_telemetry,
        "_PROBES",
        (
            ("broken", lambda: (_ for _ in ()).throw(OSError("no /proc/self/status"))),
            ("bool_trap", lambda: True),
            ("nan_trap", lambda: float("nan")),
            ("neg_trap", lambda: -5.0),
            ("none_probe", lambda: None),
        ),
    )
    rss_mb, source = runtime_telemetry.read_process_rss_mb()
    assert rss_mb is None and source == "unavailable"

    snap = runtime_telemetry.get_runtime_snapshot()
    assert snap["memory_available"] is False
    assert snap["memory_rss_mb"] is None
    assert snap["memory_source"] == "unavailable"
    assert snap["read_only"] is True


def test_health_endpoint_auth_schema_and_telemetry_error_isolation(monkeypatch):
    webapp_app, pwd = _enable_prod_auth(monkeypatch)
    anon = webapp_app.app.test_client()

    # Readiness route stays open and strictly minimal (no runtime RSS telemetry). V24 T2b adds only the deployed
    # commit, "unknown" when Render's RENDER_GIT_COMMIT is absent (tests/test_v24_health_commit.py covers the rest).
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    r_ready = anon.get("/api/health")
    assert r_ready.status_code == 200
    assert r_ready.get_json() == {"status": "ok", "service": "stock-prediction-ensemble", "commit": "unknown"}

    # Detailed telemetry health endpoint rejects anonymous requests cleanly.
    r_anon = anon.get("/api/v2/health")
    assert r_anon.status_code == 401
    assert "runtime" not in (r_anon.get_json() or {})

    # Login via CSRF + session grants /api/v2/health telemetry access.
    csrf = anon.get("/api/v2/auth/status").get_json()["csrf_token"]
    r_login = anon.post(
        "/api/v2/auth/login",
        json={"username": "admin", "password": pwd},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_login.status_code == 200

    r_ok = anon.get("/api/v2/health")
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    for required_key in (
        "market_data",
        "ai",
        "performance",
        "runtime",
        "jobs",
        "checkpoints",
        "forecast_cache_entries",
        "news_feeds_configured",
        "verification",
    ):
        assert required_key in body

    rt = body["runtime"]
    assert set(rt.keys()) == {
        "kind",
        "read_only",
        "scope",
        "memory_rss_mb",
        "memory_available",
        "memory_source",
        "process_uptime_seconds",
        "limitations",
    }
    assert rt["kind"] == "process_point_in_time_snapshot"
    assert rt["read_only"] is True
    assert rt["scope"] == "responding_process_only"
    assert rt["memory_available"] is True and isinstance(rt["memory_rss_mb"], float)

    # Telemetry snapshot error must never crash /api/v2/health or leak exception messages.
    monkeypatch.setattr(
        runtime_telemetry,
        "get_runtime_snapshot",
        lambda: (_ for _ in ()).throw(RuntimeError("SENSITIVE_PROBE_FAILURE_DO_NOT_LEAK")),
    )
    r_degraded = anon.get("/api/v2/health")
    assert r_degraded.status_code == 200
    assert "SENSITIVE_PROBE_FAILURE" not in r_degraded.get_data(as_text=True)
    rt_deg = r_degraded.get_json()["runtime"]
    assert rt_deg["memory_available"] is False
    assert rt_deg["memory_rss_mb"] is None
    assert rt_deg["memory_source"] == "unavailable"


def test_health_endpoint_accepts_api_key_and_leaks_zero_secrets_or_pids(monkeypatch):
    webapp_app, _ = _enable_prod_auth(monkeypatch)
    monkeypatch.setattr(config, "WEBAPP_API_KEY", "SecretObsKey_1234567890_ABCDEF", raising=False)
    monkeypatch.setattr(config, "WEBAPP_SECRET_KEY", "SessionSigningSecret_9876543210", raising=False)
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "AIzaSyOBS_LEAK_GUARD_123456789", raising=False)
    monkeypatch.setattr(config, "UPSTOX_API_SECRET", "UpstoxSecret_000011112222", raising=False)

    client = webapp_app.app.test_client()
    assert client.get("/api/v2/health").status_code == 401

    resp = client.get("/api/v2/health", headers={"X-API-Key": "SecretObsKey_1234567890_ABCDEF"})
    assert resp.status_code == 200
    raw_text = resp.get_data(as_text=True)
    for forbidden in (
        "SecretObsKey",
        "SessionSigningSecret",
        "AIzaSyOBS_LEAK_GUARD",
        "UpstoxSecret",
        "StrongObsPass",
        str(ROOT),
        '"pid"',
    ):
        assert forbidden not in raw_text


def test_health_does_not_import_tensorflow_in_clean_subprocess():
    code = f"""
import sys, os
sys.path[:0] = [{str(ROOT / 'webapp')!r}, {str(ROOT)!r}]
os.environ['FLASK_ENV'] = 'production'
os.environ['WEBAPP_SECRET_KEY'] = 'x' * 32
os.environ['WEBAPP_AUTH_ENABLED'] = 'false'
import webapp.app as w
c = w.app.test_client()
r = c.get('/api/v2/health')
assert r.status_code == 200
rt = r.get_json()['runtime']
assert rt['read_only'] is True and rt['kind'] == 'process_point_in_time_snapshot'
assert 'tensorflow' not in sys.modules
assert 'keras' not in sys.modules
print('OK')
"""
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and res.stdout.strip().endswith("OK"), res.stderr + res.stdout


def test_verify_deploy_parity_compatible_with_mandatory_auth_and_catches_false_positives(monkeypatch, capsys):
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import verify_deploy_parity as vdp

    blobs = {
        "public/index.html": b"<html>",
        "public/static/ws.js": b"js",
        "public/static/ws.css": b"css",
        "public/static/theme-init.js": b"ti",
        "webapp/static/ws.js": b"js",
        "webapp/static/ws.css": b"css",
        "webapp/static/theme-init.js": b"ti",
        "public/wake/wake.js": b"wk",
        **{f"{d}/static/cosmic.{e}": b"cz" for d in ("public", "webapp") for e in ("js", "css")},
    }

    def run_check(host_responses, *extra_args):
        def fake_get(url, timeout=60.0):
            host = "vercel" if "vercel.app" in url else "render"
            path = url.split(".app", 1)[-1].split(".com", 1)[-1]
            return host_responses[host][path]

        monkeypatch.setattr(vdp, "_blob", lambda ref, path: blobs[path])
        monkeypatch.setattr(vdp, "_get", fake_get)
        monkeypatch.setattr(vdp.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "f264f875d27d0e99\n"})())
        return vdp.main(["--ref", "HEAD", *extra_args])

    base_host = lambda: {
        "/": (200, b"<html>"),
        "/static/ws.js": (200, b"js"),
        "/static/ws.css": (200, b"css"),
        "/static/theme-init.js": (200, b"ti"),
        "/static/cosmic.js": (200, b"cz"),
        "/static/cosmic.css": (200, b"cz"),
        "/wake/wake.js": (200, b"wk"),
        "/api/health": (200, b'{"status":"ok","service":"stock-prediction-ensemble"}'),
        "/api/v2/auth/status": (200, b'{"auth_enabled":true,"authenticated":false,"csrf_token":"tok123"}'),
        "/api/v2/meta": (401, b'{"error":"unauthorized","message":"Authentication required."}'),
    }

    # 1. Production mandatory auth: 401 on /api/v2/meta passes when /auth/status reports auth_enabled=True
    assert run_check({"vercel": base_host(), "render": base_host()}) == 0
    out = capsys.readouterr().out
    assert "both hosts serve this release" in out and "401 (auth required)" in out

    # 2. Auth bypass false-positive trap: auth_enabled=True yet /api/v2/meta returns 200 -> MUST FAIL
    bypass = {"vercel": base_host(), "render": base_host()}
    bypass["render"]["/api/v2/meta"] = (200, b'{"api_version":"17.0"}')
    assert run_check(bypass) == 1
    assert "MISMATCH" in capsys.readouterr().out

    # 3. Proxy/HTML 401 trap: 401 without JSON {"error":"unauthorized"} -> MUST FAIL
    html_401 = {"vercel": base_host(), "render": base_host()}
    html_401["vercel"]["/api/v2/meta"] = (401, b"<html>Unauthorized proxy page</html>")
    assert run_check(html_401) == 1
    assert "MISMATCH" in capsys.readouterr().out

    # 4. Cross-host auth policy drift: vercel auth=True, render auth=False -> MUST FAIL
    drift = {"vercel": base_host(), "render": base_host()}
    drift["render"]["/api/v2/auth/status"] = (200, b'{"auth_enabled":false,"authenticated":true,"csrf_token":"tok123"}')
    drift["render"]["/api/v2/meta"] = (200, b'{"api_version":"17.0"}')
    assert run_check(drift) == 1
    assert "MISMATCH" in capsys.readouterr().out

    # 5. Broken /api/health readiness probe -> MUST FAIL
    unhealthy = {"vercel": base_host(), "render": base_host()}
    unhealthy["render"]["/api/health"] = (503, b"unavailable")
    assert run_check(unhealthy) == 1
    assert "MISMATCH" in capsys.readouterr().out

    # 6. --require-auth catches accidental production auth downgrade -> MUST FAIL.
    # The same healthy, consistent auth-off deployment passes without the flag, so the failure is the flag's alone.
    auth_off = {"vercel": base_host(), "render": base_host()}
    for h in auth_off.values():
        h["/api/v2/auth/status"] = (200, b'{"auth_enabled":false,"authenticated":true,"csrf_token":"tok123"}')
        h["/api/v2/meta"] = (200, b'{"api_version":"17.0"}')
    assert run_check(auth_off) == 0
    assert "both hosts serve this release" in capsys.readouterr().out

    assert run_check(auth_off, "--require-auth") == 1
    out = capsys.readouterr().out
    assert "MISMATCH" in out
    bad_rows = [line for line in out.splitlines() if line.lstrip().startswith("BAD")]
    assert bad_rows and all("/api/v2/auth/status" in line or "/api/v2/meta" in line for line in bad_rows), out
    assert any("/api/v2/auth/status" in line and "auth=False" in line for line in bad_rows), out

    # 7. --require-auth on a genuinely auth-enforcing deployment -> passes.
    assert run_check({"vercel": base_host(), "render": base_host()}, "--require-auth") == 0
    assert "both hosts serve this release" in capsys.readouterr().out


def test_verify_deploy_parity_http_error_helper_preserves_bounded_body(monkeypatch):
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import verify_deploy_parity as vdp

    err = urllib.error.HTTPError(
        url="https://example.invalid/api/v2/meta",
        code=401,
        msg="Unauthorized",
        hdrs={},
        fp=io.BytesIO(b'{"error":"unauthorized"}'),
    )
    monkeypatch.setattr(vdp.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(err))
    code, body = vdp._get("https://example.invalid/api/v2/meta")
    assert code == 401 and json.loads(body) == {"error": "unauthorized"}
