"""Suite-wide safety net: no pytest test may read or write the real live-order ledger.

Individual tests still isolate their own trade log / paper portfolio paths; this only guarantees that the
live-order ledger (trading/order_ledger.py, config.LIVE_ORDER_LEDGER_PATH) always points into tmp_path.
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
