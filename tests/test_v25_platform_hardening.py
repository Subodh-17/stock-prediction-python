"""V25: defects from the production baseline audit (reports/audit/PRODUCTION_TRANSFORMATION_BASELINE.md)."""
import importlib
import json
import logging
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import app as webapp_module  # noqa: E402
import config  # noqa: E402
from tests.offline_market import no_network, offline_market  # noqa: E402,F401

PASSWORD = "test-password-v25"


@pytest.fixture
def client():
    return webapp_module.app.test_client()


@pytest.fixture
def auth(monkeypatch, client):
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "true")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", "")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    return client


def _csrf(client):
    return client.get("/api/v2/auth/status").get_json()["csrf_token"]


def _login(client, next_url="", password=PASSWORD):
    return client.post("/login", data={"username": config.WEBAPP_ADMIN_USERNAME, "password": password,
                                       "next": next_url, "csrf_token": _csrf(client)})


# ------------------------------------------------------------------------------------------------ B-01 open redirect
EVIL = ["https://evil.example/x", "//evil.example", "/\\evil.example", "\\\\evil.example", "/\t/evil.example",
        "/\n/evil.example", " //evil.example", "javascript:alert(1)", "/\x00/evil.example", "evil.example"]


@pytest.mark.parametrize("target", EVIL)
def test_login_never_redirects_off_site(auth, target):
    assert _login(auth, target).headers["Location"] == "/"
    r = auth.get("/login", query_string={"next": target})         # already signed in
    assert (r.status_code, r.headers["Location"]) == (302, "/")


@pytest.mark.parametrize("target", ["/", "/api/v2/meta?x=1", "/trade/confirm"])
def test_login_still_returns_to_a_local_page(auth, target):
    assert _login(auth, target).headers["Location"] == target
    assert auth.get("/login", query_string={"next": target}).headers["Location"] == target


# ----------------------------------------------------------------------------------------- credentials in odd encodings
def test_non_ascii_credentials_are_refused_not_a_server_error(auth, monkeypatch):
    monkeypatch.setattr(config, "WEBAPP_API_KEY", "k" * 32)
    assert auth.get("/api/v2/meta", headers={"X-API-Key": "caf\xe9"}).status_code == 401
    assert _login(auth, password="p\xe4ss").status_code == 401
    r = auth.post("/api/v2/auth/login", json={"username": "admin", "password": "p\xe4ss"}, headers={"X-CSRF-Token": _csrf(auth)})
    assert r.status_code == 401
    _csrf(auth)
    assert auth.post("/logout", data={"csrf_token": "caf\xe9"}).status_code == 403


# ----------------------------------------------------------------------------------------------- B-04 JSON API errors
@pytest.mark.parametrize("method,path,status,code", [
    ("GET", "/api/v2/nope", 404, "not_found"), ("GET", "/api/nope", 404, "not_found"),
    ("GET", "/api/predict", 405, "method_not_allowed")])
def test_api_errors_are_json(client, method, path, status, code):
    r = client.open(path, method=method)
    assert (r.status_code, r.mimetype) == (status, "application/json")
    assert r.get_json()["error"] == code and r.get_json()["message"]


def test_oversized_api_body_is_json_413(client):
    tok = _csrf(client)
    r = client.post("/api/predict", data=b'{"a":"' + b"x" * 300_000 + b'"}', content_type="application/json",
                    headers={"X-CSRF-Token": tok})
    assert (r.status_code, r.mimetype) == (413, "application/json")


def test_an_unexpected_api_failure_is_json_without_details(client, monkeypatch):
    def boom():
        raise RuntimeError("secret detail")
    monkeypatch.setitem(webapp_module.app.view_functions, "api_health", boom)
    monkeypatch.setitem(webapp_module.app.config, "PROPAGATE_EXCEPTIONS", False)
    r = client.get("/api/health")
    assert (r.status_code, r.mimetype) == (500, "application/json")
    assert "secret detail" not in r.get_data(as_text=True) and r.headers["X-Request-ID"]


