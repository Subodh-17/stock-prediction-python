"""One model gives one verdict and one backtest result, and a hosted copy is protected by default."""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import backtest
import config
import evaluation
import forecast_service
import json_store


@pytest.fixture
def result():
    """The parts of a pipeline result that the evaluation and backtests read; LR is good and the LSTM is poor."""
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2025-01-01", periods=160)
    close = 100 + np.cumsum(rng.normal(0, 1, 160))
    df = pd.DataFrame({"Open": np.r_[close[0], close[:-1]] + rng.normal(0, .3, 160), "Close": close}, index=idx)
    test = idx[60:]
    actual = close[60:]
    folds = lambda rmse: {"folds": [{"test_end_date": str(d.date()), "rmse": rmse} for d in idx[20:60:8]]}  # noqa: E731
    return {"df": df, "y_test": actual, "lr_dates_test": test, "lstm_dates_test": test,
            "lr_eval": {"predictions": actual + rng.normal(0, .3, 100)}, "lstm_eval": {"predictions": actual + rng.normal(0, 3, 100), "actual": actual},
            "walk_forward_lr": folds(.3), "walk_forward_lstm": folds(3.0),
            "final_ensemble": {"weights_used": {"mode": "fixed", "linear_regression": 0.0, "lstm": 1.0, "llm_panel": 0.0}}}


def test_vercel_is_a_hosted_copy_like_render(monkeypatch):
    assert config.is_production({"VERCEL": "1"}) and config.is_production({"RENDER": "true"})
    assert not config.is_production({}) and not config.is_production({"VERCEL": "0"})
    monkeypatch.setattr(config, "WEBAPP_AUTH_ENABLED", False)
    assert config.is_auth_enabled_in_env({"VERCEL": "1"})
    assert not config.is_auth_enabled_in_env({})                      # local use still needs no sign-in
    monkeypatch.setattr(config, "WORKSTATION_STORAGE_DURABLE", "")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    assert json_store.durability()["durable"] is False
    monkeypatch.setenv("VERCEL", "0")
    assert json_store.durability()["durable"] is None
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("RENDER", "false")
    assert json_store.durability()["durable"] is None


def test_a_dynamic_mix_is_scored_as_shown(result):
    with patch.dict(config.ENSEMBLE_WEIGHTS, {"linear_regression": 0.0, "lstm": 1.0, "llm_panel": 0.0}):
        fixed = evaluation.build_evaluation(result)
        result["final_ensemble"]["weights_used"]["mode"] = "dynamic"
        dynamic = evaluation.build_evaluation(result)
    rmse = lambda ev, m: next(r["rmse"] for r in ev["models"] if r["model"] == m)  # noqa: E731
    assert fixed["blend_is_lstm"] and rmse(fixed, "lr_lstm_ensemble") == rmse(fixed, "lstm") and not fixed["beats_naive"]
    # the finished folds favour LR, so the mix follows it; the fixed mix's verdict would have been wrong for this forecast
    assert not dynamic["blend_is_lstm"] and rmse(dynamic, "lr_lstm_ensemble") < 1 and dynamic["beats_naive"]


@pytest.mark.parametrize("old, new", [("lr", "linear_regression"), ("lstm", "lstm"), ("ensemble", "lr_lstm_ensemble")])
@pytest.mark.parametrize("mode", ["fixed", "dynamic"])
def test_both_screens_give_the_same_backtest(result, monkeypatch, old, new, mode):
    result["final_ensemble"]["weights_used"]["mode"] = mode
    classic = backtest.backtest_from_pipeline_result(result, model=old)
    monkeypatch.setattr(forecast_service, "get_result", lambda key: {"frame": evaluation.build_evaluation(result)["_frame"], "df": result["df"]})
    workspace = forecast_service.run_backtest_job("k", {"model": new})
    assert classic.num_trades > 0 and (classic.execution, classic.slippage_bps) == ("next_open", 2.0)
    assert classic.final_portfolio_value == pytest.approx(workspace["final_portfolio_value"], abs=0.005)
    assert classic.num_trades == workspace["num_trades"]
