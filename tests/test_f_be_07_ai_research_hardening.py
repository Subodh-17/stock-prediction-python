"""Regression tests for F-BE-07: AI research provider error handling, budget reservation, and spend-ledger integrity."""
import json
import math
import os
import threading
from types import SimpleNamespace

import pytest

import config
import forecast_service as fs
import market_data
import news_feed
import research
from webapp import api_v2


def _sample_forecast_payload():
    return {
        "instrument": {"symbol": "AAPL", "yahoo_symbol": "AAPL", "exchange": "NASDAQ"},
        "components": {"lstm": 152.0},
        "final_price": 152.0,
        "pct_change": 1.33,
        "as_of_bar": "2026-11-30",
        "target": {"lstm": "next_close"},
        "interval": {"status": "ok"},
        "evaluation": {"models": [], "period": "2y", "n_obs": 200},
    }


@pytest.fixture
def ai_env(tmp_path, monkeypatch):
    """Isolated offline Flask test environment with temp spend ledger and stubbed market/news/research."""
    from webapp import app as webapp_mod

    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10_000)
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    monkeypatch.setattr(config, "AI_MONTHLY_BUDGET_USD", 50.0)

    spend_path = tmp_path / "ai_monthly_spend.json"
    monkeypatch.setattr(api_v2, "_AI_MONTHLY_SPEND_FILE", str(spend_path))
    api_v2._hits.clear()
    with api_v2._spend_lock:
        api_v2._active_ai_reservations.clear()

    class StubMarket:
        def __init__(self, quote_exc=None, hist_exc=None):
            self.quote_exc = quote_exc
            self.hist_exc = hist_exc

        def get_quote(self, sym):
            if self.quote_exc:
                raise self.quote_exc
            return SimpleNamespace(
                price=150.0,
                freshness="live",
                source_ts="2026-12-01T00:00:00Z",
                provider="stub",
                currency="USD",
                to_dict=lambda: {
                    "price": 150.0,
                    "freshness": "live",
                    "source_ts": "2026-12-01T00:00:00Z",
                    "provider": "stub",
                    "currency": "USD",
                },
            )

        def get_history(self, sym, period="1y"):
            if self.hist_exc:
                raise self.hist_exc
            return {
                "bars": [
                    {"t": f"2026-01-{i + 1:02d}", "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000}
                    for i in range(30)
                ]
            }

    stub_market = StubMarket()
    monkeypatch.setattr(market_data, "get_service", lambda: stub_market)
    monkeypatch.setattr(news_feed, "get_news", lambda sym: {"status": "not_configured", "items": [], "errors": []})

    keys = [f"test-fbe07-k{i}" for i in range(10)]
    for k in keys:
        fs._RESULTS[k] = {"payload": _sample_forecast_payload()}
    try:
        client = webapp_mod.app.test_client()
        tok = client.get("/api/v2/meta").get_json()["csrf_token"]
        yield SimpleNamespace(
            app=webapp_mod.app,
            client=client,
            hdr={"X-CSRF-Token": tok},
            spend_path=spend_path,
            keys=keys,
            StubMarket=StubMarket,
            set_market=lambda m: monkeypatch.setattr(market_data, "get_service", lambda: m),
        )
    finally:
        for k in keys:
            fs._RESULTS.pop(k, None)
        with api_v2._spend_lock:
            api_v2._active_ai_reservations.clear()


def test_budget_reservation_blocks_concurrent_oversubscription(ai_env, monkeypatch):
    """Under a $0.02 cap, concurrent callers cannot oversubscribe via TOCTOU before LLM execution."""
    monkeypatch.setattr(config, "AI_MONTHLY_BUDGET_USD", 0.02)
    entered = threading.Event()
    proceed = threading.Event()
    calls = []

    def slow_generate(pack, force=False):
        calls.append(force)
        entered.set()
        assert proceed.wait(timeout=5)
        return {"status": "ok", "from_cache": False, "commentary": {"summary": "stub summary"}}

    monkeypatch.setattr(research, "generate", slow_generate)

    first_out = {}

    def first_worker():
        c = ai_env.app.test_client()
        with c.session_transaction() as s:
            s["csrf_token"] = "t0"
        r = c.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers={"X-CSRF-Token": "t0"})
        first_out["status"] = r.status_code

    t0 = threading.Thread(target=first_worker, daemon=True)
    t0.start()
    assert entered.wait(timeout=5)

    barrier = threading.Barrier(4)
    contender_statuses = []

    def contender(idx):
        c = ai_env.app.test_client()
        with c.session_transaction() as s:
            s["csrf_token"] = f"tc{idx}"
        barrier.wait(timeout=5)
        r = c.post("/api/v2/ai/research", json={"key": ai_env.keys[idx + 1]}, headers={"X-CSRF-Token": f"tc{idx}"})
        contender_statuses.append(r.status_code)

    contenders = [threading.Thread(target=contender, args=(i,), daemon=True) for i in range(4)]
    for t in contenders:
        t.start()
    for t in contenders:
        t.join(timeout=10)

    assert contender_statuses == [429, 429, 429, 429]
    proceed.set()
    t0.join(timeout=10)

    assert first_out["status"] == 200
    assert len(calls) == 1
    assert ai_env.spend_path.exists()
    assert api_env_spend(ai_env.spend_path) == pytest.approx(0.02)
    with api_v2._spend_lock:
        assert not api_v2._active_ai_reservations


