"""V24 BE-01 (T5/T6): Dynamic POST route fuzzer & malformed payload hardening across app.url_map."""
import json
from unittest.mock import patch

import market_data
import webapp.api_v2 as api_v2
import webapp.app as webapp_app


def _sample_url(rule_str: str) -> str:
    return (
        rule_str.replace("<aid>", "fake-aid")
        .replace("<pid>", "fake-pid")
        .replace("<wid>", "fake-wid")
        .replace("<job_id>", "fake-job")
    )


MALFORMED_VALUES = [
    ["list"],
    {"nested": "dict"},
    12345,
    -1.5,
    float("nan"),
    True,
    False,
    None,
    "x" * 10000,
]


def test_t5_api_backtest_rejects_non_string_model_and_weighting_mode(monkeypatch, tmp_path):
    import config
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    c = webapp_app.app.test_client()

    for bad in (["lr"], {"m": "lr"}, 123, True, False):
        r = c.post("/api/backtest", json={"ticker": "AAPL", "model": bad})
        assert r.status_code == 400
        assert r.get_json()["error"] == "invalid_model"

    for bad in (["auto"], {"w": "auto"}, 99, True, False):
        r = c.post("/api/backtest", json={"ticker": "AAPL", "weighting_mode": bad})
        assert r.status_code == 400
        assert r.get_json()["error"] == "invalid_weighting_mode"


def test_t6_every_post_route_from_url_map_never_returns_500_on_malformed_inputs(monkeypatch, tmp_path):
    import config
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp_path / "live.json"))
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "watchlists.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "presets.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "research.json"))
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    monkeypatch.setattr(config, "LEGACY_PREDICT_WAIT_SECONDS", 0.01)
    api_v2._hits.clear()

    class _FastSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=100.0, currency="USD", freshness="delayed")

    monkeypatch.setattr(market_data, "_service", _FastSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _FastSvc())

    # Stub background job launchers so malformed fuzzing tests input validation/serialization, never slow ML training
    fake_job = {"id": "fuzz-job", "status": "queued", "stage": "queued", "kind": "forecast", "result_key": None, "error": None, "error_code": None, "http_status": 200}
    monkeypatch.setattr(webapp_app.forecast_service, "submit_task", lambda *a, **k: fake_job)
    monkeypatch.setattr(webapp_app.forecast_service, "wait_for", lambda *a, **k: False)
    monkeypatch.setattr(webapp_app.forecast_service, "submit_forecast", lambda *a, **k: fake_job)

    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    with c.session_transaction() as sess:
        sess["csrf_token"] = tok
    headers = {"X-CSRF-Token": tok}

    post_routes = sorted(
        {_sample_url(str(r)) for r in webapp_app.app.url_map.iter_rules() if "POST" in (r.methods or ())}
    )
    assert len(post_routes) >= 30

    common_fields = (
        "symbol", "ticker", "period", "epochs", "source", "model", "weighting_mode",
        "key", "side", "quantity", "starting_cash", "confirm", "condition",
        "target_price", "target", "frequency", "name", "provider", "payload",
        "async", "walk_forward", "filters", "symbols", "content", "title",
        "mode", "broker", "operator_secret", "token", "confirmation_phrase", "password",
    )

    for route in post_routes:
        # 1. Invalid / broken raw payloads and non-object JSON top-level types
        for raw_body, ctype in [
            (b"{not-json", "application/json"),
            (b"\xff\xfe", "application/json"),
            (b"[1, 2, 3]", "application/json"),
            (b"12345", "application/json"),
            (b"null", "application/json"),
            (b"true", "application/json"),
            (b"", "application/json"),
        ]:
            r = c.post(route, data=raw_body, content_type=ctype, headers=headers)
            assert r.status_code != 500 and (r.status_code < 500 or r.status_code == 503), (
                f"{route} returned {r.status_code} on raw {raw_body!r}: {r.get_data(as_text=True)[:200]}"
            )

        # 2. Malformed field values (never 500)
        for idx, bad_val in enumerate(MALFORMED_VALUES):
            if isinstance(bad_val, float) and bad_val != bad_val:  # NaN JSON test
                payload_bytes = ('{"symbol": NaN, "quantity": NaN, "epochs": NaN}').encode("utf-8")
                r = c.post(route, data=payload_bytes, content_type="application/json", headers=headers)
            else:
                body = {k: bad_val for k in common_fields[idx::3]}
                r = c.post(route, json=body, headers=headers)
            assert r.status_code != 500 and (r.status_code < 500 or r.status_code == 503), (
                f"{route} returned {r.status_code} on bad={bad_val!r}: {r.get_data(as_text=True)[:200]}"
            )


