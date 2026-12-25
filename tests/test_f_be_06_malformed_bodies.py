"""Regression tests for F-BE-06: malformed/non-object JSON bodies and scalar type safety on /api/v2/*."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import config
import forecast_service as fs
import market_data
from webapp import api_v2


@pytest.fixture
def v2_env(tmp_path, monkeypatch):
    """Isolated offline Flask test client with CSRF headers and no network/disk leaks."""
    from webapp import app as webapp

    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10_000)
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    api_v2._hits.clear()

    class StubSvc:
        def get_quote(self, sym, force=False):
            now_ts = datetime.now(timezone.utc).isoformat()
            return SimpleNamespace(
                price=150.0,
                freshness="live",
                source_ts=now_ts,
                provider="stub",
                error=None,
                quality_flags=[],
                currency="USD",
                session="REGULAR",
                timezone="America/New_York",
                data_type="realtime",
                to_dict=lambda: {
                    "price": 150.0,
                    "freshness": "live",
                    "source_ts": now_ts,
                    "provider": "stub",
                },
            )

        def get_history(self, sym, period="2y"):
            return {
                "last_bar": "2026-11-30",
                "bars": [
                    {"t": f"2026-01-{i + 1:02d}", "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000}
                    for i in range(20)
                ],
            }

    monkeypatch.setattr(market_data, "get_service", lambda: StubSvc())
    client = webapp.app.test_client()
    tok = client.get("/api/v2/meta").get_json()["csrf_token"]
    return client, {"X-CSRF-Token": tok}, tmp_path


@pytest.mark.parametrize("path", [
    "/api/v2/forecast",
    "/api/v2/backtest",
    "/api/v2/forecast/calibrated",
    "/api/v2/backtest/calibrated",
    "/api/v2/ai/test",
    "/api/v2/ai/research",
    "/api/v2/paper/reset",
    "/api/v2/paper/order",
    "/api/v2/auth/login",
])
def test_v2_post_routes_reject_non_object_and_malformed_json(v2_env, path):
    """Non-object JSON bodies ([1,2,3], scalar, null) and malformed JSON return 400 invalid_input, never 500."""
    client, hdr, _ = v2_env
    for raw in (b"{not-json", b"[1, 2, 3]", b'"just-a-string"', b"123", b"null", b"true"):
        resp = client.post(path, data=raw, content_type="application/json", headers=hdr)
        assert resp.status_code == 400, (path, raw, resp.status_code, resp.get_data(as_text=True))
        body = resp.get_json()
        assert body["error"] == "invalid_input", (path, raw, body)


@pytest.mark.parametrize("path", [
    "/api/v2/quote",
    "/api/v2/history",
    "/api/v2/news",
    "/api/v2/risk/size?risk_pct=1&stop_pct=5",
])
def test_symbol_routes_reject_non_dict_and_non_string_symbol(v2_env, path):
    """GET endpoints resolved through _symbol() reject non-object or non-string JSON symbol bodies with 400."""
    client, hdr, _ = v2_env
    for raw in (b"[1]", b"{bad-json", b'{"symbol": 123}', b'{"symbol": ["AAPL"]}'):
        resp = client.get(path, data=raw, content_type="application/json", headers=hdr)
        assert resp.status_code == 400, (path, raw, resp.status_code, resp.get_data(as_text=True))
        assert resp.get_json()["error"] == "invalid_input"


def test_forecast_and_submit_forecast_validate_epochs_period_and_symbol(v2_env, monkeypatch):
    """/api/v2/forecast and forecast_service.submit_forecast reject list/bool/float/out-of-range epochs cleanly."""
    client, hdr, _ = v2_env
    monkeypatch.setattr(fs, "_EXEC", SimpleNamespace(submit=lambda *a, **kw: None))

    for bad_payload in (
        {"symbol": "AAPL", "epochs": []},
        {"symbol": "AAPL", "epochs": True},
        {"symbol": "AAPL", "epochs": False},
        {"symbol": "AAPL", "epochs": 1.5},
        {"symbol": "AAPL", "epochs": "1.5"},
        {"symbol": "AAPL", "epochs": "0"},
        {"symbol": "AAPL", "epochs": "201"},
        {"symbol": 123},
        {"symbol": ["AAPL"]},
        {"symbol": "AAPL", "period": ["2y"]},
        {"symbol": "AAPL", "period": ""},
    ):
        resp = client.post("/api/v2/forecast", json=bad_payload, headers=hdr)
        assert resp.status_code == 400, (bad_payload, resp.status_code, resp.get_data(as_text=True))
        assert resp.get_json()["error"] == "invalid_input"

    ok = client.post("/api/v2/forecast", json={"symbol": "AAPL", "epochs": None}, headers=hdr)
    assert ok.status_code == 202, ok.get_data(as_text=True)
    fs.cancel_job(ok.get_json()["id"])

    with pytest.raises(market_data.InvalidSymbol):
        fs.submit_forecast(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="period"):
        fs.submit_forecast("AAPL", period="")
    for bad_epochs in ([], True, 1.5, "1.5"):
        with pytest.raises(ValueError, match="epochs"):
            fs.submit_forecast("AAPL", "2y", epochs=bad_epochs)


def test_paper_order_and_reset_reject_bool_float_nonfinite_and_bad_types(v2_env):
    """/api/v2/paper/order and /api/v2/paper/reset reject bool/float/non-finite quantities & cash without side effects."""
    client, hdr, tmp_path = v2_env
    paper_path = tmp_path / "paper.json"

    for bad_order in (
        {"symbol": "AAPL", "side": "BUY", "quantity": True, "confirm": True},
        {"symbol": "AAPL", "side": "BUY", "quantity": False, "confirm": True},
        {"symbol": "AAPL", "side": "BUY", "quantity": 1.9, "confirm": True},
        {"symbol": "AAPL", "side": "BUY", "quantity": "1.9", "confirm": True},
        {"symbol": "AAPL", "side": "BUY", "quantity": [], "confirm": True},
        {"symbol": "AAPL", "side": "BUY", "quantity": None, "confirm": True},
        {"symbol": 123, "side": "BUY", "quantity": 1, "confirm": True},
        {"symbol": "AAPL", "side": 123, "quantity": 1, "confirm": True},
    ):
        resp = client.post("/api/v2/paper/order", json=bad_order, headers=hdr)
        assert resp.status_code == 400, (bad_order, resp.status_code, resp.get_data(as_text=True))
        assert resp.get_json()["error"] == "invalid_input"
        assert not paper_path.exists()

    for bad_reset in (
        {"starting_cash": True, "confirm": True},
        {"starting_cash": False, "confirm": True},
        {"starting_cash": "nan", "confirm": True},
        {"starting_cash": "inf", "confirm": True},
        {"starting_cash": [], "confirm": True},
        {"starting_cash": 0, "confirm": True},
    ):
        resp = client.post("/api/v2/paper/reset", json=bad_reset, headers=hdr)
        assert resp.status_code == 400, (bad_reset, resp.status_code, resp.get_data(as_text=True))
        assert resp.get_json()["error"] == "invalid_input"
        assert not paper_path.exists()

    r_ok_reset = client.post("/api/v2/paper/reset", json={"starting_cash": 5000, "confirm": True}, headers=hdr)
    assert r_ok_reset.status_code == 200
    r_ok_order = client.post(
        "/api/v2/paper/order",
        json={"symbol": "AAPL", "side": "BUY", "quantity": 2, "confirm": True},
        headers=hdr,
    )
    assert r_ok_order.status_code == 200
    assert r_ok_order.get_json()["result"]["status"] == "FILLED"


def test_calibrated_ai_and_auth_routes_reject_bad_field_types(v2_env, monkeypatch):
    """Calibrated, AI, and login endpoints validate scalar types cleanly with 400/401/404 instead of 500."""
    client, hdr, _ = v2_env

    for path in ("/api/v2/forecast/calibrated", "/api/v2/backtest/calibrated"):
        r_sym = client.post(path, json={"symbol": 123}, headers=hdr)
        assert r_sym.status_code == 400 and r_sym.get_json()["error"] == "invalid_symbol"

        r_per = client.post(path, json={"symbol": "AAPL", "period": ["2y"]}, headers=hdr)
        assert r_per.status_code == 400 and r_per.get_json()["error"] == "invalid_parameter"

        r_ct = client.post(path, json={"symbol": "AAPL", "conviction_threshold": True}, headers=hdr)
        assert r_ct.status_code == 400 and r_ct.get_json()["error"] == "invalid_parameter"

    r_cap = client.post(
        "/api/v2/backtest/calibrated",
        json={"symbol": "AAPL", "initial_capital": True},
        headers=hdr,
    )
    assert r_cap.status_code == 400 and r_cap.get_json()["error"] == "invalid_parameter"

    for payload in ({"provider": ["openai"]}, {"provider": 123}):
        r_ai_test = client.post("/api/v2/ai/test", json=payload, headers=hdr)
        assert r_ai_test.status_code == 400 and r_ai_test.get_json()["error"] == "invalid_input"

    for payload in ({"key": 123}, {"key": ["k"]}):
        r_ai_res = client.post("/api/v2/ai/research", json=payload, headers=hdr)
        assert r_ai_res.status_code == 400 and r_ai_res.get_json()["error"] == "invalid_input"
    assert client.post("/api/v2/ai/research", json={"key": "missing"}, headers=hdr).status_code == 404

    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin", raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD", "test-pass-123", raising=False)
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD_HASH", "", raising=False)

    for payload in ({"username": 123, "password": "x"}, {"username": "admin", "password": ["bad"]}):
        r_bad_login = client.post("/api/v2/auth/login", json=payload, headers=hdr)
        assert r_bad_login.status_code == 400 and r_bad_login.get_json()["error"] == "invalid_input"

    r_wrong = client.post("/api/v2/auth/login", json={"username": "admin", "password": "wrong"}, headers=hdr)
    assert r_wrong.status_code == 401
    r_good = client.post("/api/v2/auth/login", json={"username": "admin", "password": "test-pass-123"}, headers=hdr)
    assert r_good.status_code == 200 and r_good.get_json()["authenticated"] is True
