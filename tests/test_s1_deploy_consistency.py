"""Milestone S-1: deployment consistency across gunicorn workers, and exact CORS origins.

Root causes pinned here:
  1. webapp/app.py falls back to a per-process random Flask secret. Under
     `gunicorn --workers N` (N > 1) each worker signs sessions with a different
     key, so a session (and its CSRF token) issued by one worker is unreadable by
     the next -> intermittent 403 "csrf" on every v2 POST from the bundled UI.
  2. forecast_service.JOBS is a process-local dict, so with N > 1 workers a job
     created on one worker is "not found" when polled on another.
  3. is_origin_allowed() trusted EVERY *.vercel.app origin as soon as any
     configured origin contained "vercel.app" (credentialed CORS).
"""
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------- 1. shared secret

def test_reproduction_sessions_do_not_survive_a_different_secret_key(tmp_path, monkeypatch):
    """Documents the failure mode: what a second worker with its own random key does to the UI."""
    import secrets
    import config
    from webapp.app import app
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    c = app.test_client()
    tok = c.get("/api/v2/meta").get_json()["csrf_token"]
    original = app.secret_key
    try:
        app.secret_key = secrets.token_hex(32)            # "the other worker"
        r = c.post("/api/v2/paper/reset", json={"starting_cash": 10000, "confirm": True},
                   headers={"X-CSRF-Token": tok})
        assert r.status_code == 403 and (r.get_json() or {}).get("error") == "csrf"
    finally:
        app.secret_key = original


@pytest.mark.parametrize("env", [
    {"FLASK_ENV": "production"},
    {"RENDER": "true"},
    {"FLASK_ENV": "production", "WEBAPP_SECRET_KEY": ""},
    {"FLASK_ENV": "production", "WEBAPP_SECRET_KEY": "   "},
    {"RENDER": "true", "WEBAPP_SECRET_KEY": "too-short"},
])
def test_production_refuses_to_start_without_a_strong_shared_secret(env):
    import wsgi
    with pytest.raises(RuntimeError, match="WEBAPP_SECRET_KEY"):
        wsgi.check_production_secret(env)


@pytest.mark.parametrize("env", [
    {},                                                    # local development: random key is fine
    {"WEBAPP_SECRET_KEY": ""},
    {"FLASK_ENV": "production", "WEBAPP_SECRET_KEY": "x" * 32},
    {"RENDER": "true", "WEBAPP_SECRET_KEY": "k" * 64},
])
def test_production_secret_check_accepts_local_dev_and_strong_keys(env):
    import wsgi
    wsgi.check_production_secret(env)                     # must not raise


def test_render_blueprint_generates_a_shared_secret():
    text = (ROOT / "render.yaml").read_text(encoding="utf-8")
    m = re.search(r"-\s*key:\s*WEBAPP_SECRET_KEY\s*\n\s*generateValue:\s*true", text)
    assert m, "render.yaml must declare WEBAPP_SECRET_KEY with generateValue: true"


# --------------------------------------------------------------------------- 2. one process

def _gunicorn_commands():
    yield "render.yaml", re.search(r"startCommand:\s*(.+)", (ROOT / "render.yaml").read_text(encoding="utf-8")).group(1)
    yield "Procfile", (ROOT / "Procfile").read_text(encoding="utf-8").split(":", 1)[1]


@pytest.mark.parametrize("source,cmd", list(_gunicorn_commands()))
def test_gunicorn_runs_exactly_one_worker_process(source, cmd):
    """JOBS, the rate limiter and the quote pool are process-local: more than one worker splits them."""
    assert "gunicorn" in cmd, source
    m = re.search(r"--workers[ =](\d+)", cmd)
    assert m and int(m.group(1)) == 1, f"{source}: expected --workers 1, got: {cmd.strip()}"
    t = re.search(r"--threads[ =](\d+)", cmd)
    assert t and int(t.group(1)) >= 2, f"{source}: expected --threads >= 2 for concurrency, got: {cmd.strip()}"


def test_jobs_created_in_this_process_are_pollable_in_this_process():
    import forecast_service
    from webapp.app import app
    job = {"id": "s1-probe-job", "status": "running", "kind": "probe"}
    with forecast_service._lock:
        forecast_service.JOBS[job["id"]] = job
    try:
        assert forecast_service.get_job("s1-probe-job") is job
        r = app.test_client().get("/api/v2/jobs/s1-probe-job")
        assert r.status_code != 404
    finally:
        with forecast_service._lock:
            forecast_service.JOBS.pop(job["id"], None)


# --------------------------------------------------------------------------- 3. exact origins

PROD = "https://stockpredictionpython.vercel.app"
API_HOST = "stock-prediction-python-api.onrender.com"


@pytest.mark.parametrize("allowed,origin,expected", [
    (PROD, PROD, True),                                          # the real frontend
    (PROD, "https://evil.vercel.app", False),                    # previously True (generic vercel branch)
    (PROD, "https://stockpredictionpython.vercel.app.evil.com", False),
    (PROD + ",https://other.example", "https://attacker-preview.vercel.app", False),
    ("https://*.example.com", "https://app.example.com", True),  # explicit wildcard opt-in still works
    ("https://*.example.com", "https://example.com", True),
    ("https://*.example.com", "https://evilexample.com", False),
    ("", "https://" + API_HOST, True),                           # same host as the request
    ("", "https://evil.vercel.app", False),
])
def test_origin_matching_is_exact_unless_a_wildcard_is_explicitly_configured(monkeypatch, allowed, origin, expected):
    from webapp.app import is_origin_allowed
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", allowed)
    assert is_origin_allowed(origin, API_HOST) is expected


def test_disallowed_vercel_origin_gets_no_credentialed_cors_headers(monkeypatch):
    from webapp.app import app
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", PROD)
    c = app.test_client()
    r = c.options("/api/v2/meta", headers={"Origin": "https://evil.vercel.app",
                                          "Access-Control-Request-Method": "GET"})
    assert r.headers.get("Access-Control-Allow-Origin") != "https://evil.vercel.app"
    assert r.headers.get("Access-Control-Allow-Credentials") is None
    r = c.options("/api/v2/meta", headers={"Origin": PROD, "Access-Control-Request-Method": "GET"})
    assert r.headers.get("Access-Control-Allow-Origin") == PROD


def test_render_blueprint_does_not_trust_every_vercel_app():
    text = (ROOT / "render.yaml").read_text(encoding="utf-8")
    m = re.search(r"key:\s*CORS_ALLOWED_ORIGINS\s*\n\s*value:\s*\"?([^\"\n]+)", text)
    assert m, "CORS_ALLOWED_ORIGINS missing from render.yaml"
    assert "*.vercel.app" not in m.group(1)
