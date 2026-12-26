"""Regression tests for Phase C final-closure defects (2026-12-24)."""
from __future__ import annotations

import json
import math
import os
import secrets
import stat
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fresh_quote(sym: str, price: float, currency: str | None = "USD", freshness: str = "delayed"):
    import market_data
    return market_data.Quote(
        provider="stub",
        symbol=sym,
        exchange="LSE" if sym.endswith(".L") else "US/UNSPECIFIED",
        price=price,
        currency=currency,
        freshness=freshness,
        data_type="delayed" if freshness == "delayed" else freshness,
        delay_seconds=900.0 if freshness == "delayed" else None,
        source_ts=datetime.now(timezone.utc).isoformat() if freshness != "unavailable" else None,
    )


def _iso_stores(monkeypatch, tmp_path: Path):
    import config
    import market_data
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "ps.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "al.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "rs.json"))
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(market_data, "_service", None)


def test_cors_exact_scheme_port_and_no_wildcard_credentials(monkeypatch):
    from webapp.app import app, is_origin_allowed
    prod = "https://stock-prediction-python.vercel.app"
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", prod)
    assert is_origin_allowed(prod, "api.example.com") is True
    assert is_origin_allowed("http://stock-prediction-python.vercel.app", "api.example.com") is False
    assert is_origin_allowed("https://stock-prediction-python.vercel.app:8443", "api.example.com") is False

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://*.example.org")
    assert is_origin_allowed("https://app.example.org", "api.example.com") is True
    assert is_origin_allowed("http://app.example.org", "api.example.com") is False

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "*")
    c = app.test_client()
    r_opt = c.options("/api/health", headers={"Origin": "https://other.example", "Access-Control-Request-Method": "GET"})
    assert r_opt.headers.get("Access-Control-Allow-Origin") == "*"
    assert r_opt.headers.get("Access-Control-Allow-Credentials") is None
    r_get = c.get("/api/health", headers={"Origin": "https://other.example"})
    assert r_get.headers.get("Access-Control-Allow-Origin") == "*"
    assert r_get.headers.get("Access-Control-Allow-Credentials") is None