def api_env_spend(spend_path):
    data = json.loads(spend_path.read_text(encoding="utf-8"))
    return data[api_v2._get_current_month_key()]


def test_budget_concurrent_barrier_burst_strictly_respects_cap(ai_env, monkeypatch):
    """Barrier-synchronized 6-thread burst with $0.04 cap allows at most 2 billable executions ($0.04)."""
    monkeypatch.setattr(config, "AI_MONTHLY_BUDGET_USD", 0.04)
    start_gate = threading.Barrier(6)
    llm_gate = threading.Barrier(2)
    calls = []
    calls_lock = threading.Lock()
    statuses = []

    def gen(pack, force=False):
        with calls_lock:
            calls.append(1)
        llm_gate.wait(timeout=5)
        return {"status": "ok", "from_cache": False, "commentary": {"summary": "ok"}}

    monkeypatch.setattr(research, "generate", gen)

    def worker(i):
        c = ai_env.app.test_client()
        with c.session_transaction() as s:
            s["csrf_token"] = f"b{i}"
        start_gate.wait(timeout=5)
        r = c.post("/api/v2/ai/research", json={"key": ai_env.keys[i]}, headers={"X-CSRF-Token": f"b{i}"})
        statuses.append(r.status_code)

    ts = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)

    assert sorted(statuses) == [200, 200, 429, 429, 429, 429]
    assert len(calls) == 2
    assert api_env_spend(ai_env.spend_path) == pytest.approx(0.04)
    with api_v2._spend_lock:
        assert not api_v2._active_ai_reservations


