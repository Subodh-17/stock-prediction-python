"""Regression: V19 (and the original engine) left the ENTRY fee out of trade-level P&L, so the ledger, win rate, profit factor and
average trade return were flattered. Trade P&L must reconcile with the equity curve. Synthetic paths, tests only."""
import numpy as np
import pytest

import backtest as bt

DATES = [f"2026-01-{i:02d}" for i in range(1, 6)]


def flat_round_trip(cost):
    # flat price; BUY on day 1, SELL on day 3
    return bt.run_backtest(DATES, [100.0] * 5, [100, 101, 101, 99, 99], initial_capital=1000, transaction_cost_pct=cost,
                           buy_threshold_pct=0.5, sell_threshold_pct=-0.5)


def test_trade_pnl_includes_the_entry_fee_and_equals_the_equity_change():
    r = flat_round_trip(1.0)
    sells = [t for t in r.trades if t.action == "SELL"]
    assert len(sells) == 1
    assert sells[0].pnl == pytest.approx(-19.9) and sells[0].pnl == pytest.approx(r.final_portfolio_value - 1000)
    assert r.total_transaction_costs == pytest.approx(19.9)
    assert r.avg_trade_return_pct == pytest.approx(-1.99, abs=0.01)                    # was -1.00 before the fix
    assert sells[0].cost_basis == pytest.approx(1000.0)                               # what the position actually cost, fee included


def test_a_gain_smaller_than_the_fees_is_a_loss_not_a_win():
    prices = [100.0, 100.0, 100.5, 100.5, 100.5]                                       # +0.5% held; fees 1% each way
    r = bt.run_backtest(DATES, prices, [100, 101, 101, 99, 99], initial_capital=1000, transaction_cost_pct=1.0,
                        buy_threshold_pct=0.5, sell_threshold_pct=-0.5)
    assert r.final_portfolio_value < 1000
    assert r.win_rate_pct == 0.0 and r.profit_factor == 0.0                            # before the fix this trade counted as a win


@pytest.mark.parametrize("execution", ["close", "next_open"])
@pytest.mark.parametrize("cost,slip", [(0.0, 0.0), (0.1, 0.0), (0.5, 5.0), (1.0, 25.0)])
def test_trade_level_pnl_reconciles_with_the_equity_curve_on_random_paths(execution, cost, slip):
    for seed in range(12):
        rng = np.random.default_rng(seed)
        n = 120
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.012, n)))
        opens = close * (1 + rng.normal(0, 0.002, n))
        pred = np.r_[close[0], close[:-1]] * (1 + rng.normal(0, 0.01, n))               # noisy "forecasts" -> many round trips
        dates = [f"d{i:03d}" for i in range(n)]
        r = bt.run_backtest(dates, close, pred, initial_capital=10_000, transaction_cost_pct=cost, buy_threshold_pct=0.3,
                            sell_threshold_pct=-0.3, open_prices=opens, execution=execution, slippage_bps=slip)
        closed = sum(t.pnl for t in r.trades if t.action == "SELL")
        if not r.open_position_at_end:
            assert closed == pytest.approx(r.final_portfolio_value - 10_000, abs=1e-6), (seed, execution, cost, slip)
        assert r.num_trades >= 0


def test_exposure_and_turnover_follow_their_definitions():
    r = flat_round_trip(1.0)
    # long at the close of day 1 and day 2 (sold on day 3 before the mark): 2 of 5 days
    assert r.exposure_pct == pytest.approx(40.0)
    traded = sum(t.shares * t.price + (t.cost if t.action == "BUY" else 0.0) for t in r.trades)
    assert r.turnover_x * 1000 == pytest.approx(traded)
    never = bt.run_backtest(DATES, [100.0] * 5, [100] * 5, initial_capital=1000, transaction_cost_pct=0.1)
    assert never.exposure_pct == 0.0 and never.turnover_x == 0.0 and never.num_trades == 0


def test_exposure_and_turnover_are_in_the_serialised_result_and_the_text_summary():
    r = flat_round_trip(0.1)
    d = r.to_dict()
    assert d["exposure_pct"] == pytest.approx(40.0) and "turnover_x" in d
    txt = r.summary_text()
    assert "Exposure" in txt and "of days in the market" in txt and "Turnover" in txt and "capital traded" in txt


