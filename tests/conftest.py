"""Suite-wide safety net: no pytest test may read or write the real live-order ledger or the real watchlist file.

Individual tests still isolate their own trade log / paper portfolio paths; this only guarantees that the
live-order ledger (trading/order_ledger.py, config.LIVE_ORDER_LEDGER_PATH) and the workstation stores (watchlists,
screener presets, alerts, research: config.*_PATH) always point into tmp_path.
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture(autouse=True)
def _isolated_live_order_ledger(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "LIVE_ORDER_LEDGER_PATH", str(tmp_path / "live_order_ledger.json"))
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "watchlists.json"))
    # Sprint 4 stores (presets, alerts) and their legacy-location migration sources, so no test can read or copy a
    # real local file.
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "screener_presets.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "research.json"))          # Sprint 6
    monkeypatch.setattr(config, "COSMIC_PROFILE_PATH", str(tmp_path / "cosmic_profile.json"))
    for name in ("WATCHLIST_LEGACY_PATH", "SCREENER_PRESETS_LEGACY_PATH", "ALERTS_LEGACY_PATH", "RESEARCH_LEGACY_PATH"):
        monkeypatch.setattr(config, name, "")
    from data_sources import upstox_source
    monkeypatch.setattr(upstox_source, "INSTRUMENT_CACHE_PATH", str(tmp_path / "upstox_instruments_cache.json"))
    monkeypatch.setattr(upstox_source, "TOKEN_CACHE_PATH", str(tmp_path / "upstox_token_cache.json"))


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """The limiter counts requests for 60 s, so one test's requests made a later, unrelated test get a 429."""
    api = sys.modules.get("webapp.api_v2")
    if api:
        api._hits.clear()


@pytest.fixture(autouse=True)
def _no_job_outlives_its_test(monkeypatch):
    """Background jobs resolve their compute function when they RUN (e.g. `lambda j: _compute_legacy_predict(p)`), so a
    job still queued when a test's monkeypatches are undone would call the real, networked compute -- this caused
    intermittent blocked yfinance downloads in full offline runs. Depending on `monkeypatch` makes this teardown run
    BEFORE the patches are undone: every job a test created must finish while its fakes are still active.
    forecast_service is only used if a test already imported it (no import-order side effects)."""
    fs = sys.modules.get("forecast_service")
    before = set(fs.JOBS) if fs else set()
    yield
    fs = sys.modules.get("forecast_service")
    if not fs:
        return
    left = [j for jid, j in list(fs.JOBS.items()) if jid not in before and not fs.wait_for(j, 10)]
    assert not left, (f"{len(left)} background job(s) still {sorted({j['status'] for j in left})} 10 s after the test: "
                      f"a test must wait for (or cancel) the jobs it starts")