def test_reservation_releases_on_cache_hit_failure_and_exceptions(ai_env, monkeypatch):
    """Cache hits, unavailable responses, LLM exceptions, and market-data errors release reservations cleanly."""
    monkeypatch.setattr(config, "AI_MONTHLY_BUDGET_USD", 0.02)

    # 1. Cache hit -> releases without disk spend
    monkeypatch.setattr(research, "generate", lambda pack, force=False: {"status": "ok", "from_cache": True, "commentary": {"summary": "cached"}})
    r_cache = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r_cache.status_code == 200 and r_cache.get_json()["from_cache"] is True
    assert not ai_env.spend_path.exists()

    # 2. Provider unavailable -> releases without disk spend
    monkeypatch.setattr(research, "generate", lambda pack, force=False: {"status": "unavailable", "from_cache": False, "reason": "cooldown"})
    r_unavail = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r_unavail.status_code == 200 and r_unavail.get_json()["status"] == "unavailable"
    assert not ai_env.spend_path.exists()

    # 3. research.generate raises -> 502 + releases
    monkeypatch.setattr(research, "generate", lambda pack, force=False: (_ for _ in ()).throw(RuntimeError("boom")))
    r_err = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r_err.status_code == 502 and r_err.get_json()["error"] == "ai_failure"
    assert not ai_env.spend_path.exists()

    # 4. Market-data exception -> 502/429 + releases
    ai_env.set_market(ai_env.StubMarket(quote_exc=market_data.ProviderError("down")))
    r_md = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r_md.status_code == 502 and r_md.get_json()["error"] == "data_unavailable"
    assert not ai_env.spend_path.exists()

    # 5. Reservation budget was NOT leaked: genuine uncached call still succeeds
    ai_env.set_market(ai_env.StubMarket())
    monkeypatch.setattr(research, "generate", lambda pack, force=False: {"status": "ok", "from_cache": False, "commentary": {"summary": "live"}})
    r_ok = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r_ok.status_code == 200 and api_env_spend(ai_env.spend_path) == pytest.approx(0.02)
    with api_v2._spend_lock:
        assert not api_v2._active_ai_reservations


def test_reservation_handle_idempotency_no_double_commit_or_double_release(ai_env):
    """Reservation handle cannot double-commit or double-release."""
    allowed, _eff, handle = api_v2._reserve_ai_budget(0.02)
    assert allowed and handle is not None
    assert api_v2._commit_ai_spend(handle, 0.02) == pytest.approx(0.02)
    # Second commit with stale handle does NOT double charge
    assert api_v2._commit_ai_spend(handle, 0.02) == pytest.approx(0.02)
    assert api_env_spend(ai_env.spend_path) == pytest.approx(0.02)
    # Releasing twice is a safe no-op
    api_v2._release_ai_reservation(handle)
    api_v2._release_ai_reservation(handle)
    with api_v2._spend_lock:
        assert not api_v2._active_ai_reservations


@pytest.mark.parametrize("exc_factory, expected_status, expected_code", [
    (lambda: market_data.ProviderError("quote service down sk-proj-secret12345678"), 502, "data_unavailable"),
    (lambda: market_data.RateLimited("429 throttle Bearer topsecret_token_9999"), 429, "rate_limited"),
])
def test_provider_error_and_rate_limit_mapping_and_secret_redaction(ai_env, monkeypatch, exc_factory, expected_status, expected_code):
    """ProviderError (502), RateLimited (429), and AI failure (502) map cleanly and redact secrets."""
    secret = "sk-ant-testsecretkey12345678"
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", secret)

    # Quote failure
    ai_env.set_market(ai_env.StubMarket(quote_exc=exc_factory()))
    rq = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert rq.status_code == expected_status
    bq = rq.get_json()
    assert bq["error"] == expected_code
    assert "sk-proj-secret12345678" not in bq["message"] and "topsecret_token_9999" not in bq["message"]

    # History failure
    ai_env.set_market(ai_env.StubMarket(hist_exc=exc_factory()))
    rh = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert rh.status_code == expected_status and rh.get_json()["error"] == expected_code

    # Research exception redaction
    ai_env.set_market(ai_env.StubMarket())
    monkeypatch.setattr(research, "generate", lambda pack, force=False: (_ for _ in ()).throw(RuntimeError(f"upstream failed with {secret}")))
    ra = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert ra.status_code == 502
    ba = ra.get_json()
    assert ba["error"] == "ai_failure"
    assert secret not in ba["message"] and "[REDACTED]" in ba["message"]