def test_t6_single_field_mutations_with_valid_context_never_return_500(monkeypatch, tmp_path):
    """Mutate one field at a time over valid sibling fields so deeper parsers/serializers cannot hide behind an earlier 400."""
    import config
    monkeypatch.setattr(config, "ENABLE_LIVE_TRADING", False)
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "watchlists.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "presets.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "research.json"))
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    monkeypatch.setattr(config, "LEGACY_PREDICT_WAIT_SECONDS", 0.01)
    api_v2._hits.clear()

    class _FastSvc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=100.0, currency="USD", freshness="delayed")

    monkeypatch.setattr(market_data, "_service", _FastSvc())
    monkeypatch.setattr(market_data, "get_service", lambda: _FastSvc())
    fake_job = {"id": "fuzz-job-2", "status": "queued", "stage": "queued", "kind": "forecast", "result_key": None, "error": None, "error_code": None, "http_status": 200}
    monkeypatch.setattr(webapp_app.forecast_service, "submit_task", lambda *a, **k: fake_job)
    monkeypatch.setattr(webapp_app.forecast_service, "wait_for", lambda *a, **k: False)
    monkeypatch.setattr(webapp_app.forecast_service, "submit_forecast", lambda *a, **k: fake_job)

    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    headers = {"X-CSRF-Token": tok}

    targeted = [
        ("/api/predict", {"ticker": "AAPL", "period": "1y", "epochs": 2, "source": "auto"}, ("ticker", "period", "epochs", "source", "async", "skip_llm", "walk_forward", "dynamic_weights", "for_backtest")),
        ("/api/signal", {"ticker": "AAPL", "period": "1y", "epochs": 2}, ("ticker", "period", "epochs", "async")),
        ("/api/backtest", {"ticker": "AAPL", "period": "1y", "epochs": 2, "model": "ensemble", "weighting_mode": "auto"}, ("ticker", "period", "epochs", "model", "weighting_mode", "dynamic_weights", "async")),
        ("/api/v2/forecast", {"symbol": "AAPL", "period": "1y", "epochs": 2}, ("symbol", "period", "epochs", "walk_forward")),
        ("/api/v2/forecast/calibrated", {"symbol": "AAPL", "period": "1y"}, ("symbol", "period", "horizon", "days")),
        ("/api/v2/backtest", {"symbol": "AAPL", "period": "1y", "model": "ensemble", "weighting_mode": "auto"}, ("symbol", "period", "key", "model", "weighting_mode", "initial_capital", "transaction_cost_bps", "slippage_bps")),
        ("/api/v2/backtest/calibrated", {"symbol": "AAPL", "period": "1y"}, ("symbol", "period", "horizon", "initial_capital")),
        ("/api/v2/paper/order", {"symbol": "AAPL", "side": "BUY", "quantity": 1, "confirm": True}, ("symbol", "side", "quantity", "confirm")),
        ("/api/v2/paper/reset", {"starting_cash": 10000, "confirm": True}, ("starting_cash", "confirm")),
        ("/api/v2/screener/scan", {"universe": ["AAPL"], "filters": {}}, ("universe", "filters", "preset_id")),
        ("/api/v2/workstation/restore", {"format": "workstation-backup", "version": 2, "contents": {}}, ("format", "version", "contents", "stores", "portfolio")),
        ("/api/v2/alerts", {"symbol": "AAPL", "condition": "above", "target_price": 150.0, "frequency": "once"}, ("symbol", "condition", "target_price", "frequency", "note")),
        ("/api/v2/watchlists", {"name": "Tech"}, ("name", "symbols")),
    ]
    for route, base, fields in targeted:
        for f in fields:
            for bad_val in (["x"], {"k": 1}, 999, -5.5, True, False, None, "z" * 5000):
                payload = dict(base)
                payload[f] = bad_val
                r = c.post(route, json=payload, headers=headers)
                assert r.status_code != 500 and (r.status_code < 500 or r.status_code == 503), (
                    f"{route} returned {r.status_code} when {f}={bad_val!r}: {r.get_data(as_text=True)[:200]}"
                )