def test_api_ready_checks_trading_stores_and_leaks_no_paths(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    from webapp.app import app
    c = app.test_client()
    assert c.get("/api/ready").status_code == 200

    # Corrupt paper portfolio -> 503 not_ready with no path leaked
    (tmp_path / "paper.json").write_text("{broken json", encoding="utf-8")
    r = c.get("/api/ready")
    assert r.status_code == 503
    body = r.get_json()
    assert body["status"] == "not_ready"
    assert body["checks"]["saved_data_readable"] is False
    assert str(tmp_path) not in json.dumps(body)


def test_forecast_submit_rejects_string_false_walk_forward(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    import config
    monkeypatch.setattr(config, "is_forecasting_enabled", lambda env=None: True)
    from webapp.app import app
    c = app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    r = c.post(
        "/api/v2/forecast",
        json={"symbol": "AAPL", "period": "2y", "walk_forward": "false"},
        headers={"X-CSRF-Token": tok},
    )
    assert r.status_code == 400
    assert r.get_json()["error"] == "invalid_input"


def test_paper_order_sell_rejects_non_finite_price(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    import market_data
    from trading.brokers.paper_broker import PaperBroker
    PaperBroker(starting_cash=10000.0).place_order("AAPL", "BUY", 2, price=100.0)

    class _NanSvc:
        def get_quote(self, sym, force=False):
            return _fresh_quote(sym, math.nan, "USD", "delayed")

    monkeypatch.setattr(market_data, "_service", _NanSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _NanSvc())
    from webapp.app import app
    c = app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    r = c.post(
        "/api/v2/paper/order",
        json={"symbol": "AAPL", "side": "SELL", "quantity": 1, "confirm": True},
        headers={"X-CSRF-Token": tok},
    )
    assert r.status_code == 409
    assert r.get_json()["error"] == "no_fresh_quote"


def test_partial_stale_equity_withheld_and_unknown_held_currency_blocks_risk_size(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    import market_data
    b_path = tmp_path / "paper.json"
    # 1. Fresh USD holding + stale USD holding -> NO partial equity, NO overstated weights
    b_path.write_text(json.dumps({
        "cash": 5000.0,
        "holdings": {"AAPL": 5, "MSFT": 5},
        "avg_price": {"AAPL": 100.0, "MSFT": 100.0},
    }), encoding="utf-8")

    class _PartialSvc:
        def get_quote(self, sym, force=False):
            if sym == "AAPL":
                return _fresh_quote("AAPL", 100.0, "USD", "delayed")
            return _fresh_quote("MSFT", 100.0, "USD", "stale")

        def get_history(self, sym, period="1y"):
            return {"bars": []}

    monkeypatch.setattr(market_data, "_service", _PartialSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _PartialSvc())
    from webapp.app import app
    c = app.test_client()
    jp = c.get("/api/v2/portfolio").get_json()
    assert jp["incomplete"] is True

    jr = c.get("/api/v2/risk").get_json()
    assert jr["incomplete"] is True
    assert jr["cash_weight_pct"] is None
    assert jr["largest_position_pct"] is None

    rs_partial = c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5")
    assert rs_partial.status_code == 409
    assert rs_partial.get_json()["error"] == "equity_unavailable"

    # 2. Fresh USD holding + unpriced VOD.L (currency None) -> risk/size refuses with 409 unknown_currency
    b_path.write_text(json.dumps({
        "cash": 5000.0,
        "holdings": {"AAPL": 5, "VOD.L": 10},
        "avg_price": {"AAPL": 100.0, "VOD.L": 1.0},
    }), encoding="utf-8")

    class _UnknownHeldSvc:
        def get_quote(self, sym, force=False):
            if sym == "VOD.L":
                return _fresh_quote("VOD.L", 0.0, None, "unavailable")
            return _fresh_quote(sym, 100.0, "USD", "delayed")

    monkeypatch.setattr(market_data, "_service", _UnknownHeldSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _UnknownHeldSvc())
    rs = c.get("/api/v2/risk/size?symbol=AAPL&risk_pct=1&stop_pct=5")
    assert rs.status_code == 409
    assert rs.get_json()["error"] == "unknown_currency"


@pytest.mark.parametrize("path", ["/api/v2/forecast/calibrated", "/api/v2/backtest/calibrated"])
def test_calibrated_routes_do_not_leak_internal_exception_strings(monkeypatch, tmp_path, path):
    _iso_stores(monkeypatch, tmp_path)
    import config
    import data_loader
    import market_data
    monkeypatch.setattr(config, "is_forecasting_enabled", lambda env=None: True)

    class _BoomSvc:
        def get_quote(self, sym, force=False):
            return _fresh_quote(sym, 100.0, "USD", "delayed")

        def get_history(self, sym, period="1y"):
            raise RuntimeError(r"secret internal path C:\private\leak.db")

    monkeypatch.setattr(market_data, "_service", _BoomSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _BoomSvc())
    from webapp.app import app
    c = app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    r = c.post(path, json={"symbol": "AAPL", "period": "1y"}, headers={"X-CSRF-Token": tok})
    assert r.status_code == 500
    assert "leak.db" not in r.get_data(as_text=True) and set(r.get_json()) == {"error", "message"}
    assert c.post(path, json={"symbol": "AAPL", "period": "banana"}, headers={"X-CSRF-Token": tok}).status_code == 400
    monkeypatch.setattr(_BoomSvc, "get_history", lambda *a, **k: (_ for _ in ()).throw(data_loader.InsufficientDataError("too short")))
    r = c.post(path, json={"symbol": "AAPL", "period": "1y"}, headers={"X-CSRF-Token": tok})
    assert (r.status_code, r.get_json()["error"]) == (422, "insufficient_data")
    monkeypatch.setattr(_BoomSvc, "get_history", lambda *a, **k: {"bars": []})
    assert c.post(path, json={"symbol": "AAPL", "period": "1y"}, headers={"X-CSRF-Token": tok}).status_code == 422


def test_release_gate_parse_pytest_summary_with_trailing_lines():
    sys.path.insert(0, str(ROOT / "scripts"))
    import release_gate
    sample = "=== 1773 passed, 14 skipped, 3 warnings in 330.17s (0:05:30) ===\nTOTAL coverage 84%\n"
    parsed = release_gate.parse_pytest_summary(sample)
    assert parsed["passed"] == 1773
    assert parsed["skipped"] == 14
    assert parsed["pytest_reported_seconds"] == pytest.approx(330.17)


def test_package_release_hardening_and_parity_theme_init(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import package_release
    import verify_deploy_parity

    assert package_release.excluded("trade_log.csv") is True
    assert package_release.excluded("foo.bak") is True
    assert package_release.excluded("private.pem") is True
    assert package_release.excluded("docs/manifesto.md") is False

    # Secret scan detects JSON/YAML key style and scrypt hashes
    assert package_release.scan_text("cfg.json", b'{"api_key": "abcdefghijklmnopqrstuvwxyz1234"}')
    assert package_release.scan_text("cfg.txt", b"scrypt:32768:8:1$mysalt$mydigest")

    # Archive member outside TOP/ is caught by verify_archive
    zpath = tmp_path / "bad.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("outside/evil.txt", b"hi")
        z.writestr("stock_prediction_python/../evil.txt", b"hi")
    probs = package_release.verify_archive(str(zpath))
    assert any("outside stock_prediction_python/: outside/evil.txt" in p for p in probs)
    assert any("outside stock_prediction_python/: stock_prediction_python/../evil.txt" in p for p in probs)

    # verify_deploy_parity checks render theme-init.js
    assert ("render", "/static/theme-init.js", "webapp/static/theme-init.js") in verify_deploy_parity.FILES


@pytest.mark.parametrize("name", ["workstation-backup-2026-11-29.json", "workstation-backup-2026-11-29 (1).json",
                                  "docs/workstation-trading-backup-2026-12-24.json", "id_rsa", "cert.p12"])
def test_package_release_leaves_out_downloaded_backups_and_keys(name):
    sys.path.insert(0, str(ROOT / "scripts"))
    import package_release
    assert package_release.excluded(name) is True


def test_package_release_secret_scan_finds_hashes_and_tokens_but_not_ordinary_text():
    sys.path.insert(0, str(ROOT / "scripts"))
    import package_release
    from werkzeug.security import generate_password_hash
    fill = "a1B2" * 10
    for secret in (generate_password_hash("x", method="pbkdf2:sha256:1"), generate_password_hash("x", method="scrypt:1024:8:1"),
                   "sk-" + fill, "sk-proj-" + fill, "github_pat_" + fill, "xoxp-" + fill):
        assert package_release.scan_text("notes.md", f"value {secret} end".encode()), secret[:12]
    for text in ("[Risk](#risk-management-and-position-sizing-rules)", ".disk-usage-and-storage-warning-banner {}"):
        assert package_release.scan_text("notes.md", text.encode()) == [], text


SAVED_FILES = {"PAPER_PORTFOLIO_PATH": ".paper_portfolio.json", "TRADE_LOG_PATH": "outputs/trade_log.csv",
               "LIVE_ORDER_LEDGER_PATH": ".live_order_ledger.json", "AI_MONTHLY_SPEND_PATH": ".ai_monthly_spend.json"}


def _saved_paths(cwd: Path, **env) -> dict:
    clean = {k: v for k, v in os.environ.items() if k not in SAVED_FILES and k != "WORKSTATION_DATA_DIR"}
    out = subprocess.run(
        [sys.executable, "-c", f"import config, json; print(json.dumps({{k: getattr(config, k) for k in {list(SAVED_FILES)}}}))"],
        cwd=cwd, env={**clean, "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1", **env},
        capture_output=True, text=True, check=True, timeout=60)
    return json.loads(out.stdout.splitlines()[-1])


def test_trading_files_follow_the_data_folder_and_survive_a_redeploy(tmp_path):
    disk, old, redeployed = tmp_path / "disk", tmp_path / "old", tmp_path / "redeployed"
    (old / "outputs").mkdir(parents=True)
    redeployed.mkdir()
    for name in SAVED_FILES.values():
        (old / name).write_text("saved " + name)

    paths = _saved_paths(old, WORKSTATION_DATA_DIR=str(disk))
    for key, name in SAVED_FILES.items():
        assert Path(paths[key]) == disk / name and (disk / name).read_text() == "saved " + name
        assert (old / name).read_text() == "saved " + name                     # copied, not moved
        (disk / name).write_text("newer")

    _saved_paths(old, WORKSTATION_DATA_DIR=str(disk))                          # a second start must not bring old data back
    assert _saved_paths(redeployed, WORKSTATION_DATA_DIR=str(disk)) == paths   # new server, same disk
    assert all((disk / name).read_text() == "newer" for name in SAVED_FILES.values())


def test_trading_files_stay_put_without_a_data_folder_and_a_file_setting_wins(tmp_path):
    assert {k: os.path.normpath(p) for k, p in _saved_paths(tmp_path).items()} == \
        {k: os.path.normpath(n) for k, n in SAVED_FILES.items()}
    paths = _saved_paths(tmp_path, WORKSTATION_DATA_DIR=str(tmp_path / "disk"), TRADE_LOG_PATH="elsewhere.csv")
    assert paths["TRADE_LOG_PATH"] == "elsewhere.csv" and not (tmp_path / "disk").exists()


def test_an_interrupted_copy_is_not_mistaken_for_a_finished_one(tmp_path):
    disk, old = tmp_path / "disk", tmp_path / "old"
    disk.mkdir(), old.mkdir()
    (old / ".paper_portfolio.json").write_text("whole file")
    (disk / ".paper_portfolio.json.999.tmp").write_text("whole")               # what a start killed half-way leaves behind
    (disk / ".ai_monthly_spend.json").write_text("already here")
    _saved_paths(old, WORKSTATION_DATA_DIR=str(disk))
    assert (disk / ".paper_portfolio.json").read_text() == "whole file"
    assert (disk / ".ai_monthly_spend.json").read_text() == "already here" and not (disk / ".live_order_ledger.json").exists()


def test_ready_creates_a_missing_folder_and_a_new_user_has_no_files(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path / "not-there-yet")
    from webapp.app import app
    assert app.test_client().get("/api/ready").status_code == 200


def test_slow_storage_delays_ready_but_never_health(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    import portfolio_backup
    monkeypatch.setattr(portfolio_backup, "trading_readable", lambda: time.sleep(0.6) or True)
    from webapp.app import app
    c, took = app.test_client(), {}
    for path in ("/api/health", "/api/ready"):                                 # the host restarts the server on /api/health alone
        t0 = time.perf_counter()
        assert c.get(path).status_code == 200
        took[path] = time.perf_counter() - t0
    assert took["/api/health"] < 0.5 < took["/api/ready"]


def test_ready_with_a_trade_log_too_big_for_a_json_backup(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    import portfolio_backup
    from trading import trade_log
    row = "2026-01-01T00:00:00,AAPL,BUY,paper,paper,,1,,1,1,FILLED,,\r\n"
    (tmp_path / "trades.csv").write_text(",".join(trade_log.FIELDNAMES) + "\r\n" + row * (portfolio_backup.MAX_TRADE_LOG_ROWS + 1), newline="")
    assert portfolio_backup.trading_status()["trade_log"]["error"] == "too_large"
    from webapp.app import app
    assert app.test_client().get("/api/ready").status_code == 200


def test_not_ready_when_the_trade_log_cannot_be_opened(monkeypatch, tmp_path):
    _iso_stores(monkeypatch, tmp_path)
    (tmp_path / "trades.csv").mkdir()
    from webapp.app import app
    r = app.test_client().get("/api/ready")
    assert r.status_code == 503 and r.get_json()["checks"]["saved_data_readable"] is False


@pytest.mark.parametrize("setting", ["PAPER_PORTFOLIO_PATH", "TRADE_LOG_PATH", "LIVE_ORDER_LEDGER_PATH", "AI_MONTHLY_SPEND_PATH",
                                     "RESEARCH_PATH", "ALERTS_PATH", "SCREENER_PRESETS_PATH", "COSMIC_PROFILE_PATH"])
def test_not_ready_when_a_saved_data_folder_cannot_be_written(monkeypatch, tmp_path, setting):
    _iso_stores(monkeypatch, tmp_path)
    import config
    (tmp_path / "a-file").write_text("x")
    monkeypatch.setattr(config, setting, str(tmp_path / "a-file" / "sub" / "saved"))
    from webapp.app import app
    r = app.test_client().get("/api/ready")
    assert r.status_code == 503 and r.get_json()["checks"]["storage_writable"] is False


@pytest.mark.parametrize("path", ["/api/v2/auth/login", "/login"])
def test_a_strangers_wrong_passwords_do_not_lock_out_a_browser_that_signed_in_before(monkeypatch, tmp_path, path):
    """Behind Vercel all visitors can share one address, which is what every test client here does."""
    _iso_stores(monkeypatch, tmp_path)
    import config
    from werkzeug.security import generate_password_hash
    from webapp import api_v2
    from webapp.app import app
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", True)
    monkeypatch.setenv("WEBAPP_ADMIN_PASSWORD_HASH", generate_password_hash("right"))
    monkeypatch.setattr(api_v2, "_hits", type(api_v2._hits)(api_v2._hits.default_factory))

    def sign_in(client, password):
        token = client.get("/api/v2/auth/status").get_json()["csrf_token"]
        return client.post(path, json={"username": "admin", "password": password}, headers={"X-CSRF-Token": token}) \
            if path.startswith("/api") else client.post(path, data={"username": "admin", "password": password, "csrf_token": token})

    owner, stranger, forger = app.test_client(), app.test_client(), app.test_client()
    assert sign_in(owner, "right").status_code in (200, 302)
    assert owner.get_cookie("known_device").http_only
    assert stranger.get_cookie("known_device") is None
    codes = [sign_in(stranger, "wrong").status_code for _ in range(config.WEBAPP_EXPENSIVE_RPM + 1)]
    assert stranger.get_cookie("known_device") is None and codes[-1] == 429

    owner.delete_cookie("session")
    assert sign_in(owner, "right").status_code in (200, 302)
    forger.set_cookie("known_device", "made-up")
    assert sign_in(forger, "wrong").status_code == 429                         # a forged cookie gains nothing
    owner.delete_cookie("session")
    codes = [sign_in(owner, "wrong").status_code for _ in range(config.WEBAPP_EXPENSIVE_RPM + 1)]
    assert codes[-1] == 429                                                    # a known browser is still limited


PROXY_SCRIPT = """
import json, sys, wsgi
LIMIT = 3
seen = {}
@wsgi.app.after_request
def spy(r):
    from flask import request
    seen.update(prefix=request.script_root, scheme=request.scheme)
    return r
def attempt(client, password, **kw):
    kw.setdefault("base_url", "https://api.example.com")
    token = client.get("/api/v2/auth/status", base_url=kw["base_url"]).get_json()["csrf_token"]
    headers = {"X-CSRF-Token": token, **kw.pop("headers", {})}
    return client.post("/api/v2/auth/login", json={"username": "admin", "password": password}, headers=headers, **kw).status_code
new = wsgi.app.test_client
visitor = lambda ip, spoof="": {"X-Forwarded-For": f"{spoof}{ip}"}
out = {}
attacker = new()
out["spoofed"] = [attempt(attacker, "wrong", headers=visitor("203.0.113.9", f"10.0.0.{i}, ")) for i in range(LIMIT + 1)]
out["other_address"] = attempt(new(), sys.argv[1], headers=visitor("198.51.100.7"))
out["same_address_new_browser"] = attempt(new(), sys.argv[1], headers=visitor("203.0.113.9"))
out["no_proxy_header"] = [attempt(new(), "wrong") for _ in range(LIMIT + 1)]
new().get("/api/health", headers={"X-Forwarded-Prefix": "/evil", "X-Forwarded-Proto": "https"})
out["seen"] = dict(seen)
for name, origin in {"own": "https://api.example.com", "http": "http://api.example.com", "port": "https://api.example.com:8443"}.items():
    out[name] = attempt(new(), sys.argv[1], headers={**visitor(f"192.0.2.{len(out)}"), "Origin": origin})
print(json.dumps(out))
"""


def test_production_sign_in_behind_a_proxy(tmp_path):
    """The real production start. Only the address the host's own proxy appended counts; whatever the client put before it does not."""
    from werkzeug.security import generate_password_hash
    password = secrets.token_urlsafe(12)
    clean = {k: v for k, v in os.environ.items() if not k.endswith(("_PATH", "_API_KEY", "_ACCESS_TOKEN"))}
    p = subprocess.run([sys.executable, "-c", PROXY_SCRIPT, password], cwd=tmp_path, capture_output=True, text=True, timeout=120, env={
        **clean, "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1", "FLASK_ENV": "production", "WEBAPP_AUTH_ENABLED": "true",
        "WEBAPP_SECRET_KEY": secrets.token_hex(32), "WEBAPP_ADMIN_PASSWORD_HASH": generate_password_hash(password), "ENABLE_LIVE_TRADING": "false",
        "WEBAPP_EXPENSIVE_RPM": "3", "WORKSTATION_DATA_DIR": str(tmp_path), "OUTPUT_DIR": str(tmp_path), "WARMUP_ON_START": "false", "CORS_ALLOWED_ORIGINS": ""})
    assert p.returncode == 0, p.stderr[-2000:]
    out = json.loads(p.stdout.splitlines()[-1])
    assert out["spoofed"] == [401, 401, 401, 429]                              # a new fake address each time gains nothing
    assert out["other_address"] == 200 and out["same_address_new_browser"] == 429
    assert out["no_proxy_header"] == [401, 401, 401, 429]
    assert out["seen"] == {"prefix": "", "scheme": "https"}
    assert (out["own"], out["http"], out["port"]) == (200, 403, 403)


@pytest.mark.parametrize("allowed, origin, scheme, expected", [
    ("", "https://api.example.com", "https", True),
    ("", "https://api.example.com:443", "https", True),                        # the default port, written out
    ("", "http://api.example.com", "https", False),
    ("", "https://api.example.com", "http", False),
    ("", "https://api.example.com:8443", "https", False),
    ("", "https://api.example.com:0", "https", False),
    ("", "https://api.example.com.evil.net", "https", False),
    ("", "null", "https", False),
    ("*", "null", "https", False),
    ("*", "https://", "https", False),
    ("app.example.org", "https://app.example.org", "https", True),             # no scheme means https
    ("app.example.org", "http://app.example.org", "https", False),
    ("app.example.org", "https://app.example.org:8443", "https", False),
    ("https://*.example.org", "https://a.example.org:8443", "https", False),
    ("https://*.example.org", "https://evilexample.org", "https", False),
    ("*.example.org", "http://a.example.org", "https", False),
    ("https://app.example.org/path", "https://app.example.org", "https", False),   # not an origin: ignored
    (" , ,https://app.example.org", "https://app.example.org", "https", True),
])
def test_an_origin_must_match_scheme_host_and_port(monkeypatch, allowed, origin, scheme, expected):
    from webapp.app import is_origin_allowed
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", allowed)
    assert is_origin_allowed(origin, "api.example.com", scheme) is expected


def test_cors_headers_on_a_credentialed_request(monkeypatch):
    from webapp.app import app
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://app.example.org")
    c = app.test_client()
    good = c.get("/api/health", headers={"Origin": "https://app.example.org"}).headers
    assert good["Access-Control-Allow-Origin"] == "https://app.example.org" and good["Access-Control-Allow-Credentials"] == "true"
    bad = c.get("/api/health", headers={"Origin": "https://app.example.org:8443"}).headers
    assert "Access-Control-Allow-Origin" not in bad and "Access-Control-Allow-Credentials" not in bad
    assert "Origin" in good["Vary"] and "Origin" in bad["Vary"]                # a cache must not hand one site's answer to another


@pytest.mark.parametrize("name", ["/etc/evil", "C:/evil", "stock_prediction_python/C:evil", "stock_prediction_python\\..\\..\\evil",
                                  "stock_prediction_python/a/../../evil", "stock_prediction_python/a\\..\\..\\evil", "stock_prediction_python//evil", "stock_prediction_python/./evil",
                                  "stock_prediction_python/../evil/", "stock_prediction_python-evil/x"])
def test_archive_check_refuses_a_name_that_could_leave_the_folder(tmp_path, name):
    sys.path.insert(0, str(ROOT / "scripts"))
    import package_release
    info = zipfile.ZipInfo("x")
    info.filename = info.orig_filename = name                                  # as an attacker writes it; ZipInfo() would clean it up
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.writestr(info, b"")
    assert any("not a plain file or outside stock_prediction_python/: " in p for p in package_release.verify_archive(str(tmp_path / "a.zip")))


def test_archive_check_refuses_links_and_names_that_differ_only_in_case(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import package_release
    link = zipfile.ZipInfo("stock_prediction_python/link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.writestr(link, "/etc/passwd")
        z.writestr("stock_prediction_python/ok.py", ""), z.writestr("stock_prediction_python/OK.py", "")
    problems = package_release.verify_archive(str(tmp_path / "a.zip"))
    assert any("stock_prediction_python/: stock_prediction_python/link" in p for p in problems)
    assert not any("ok.py" in p and "plain file" in p for p in problems) and "duplicate archive member paths detected" in problems


def test_packager_skips_private_files_in_any_folder_and_letter_case_and_links(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import package_release
    for name in ("keep.py", "docs/Workstation-Backup-2026.JSON", "a/b/trade-log-raw-2026-12-24.csv", "Backups/x.json", "a/.ENV",
                 "docs/Research-RELIANCE_NS-2026-12-24 (1).md", ".vercel/project.json"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    try:
        (tmp_path / "link.py").symlink_to(tmp_path / "keep.py")
    except OSError:
        pass                                                                   # Windows needs a privilege for links; Linux CI covers it
    assert package_release.collect(str(tmp_path)) == ["keep.py"]