def test_page_errors_stay_html(client):
    r = client.get("/no-such-page")
    assert (r.status_code, r.mimetype) == (404, "text/html")


# --------------------------------------------------------------------------------------------------- B-05 huge numbers
HUGE = "1" + "0" * 400


@pytest.mark.parametrize("path,body", [
    ("/api/v2/backtest/calibrated", '{"symbol":"AAPL","cost_bps":%s}'),
    ("/api/v2/backtest/calibrated", '{"symbol":"AAPL","initial_capital":%s}'),
    ("/api/v2/predict/calibrated", '{"symbol":"AAPL","conviction_threshold":%s}'),
    ("/api/v2/paper/reset", '{"starting_cash":%s,"confirm":true}'),
    ("/api/v2/paper/order", '{"symbol":"AAPL","side":"BUY","quantity":%s,"confirm":true}')])
def test_a_number_too_large_for_a_float_is_a_client_error(client, path, body, monkeypatch, tmp_path, offline_market):
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setenv("FORECASTING_ENABLED", "true")
    r = client.post(path, data=body % HUGE, content_type="application/json", headers={"X-CSRF-Token": _csrf(client)})
    assert 400 <= r.status_code < 500, r.get_json()
    saved = tmp_path / "paper.json"                       # an order may create the default file, but must not change it
    assert not saved.exists() or not json.loads(saved.read_text())["holdings"]


# ----------------------------------------------------------------------------------------------------- B-06 readiness
def test_ready_when_storage_works(client):
    r = client.get("/api/ready")
    assert r.status_code == 200
    d = r.get_json()
    assert d["status"] == "ready" and all(d["checks"].values())
    assert set(d["checks"]) == {"storage_writable", "saved_data_readable", "sign_in_configured"}


def test_not_ready_when_saved_data_is_damaged_but_still_alive(client):
    with open(config.WATCHLIST_PATH, "w") as f:
        f.write("{broken")
    r = client.get("/api/ready")
    assert r.status_code == 503
    assert r.get_json()["status"] == "not_ready" and r.get_json()["checks"]["saved_data_readable"] is False
    assert client.get("/api/health").status_code == 200


def test_not_ready_when_storage_cannot_be_written(client, monkeypatch, tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(blocker / "sub" / "w.json"))
    r = client.get("/api/ready")
    assert r.status_code == 503 and r.get_json()["checks"]["storage_writable"] is False


def test_not_ready_when_sign_in_is_required_but_impossible(auth, monkeypatch):
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD", "")
    monkeypatch.delenv("WEBAPP_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("WEBAPP_ADMIN_PASSWORD_HASH", raising=False)
    r = auth.get("/api/ready")                                    # public, like /api/health
    assert r.status_code == 503 and r.get_json()["checks"]["sign_in_configured"] is False
    assert str(config.WATCHLIST_PATH) not in r.get_data(as_text=True)


# ------------------------------------------------------------------------------------------ B-07 request ID, access log
def test_every_response_has_a_request_id_and_one_log_line_without_the_query(client):
    seen = []
    handler = logging.Handler()
    handler.emit = lambda rec: seen.append(rec.getMessage())
    logger = logging.getLogger("stockpred.access")
    logger.addHandler(handler)
    try:
        r = client.get("/api/health?token=private-value")
        client.get("/static/ws/core.js").close()
    finally:
        logger.removeHandler(handler)
    rid = r.headers["X-Request-ID"]
    assert len(rid) == 32 and rid != client.get("/api/health").headers["X-Request-ID"]
    assert len(seen) == 1 and rid in seen[0] and "/api/health" in seen[0] and "200" in seen[0]
    assert "private-value" not in seen[0]


@pytest.mark.parametrize("given,kept", [("abc-123_X", True), ("a b", False), ("x" * 65, False), ("<script>", False)])
def test_a_callers_request_id_is_reused_only_if_harmless(client, given, kept):
    assert (client.get("/api/health", headers={"X-Request-ID": given}).headers["X-Request-ID"] == given) is kept


# --------------------------------------------------------------------------------------------------------- B-14 HSTS
def test_hsts_only_in_production(client, monkeypatch):
    assert "Strict-Transport-Security" not in client.get("/api/health").headers
    monkeypatch.setenv("FLASK_ENV", "production")
    assert "max-age=" in client.get("/api/health").headers["Strict-Transport-Security"]


# ------------------------------------------------------------------------------------- B-15 wsgi runs its own checks
@pytest.mark.parametrize("env,message", [
    ({"WEBAPP_SECRET_KEY": ""}, "WEBAPP_SECRET_KEY"),
    ({"WEBAPP_SECRET_KEY": "s" * 40, "WEBAPP_ADMIN_PASSWORD_HASH": "", "WEBAPP_ADMIN_PASSWORD": ""}, "WEBAPP_ADMIN_PASSWORD_HASH")])
def test_importing_wsgi_in_production_refuses_an_unsafe_setup(monkeypatch, env, message):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "true")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delitem(sys.modules, "wsgi", raising=False)
    with pytest.raises(RuntimeError, match=message):
        importlib.import_module("wsgi")