@pytest.mark.parametrize("raw_bytes", [
    b"{corrupt-json",
    b"[]",
    b"null",
    b"123",
    b'{"2026-13": 0.02}',
    b'{"bad-key": 0.02}',
    b'{"2026-12": null}',
    b'{"2026-12": "corrupt"}',
    b'{"2026-12": true}',
    b'{"2026-12": -0.5}',
    b'{"2026-12": NaN}',
    b'{"2026-12": Infinity}',
])
def test_corrupt_and_nonfinite_spend_ledger_fails_closed_without_erasing(ai_env, monkeypatch, raw_bytes):
    """Malformed, non-dict, invalid-month/type, negative, and NaN/Inf spend files fail closed and remain untouched."""
    monkeypatch.setattr(config, "AI_MONTHLY_BUDGET_USD", 0.02)
    ai_env.spend_path.write_bytes(raw_bytes)
    called = []
    monkeypatch.setattr(research, "generate", lambda pack, force=False: (called.append(1), {"status": "ok", "from_cache": False})[1])

    r = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r.status_code == 500
    body = r.get_json()
    json.dumps(body, allow_nan=False)
    assert body["error"] == "spend_ledger_error"
    assert called == []
    assert ai_env.spend_path.read_bytes() == raw_bytes


def test_concurrent_ledger_commits_and_atomic_replace_failure_safety(ai_env, monkeypatch):
    """Concurrent ledger writes never lose updates, and os.replace failure cleans up temp files safely."""
    # Concurrent 8 threads x 10 commits = 80 * 0.02 = 1.60
    barrier = threading.Barrier(8)
    errs = []

    def writer():
        try:
            barrier.wait(timeout=5)
            for _ in range(10):
                api_v2._record_ai_spend(0.02)
        except BaseException as e:
            errs.append(e)

    ts = [threading.Thread(target=writer, daemon=True) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=15)
    assert errs == []
    before_bytes = ai_env.spend_path.read_bytes()
    assert api_env_spend(ai_env.spend_path) == pytest.approx(1.60)

    # Atomic replace failure preserves existing ledger bytes, cleans .tmp files, and releases reservation
    monkeypatch.setattr(api_v2, "_SPEND_REPLACE_RETRY_DELAYS", (0.0,))
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked")))
    monkeypatch.setattr(research, "generate", lambda pack, force=False: {"status": "ok", "from_cache": False, "commentary": {"summary": "ok"}})

    r = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    assert r.status_code == 500 and r.get_json()["error"] == "spend_ledger_error"
    assert ai_env.spend_path.read_bytes() == before_bytes
    leftovers = [p.name for p in ai_env.spend_path.parent.iterdir() if p.name.startswith(ai_env.spend_path.name) and p.name != ai_env.spend_path.name]
    assert leftovers == []
    with api_v2._spend_lock:
        assert not api_v2._active_ai_reservations


def test_strict_force_boolean_and_valid_compatibility(ai_env, monkeypatch):
    """Ambiguous non-boolean `force` values fail with 400; valid bool/omitted force preserves expected behavior."""
    seen_force = []
    monkeypatch.setattr(
        research,
        "generate",
        lambda pack, force=False: (
            seen_force.append(force),
            {"status": "ok", "from_cache": not force, "commentary": {"summary": "valid"}, "news": []},
        )[1],
    )

    for bad_force in ("false", "true", 1, 0, [], {}):
        r = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0], "force": bad_force}, headers=ai_env.hdr)
        assert r.status_code == 400 and r.get_json()["error"] == "invalid_input"
    assert seen_force == []

    # Valid omitted / None / False / True
    r1 = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0]}, headers=ai_env.hdr)
    r2 = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0], "force": None}, headers=ai_env.hdr)
    r3 = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0], "force": False}, headers=ai_env.hdr)
    r4 = ai_env.client.post("/api/v2/ai/research", json={"key": ai_env.keys[0], "force": True}, headers=ai_env.hdr)
    for r in (r1, r2, r3, r4):
        assert r.status_code == 200
        body = r.get_json()
        json.dumps(body, allow_nan=False)
        assert "news_items" in body and body["commentary"]["summary"] == "valid"

    assert seen_force == [False, False, False, True]
    assert api_env_spend(ai_env.spend_path) == pytest.approx(0.02)
