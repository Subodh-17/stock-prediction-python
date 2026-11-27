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
    for name in ("WATCHLIST_LEGACY_PATH", "SCREENER_PRESETS_LEGACY_PATH", "ALERTS_LEGACY_PATH", "RESEARCH_LEGACY_PATH"):
        monkeypatch.setattr(config, name, "")
