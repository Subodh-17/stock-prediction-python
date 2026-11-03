"""
tests/test_p1_6_strategy_evaluation.py
--------------------------------------
Phase P1.6 Unit and Robustness Test Suite: Strategy Evaluation, Cost Tiers & Benchmarks.

Verifies:
  1. Evaluation results JSON schema, metadata, and metric completeness.
  2. Cash Baseline and Zero-Return Baseline equivalence.
  3. Cost stress monotonicity (net return monotonically degrades with higher friction).
  4. Turnover-friction penalty accounting on active strategies.
  5. Conviction threshold gating behavior (higher threshold reduces market exposure).
  6. Walk-forward backtest fold boundary purge gap enforcement.
  7. Target provenance and execution compatibility on selected ensemble.
"""

import json
import os
import numpy as np
import pytest

from models.backtesting import (
    CostModel,
    RealisticBacktestEngine,
    walk_forward_backtest,
    TARGET_OPEN_TO_OPEN,
    validate_model_target_compatibility,
    TargetProvenanceError,
)
from models.regularized_regression import (
    ZeroReturnBaseline,
    RidgeLogReturnPredictor,
)
from models.directional_classification import (
    LogisticRegressionDirectionalPredictor,
)
from models.ensemble_and_calibration import (
    CalibratedDirectionalClassifier,
    SignalBlendEnsemble,
    GatedConvictionEnsemble,
)
from tests.v17_helpers import fixture_bars


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_evaluation_results_json_schema_and_completeness():
    """Test 1: Verify outputs/p1_6_evaluation_results.json exists, is valid, and contains all required sections."""
    results_path = os.path.join(ROOT_DIR, "outputs", "p1_6_evaluation_results.json")
    assert os.path.exists(results_path), f"Missing evaluation output: {results_path}"

    with open(results_path, "r") as f:
        data = json.load(f)

    assert data["milestone"] == "P1.6"
    assert "datasets" in data
    assert "cost_stress" in data
    assert "walk_forward" in data
    assert "threshold_sensitivity" in data

    # Verify dataset results contain required strategies
    datasets = data["datasets"]
    assert "Synthetic_Fixture_300" in datasets
    syn_results = datasets["Synthetic_Fixture_300"]
    for required in [
        "Cash Baseline", "Buy & Hold", "Historical Mean", "Ridge Rule",
        "ElasticNet Rule", "Calibrated Classifier", "Random Forest Rule",
        "SignalBlendEnsemble", "GatedConvictionEnsemble"
    ]:
        assert required in syn_results, f"Missing strategy {required} in synthetic results"


def test_zero_and_cash_baseline_equivalence():
    """Test 2: Cash Baseline and Zero-Return Baseline produce identical zero exposure and zero trades."""
    results_path = os.path.join(ROOT_DIR, "outputs", "p1_6_evaluation_results.json")
    with open(results_path, "r") as f:
        data = json.load(f)

    for d_name, d_res in data["datasets"].items():
        cash = d_res["Cash Baseline"]
        zero = d_res["Zero-Return Baseline"]
        assert cash["net_return_pct"] == 0.0
        assert zero["net_return_pct"] == 0.0
        assert cash["total_trades"] == 0
        assert zero["total_trades"] == 0
        assert cash["total_transaction_costs"] == 0.0
        assert zero["total_transaction_costs"] == 0.0


def test_cost_stress_monotonicity():
    """Test 3: Net returns monotonically degrade or stay flat as transaction friction increases."""
    results_path = os.path.join(ROOT_DIR, "outputs", "p1_6_evaluation_results.json")
    with open(results_path, "r") as f:
        data = json.load(f)

    cost_stress = data["cost_stress"]
    tiers = ["Zero_0bps", "Low_5bps", "Standard_10bps", "Stress_25bps"]

    for strat in ["Buy & Hold", "SignalBlendEnsemble", "GatedConvictionEnsemble"]:
        rets = [cost_stress[tier][strat]["net_return_pct"] for tier in tiers]
        costs = [cost_stress[tier][strat]["total_transaction_costs"] for tier in tiers]

        # Net returns must be non-increasing
        for i in range(len(rets) - 1):
            assert rets[i] >= rets[i + 1] - 1e-6, f"{strat} net return failed monotonicity: {rets}"

        # Costs must be non-decreasing
        for i in range(len(costs) - 1):
            assert costs[i] <= costs[i + 1] + 1e-6, f"{strat} costs failed monotonicity: {costs}"


def test_turnover_friction_penalty():
    """Test 4: High-turnover active models pay substantially higher transaction costs than low-turnover baselines."""
    results_path = os.path.join(ROOT_DIR, "outputs", "p1_6_evaluation_results.json")
    with open(results_path, "r") as f:
        data = json.load(f)

    for d_name in ["AAPL_2Y", "RELIANCE_2Y"]:
        if d_name in data["datasets"]:
            d_res = data["datasets"][d_name]
            rf = d_res["Random Forest Rule"]
            bh = d_res["Buy & Hold"]
            assert rf["total_trades"] > 20
            assert rf["total_transaction_costs"] > bh["total_transaction_costs"] * 10
            # Friction penalty turned gross profit into net loss on real equities
            assert rf["gross_return_pct"] > 0
            assert rf["net_return_pct"] < 0


def test_conviction_threshold_gating_behavior():
    """Test 5: Higher conviction thresholds reduce market exposure monotonically or hold it flat."""
    results_path = os.path.join(ROOT_DIR, "outputs", "p1_6_evaluation_results.json")
    with open(results_path, "r") as f:
        data = json.load(f)

    ts = data["threshold_sensitivity"]
    thresholds = sorted([k for k in ts.keys()])
    exposures = [ts[k]["market_exposure_pct"] for k in thresholds]

    # Exposures must be non-increasing as threshold tightens
    for i in range(len(exposures) - 1):
        assert exposures[i] >= exposures[i + 1] - 1e-6, f"Exposure failed monotonicity: {exposures}"


def test_walk_forward_cross_validation_purge_preservation():
    """Test 6: 5-fold expanding walk-forward validation maintains purge_gap=1 across all folds."""
    results_path = os.path.join(ROOT_DIR, "outputs", "p1_6_evaluation_results.json")
    with open(results_path, "r") as f:
        data = json.load(f)

    wf = data["walk_forward"]
    assert wf["n_splits"] == 5
    assert wf["purge_gap"] == 1
    assert len(wf["folds"]) == 5
    for fold in wf["folds"]:
        assert fold["train_size"] > 0
        assert fold["test_size"] > 0


def test_selected_model_provenance_and_integration():
    """Test 7: The selected GatedConvictionEnsemble strictly enforces target provenance."""
    base_lr = LogisticRegressionDirectionalPredictor(target_type=TARGET_OPEN_TO_OPEN)
    cal_clf = CalibratedDirectionalClassifier(base_estimator=base_lr, target_type=TARGET_OPEN_TO_OPEN)
    ridge = RidgeLogReturnPredictor(target_type=TARGET_OPEN_TO_OPEN)
    ens = SignalBlendEnsemble(classifier=cal_clf, regressor=ridge, target_type=TARGET_OPEN_TO_OPEN)
    gated = GatedConvictionEnsemble(base_predictor=ens, conviction_threshold=0.40, target_type=TARGET_OPEN_TO_OPEN)

    # Valid target succeeds
    validate_model_target_compatibility(gated, TARGET_OPEN_TO_OPEN)

    # Mismatched target raises TargetProvenanceError
    with pytest.raises(TargetProvenanceError):
        validate_model_target_compatibility(gated, "close_to_close")
