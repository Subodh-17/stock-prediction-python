"""Regression tests for defects found during the independent Antigravity verification pass."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import config
import market_data
import trading.risk_manager as risk_manager
import webapp.app as webapp_app
from models.backtesting import CostModel, RealisticBacktestEngine
from tests.test_v24_p2_remediation import _setup_paper
from tests.v17_helpers import fixture_bars


def test_backtesting_engine_short_gross_return_matches_zero_cost_net_return():
    """Short entries must credit gross_cash (+=), not debit it (-=), so gross_pv stays consistent."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        allow_short=True,
        close_position_at_end=True,
    )
    res = engine.run([1, -1, 0], [100.0, 110.0, 90.0], [105.0, 100.0, 90.0])
    assert res.metrics.net_return_pct == pytest.approx(30.0)
    assert res.metrics.gross_return_pct == pytest.approx(res.metrics.net_return_pct)


def test_backtesting_engine_short_held_to_end_gross_return():
    """Holding a short to end-of-simulation must also keep gross_portfolio_value accurate."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        execution_mode="next_open",
        allow_short=True,
        close_position_at_end=True,
    )
    # Short at 100, close at 80 => +20%
    res = engine.run([-1, -1], [100.0, 90.0], [90.0, 80.0])
    assert res.metrics.net_return_pct == pytest.approx(20.0)
    assert res.metrics.gross_return_pct == pytest.approx(20.0)


@pytest.mark.parametrize("signals", [[1, 0], [1, 1]], ids=["mid_run_exit", "end_of_run_liquidation"])
def test_backtesting_engine_multiday_long_net_pnl_includes_entry_commission(signals):
    """Multi-day long trade net_pnl must reconcile with portfolio equity (including entry commission)."""
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel(commission_bps=10.0),
        execution_mode="next_open",
        close_position_at_end=True,
    )
    res = engine.run(signals, [100.0, 100.0], [100.0, 100.0])
    assert len(res.trades) == 1
    trade = res.trades[0]
    cash_pnl = res.metrics.final_equity - 100000.0
    assert trade.entry_commission > 0
    assert trade.net_pnl == pytest.approx(cash_pnl, abs=1e-6)


def test_backtesting_engine_sortino_uses_all_days_downside_deviation():
    """models/backtesting.py Sortino must divide by RMS shortfall across ALL days (matching backtest.py)."""
    closes = np.tile([100.0, 104.0, 102.0, 106.0, 103.0], 8)
    engine = RealisticBacktestEngine(
        initial_capital=100000.0,
        cost_model=CostModel.zero(),
        risk_free_rate_annual=0.0,
        close_position_at_end=False,
    )
    res = engine.run([1] * len(closes), closes, closes)
    values = res.equity_curve["portfolio_value"].to_numpy(dtype=float)
    daily_returns = np.diff(values) / values[:-1]
    expected = (
        daily_returns.mean()
        / np.sqrt(np.mean(np.minimum(daily_returns, 0.0) ** 2))
        * np.sqrt(252)
    )
    assert res.metrics.sortino_ratio == pytest.approx(expected)


@pytest.mark.parametrize(
    "bad_state,bad_price",
    [
        ({"cash": 10000.0, "holdings": {"AAPL": float("nan")}}, 100.0),
        ({"cash": 10000.0, "holdings": {"AAPL": float("inf")}}, 100.0),
        ({"cash": float("nan"), "holdings": {}}, 100.0),
        ({"cash": 10000.0, "holdings": {}}, float("nan")),
        ({"cash": 10000.0, "holdings": {}}, -5.0),
    ],
)
def test_paper_portfolio_value_fails_closed_on_nonfinite_inputs(bad_state, bad_price):
    """Non-finite cash, holding qty, or price must raise RiskLimitError instead of returning NaN."""
    class FakeBroker:
        state = bad_state

        def get_available_capital(self):
            return self.state["cash"]

    with pytest.raises(risk_manager.RiskLimitError):
        risk_manager.paper_portfolio_value(FakeBroker(), "AAPL", bad_price, {})


def test_calibrated_backtest_handles_duplicate_bar_dates(monkeypatch, tmp_path):
    """Duplicate dates in provider history must not misalign entry_dates_test closes."""
    bars = fixture_bars(160, seed=7, start="2024-01-02")
    dup_row = bars.iloc[[10]]
    bars_with_dup = pd.concat([bars, dup_row]).sample(frac=1.0, random_state=3)

    class Svc:
        def get_quote(self, sym, force=False):
            return market_data.Quote(
                provider="stub", symbol=sym, exchange="US/UNSPECIFIED", price=100.0, currency="USD",
                freshness="delayed", data_type="delayed", delay_seconds=900.0, session="regular",
                timezone="America/New_York", source_ts=datetime.now(timezone.utc).isoformat(),
            )

        def get_history(self, sym, period):
            return {
                "bars": [
                    {"t": str(i)[:10], "o": float(r.Open), "h": float(r.High), "l": float(r.Low), "c": float(r.Close), "v": float(r.Volume)}
                    for i, r in bars_with_dup.iterrows()
                ],
                "provider": "stub",
            }

    _setup_paper(monkeypatch, tmp_path, {"cash": 10000.0, "holdings": {}, "avg_price": {}})
    monkeypatch.setattr(market_data, "_service", Svc())
    monkeypatch.setattr(market_data, "get_service", lambda: Svc())
    monkeypatch.setattr(config, "is_forecasting_enabled", lambda: True)

    c = webapp_app.app.test_client()
    tok = c.get("/api/v2/auth/status").get_json()["csrf_token"]
    r = c.post(
        "/api/v2/backtest/calibrated",
        json={"symbol": "AAPL", "period": "1y", "target_type": "open_to_open"},
        headers={"X-CSRF-Token": tok},
    )
    assert r.status_code == 200, r.get_json()