# ---------------------------------------------------------------------------------- release archives hold no user data
def test_a_release_archive_never_contains_saved_user_data():
    from scripts import package_release
    stores = [line.strip() for line in open(os.path.join(ROOT, ".gitignore"), encoding="utf-8")
              if line.startswith(".") and line.strip().endswith(".json") and "*" not in line]
    assert ".cosmic_profile.json" in stores and ".watchlists.json" in stores
    for name in stores:
        assert package_release.excluded(name) and package_release.excluded(name + ".bak"), name
    assert package_release.excluded("backups/workstation-backup.json")
    assert not package_release.excluded("cosmic/profile.py")


# ------------------------------------------------------------------------------------------------------- restore drill
@pytest.mark.parametrize("damage,code,expected", [(False, 0, "PASS: restored into an empty server"), (True, 1, "FAIL: restore answered 400")])
def test_restore_drill_accepts_a_good_backup_and_reports_a_damaged_one(client, tmp_path, damage, code, expected):
    client.post("/api/v2/watchlists", json={"name": "Drill"}, headers={"X-CSRF-Token": _csrf(client)})
    backup = client.get("/api/v2/workstation/backup").get_json()
    assert "Drill" in json.dumps(backup["stores"]["watchlists"])
    if damage:
        backup["stores"]["watchlists"] = {"broken": 1}
    path = tmp_path / "backup.json"
    path.write_text(json.dumps(backup), encoding="utf-8")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "restore_drill.py"), str(path)], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert r.returncode == code and expected in r.stdout, r.stdout + r.stderr[-2000:]


def test_restore_drill_names_what_differs_but_never_shows_values():
    from scripts.restore_drill import differences
    assert differences({"a": [1, {"b": "secret"}]}, {"a": [1, {"b": "other"}]}, "stores") == ["stores.a[1].b differs"]
    assert differences({"a": 1}, {}, "stores") == ["stores.a differs"] and differences([1], [1, 2], "x") == ["x differs"]


# ------------------------------------------------------------------------------------------- every route needs sign-in
PUBLIC = {"/static/<path:filename>", "/login", "/logout", "/api/health", "/api/ready",
          "/api/v2/auth/status", "/api/v2/auth/login", "/api/v2/auth/logout"}


def test_every_route_refuses_an_anonymous_visitor_unless_it_is_listed_as_public(auth):
    """A new route is private until someone adds it to PUBLIC on purpose."""
    checked = 0
    for rule in webapp_module.app.url_map.iter_rules():
        if rule.rule in PUBLIC:
            continue
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            r = auth.open(re.sub(r"<[^>]+>", "x", rule.rule), method=method, json=None if method == "GET" else {})
            to_login = r.status_code == 302 and "/login" in r.headers["Location"]
            assert r.status_code == 401 or to_login, (method, rule.rule, r.status_code)
            checked += 1
    assert checked > 90