def _assert_all_builtins(obj, path="root"):
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert type(k).__module__ == "builtins", f"{path} key {k!r} has non-builtin type {type(k)}"
            _assert_all_builtins(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_all_builtins(item, f"{path}[{idx}]")
    else:
        assert type(obj).__module__ == "builtins", f"{path} has non-builtin type {type(obj)}: {obj!r}"


def test_backtest_to_dict_open_position_at_end_is_native_json_serializable():
    import json

    r = bt.run_backtest(
        DATES,
        [100.0, 101.0, 102.0, 103.0, 104.0],
        [100.0, 103.0, 101.0, 102.0, 104.0],
        initial_capital=1000.0,
        transaction_cost_pct=0.1,
        buy_threshold_pct=0.5,
        sell_threshold_pct=-0.5,
    )
    assert r.num_trades == 1
    assert type(r.open_position_at_end) is bool and r.open_position_at_end is True
    d = r.to_dict()
    assert type(d["open_position_at_end"]) is bool and d["open_position_at_end"] is True
    _assert_all_builtins(d)
    decoded = json.loads(json.dumps(d))
    assert decoded["open_position_at_end"] is True
    assert len(decoded["trades"]) == 1


@pytest.mark.parametrize(
    "predicted,expected_trades",
    [
        ([100.0, 103.0, 101.0, 99.0, 100.0], 2),   # opens on day 1, closes on day 3
        ([100.0, 100.0, 100.0, 100.0, 100.0], 0),   # flat / no trades
    ],
)
def test_backtest_to_dict_closed_and_flat_positions_are_native_json_serializable(predicted, expected_trades):
    import json

    r = bt.run_backtest(
        DATES,
        [100.0] * 5,
        predicted,
        initial_capital=1000.0,
        transaction_cost_pct=0.1,
        buy_threshold_pct=0.5,
        sell_threshold_pct=-0.5,
    )
    assert r.num_trades == expected_trades
    assert type(r.open_position_at_end) is bool and r.open_position_at_end is False
    d = r.to_dict()
    assert type(d["open_position_at_end"]) is bool and d["open_position_at_end"] is False
    _assert_all_builtins(d)
    decoded = json.loads(json.dumps(d))
    assert decoded["open_position_at_end"] is False


def test_backtest_result_to_dict_normalizes_direct_numpy_scalars():
    import json

    res = bt.BacktestResult(
        strategy_name="synthetic",
        start_date="2026-01-01",
        end_date="2026-01-05",
        initial_capital=np.float64(1000.0),
        final_portfolio_value=np.float64(1050.0),
        total_return_pct=np.float64(5.0),
        annualized_return_pct=np.float64(12.0),
        max_drawdown_pct=np.float64(-1.0),
        sharpe_ratio=np.float64(1.2),
        sortino_ratio=np.float64(1.5),
        calmar_ratio=np.float64(12.0),
        num_trades=np.int64(1),
        win_rate_pct=None,
        profit_factor=None,
        avg_trade_return_pct=None,
        total_transaction_costs=np.float64(1.0),
        buy_hold_return_pct=np.float64(4.0),
        open_position_at_end=np.bool_(True),
        trades=[
            bt.Trade(
                date="2026-01-02",
                action="BUY",
                price=np.float64(100.0),
                shares=np.float64(9.99),
                cost=np.float64(1.0),
            )
        ],
        equity_curve=[{"date": "2026-01-02", "portfolio_value": np.float64(1000.0)}],
        weighting_detail={"n_days_dynamic": np.int64(3), "llm_weight": np.float64(0.0)},
        skipped_fills=np.int64(0),
        exposure_pct=np.float64(80.0),
        turnover_x=np.float64(1.0),
        signal_diagnostics={"buy_signals": np.int64(1)},
    )
    d = res.to_dict()
    _assert_all_builtins(d)
    decoded = json.loads(json.dumps(d))
    assert decoded["open_position_at_end"] is True
    assert decoded["num_trades"] == 1


def test_api_v2_backtest_endpoint_serializes_open_and_closed_positions(monkeypatch):
    import os
    import sys
    import pandas as pd

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(root, "webapp"))
    sys.path.insert(0, root)

    import config
    import forecast_service as fs
    import app as webapp
    from webapp import api_v2

    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    api_v2._hits.clear()

    idx = pd.date_range("2026-01-01", periods=8, freq="B")
    str_idx = [d.strftime("%Y-%m-%d") for d in idx]
    df = pd.DataFrame(
        {"Open": [100.0 + i for i in range(8)], "Close": [100.0 + i for i in range(8)]},
        index=idx,
    )
    frame = pd.DataFrame(
        {
            "actual": [101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0],
            "lr_lstm_ensemble": [105.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0],
            "linear_regression": [101.0 + i for i in range(7)],
            "lstm": [101.0 + i for i in range(7)],
        },
        index=str_idx[1:],
    )
    key = "test-fbe02-open-and-closed"
    fs._RESULTS[key] = {"frame": frame, "df": df, "payload": {}}
    try:
        c = webapp.app.test_client()
        tok = c.get("/api/v2/meta").get_json()["csrf_token"]
        hdr = {"X-CSRF-Token": tok}

        r_open = c.post(
            "/api/v2/backtest",
            json={"key": key, "model": "lr_lstm_ensemble", "buy_threshold_pct": 0.5, "sell_threshold_pct": -0.5},
            headers=hdr,
        )
        assert r_open.status_code == 200, r_open.get_data(as_text=True)
        body_open = r_open.get_json()
        assert body_open["open_position_at_end"] is True
        assert body_open["num_trades"] == 1

        r_flat = c.post(
            "/api/v2/backtest",
            json={"key": key, "model": "lr_lstm_ensemble", "buy_threshold_pct": 50.0, "sell_threshold_pct": -50.0},
            headers=hdr,
        )
        assert r_flat.status_code == 200, r_flat.get_data(as_text=True)
        body_flat = r_flat.get_json()
        assert body_flat["open_position_at_end"] is False
        assert body_flat["num_trades"] == 0
    finally:
        fs._RESULTS.pop(key, None)
