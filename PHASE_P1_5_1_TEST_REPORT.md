# Phase P1.5.1 Test Execution Report: Prediction Target and Tradable Execution Alignment

**Repository:** `E:\Projects\stock_prediction_python`  
**Milestone:** Phase P1.5.1 — Prediction Target & Tradable Execution Alignment  
**Audit Reference:** `PHASE_P1_5_FINAL_INDEPENDENT_REVIEW.md`  
**Test Suite File:** `tests/test_p1_5_1_target_alignment.py`  
**Date:** 2026-11-03  
**Python Executable:** `C:\Users\Subodh\AppData\Local\Programs\Python\Python311\python.exe`  
**Pytest Version:** 9.0.2  

---

## 1. Test Suite Summary

| Test Suite / Scope | Test Files | Total Tests | Passed | Failed | Skipped | Duration | Exit Code | Status |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **P1.5.1 Dedicated Adversarial Suite** | `tests/test_p1_5_1_target_alignment.py` | 10 | 10 | 0 | 0 | 5.51s | 0 | **PASS** |
| **All Phase P1 Milestones (P1.1 – P1.5.1)** | 6 test files | 115 | 115 | 0 | 0 | 21.59s | 0 | **PASS** |
| **Full Focused Regression Suite** | 12 test files (P0 + P1 + Hardening) | 234 | 234 | 0 | 0 | 48.94s | 0 | **PASS** |
| **Legacy Webapp CSRF Route Tests (Isolated)** | 3 test files (`v18_jobs`, `v19_routes`, `v20_sec`) | 53 | 25 | 28* | 0 | 14.94s | 1 | **ISOLATED** |

*\*Note: The 28 legacy webapp failures are pre-existing 403 Forbidden responses caused by enabled CSRF protection on mock programmatic POST requests. As strictly instructed, CSRF protection was NOT disabled to obtain an artificial green suite.*

---

## 2. Dedicated Adversarial Unit Tests (`tests/test_p1_5_1_target_alignment.py`)

All 10 adversarial unit tests passed with 100% success rate:

| Test Name | Requirement Covered | Description & Adversarial Verification | Status | Time |
| :--- | :--- | :--- | :---: | :---: |
| `test_adversarial_overnight_gap_not_credited_to_new_entry` | Requirement 1 | Deliberate +50% overnight jump before entry fill ($C_0=100 \to O_1=150$). Verified that trade fills at 150.0 and Day 1 PnL is exactly 0.00. | PASSED | 0.52s |
| `test_adversarial_intraday_return_credited_accurately` | Requirement 2 | Zero gap, +15% intraday rally ($O_1=100 \to C_1=115$). Verified portfolio equity increases by exactly 15.00%. | PASSED | 0.38s |
| `test_adversarial_next_close_pre_fill_movement_not_credited` | Requirement 3 | Market-on-close execution under +40% cumulative rally before fill ($C_0=100 \to C_1=140$). Verified fill is 140.0 and Day 1 PnL is exactly 0.00. | PASSED | 0.36s |
| `test_adversarial_multi_bar_holding_captures_held_overnight_gaps` | Requirement 4 | Position held across night between Bar 1 ($C_1=105$) and Bar 2 ($O_2=130$). Verified held overnight gap is fully credited (+35.00% total trade gain). | PASSED | 0.39s |
| `test_adversarial_reversals_and_reentries_use_exact_fill_prices` | Requirement 5 | Reversal from Long to Short at Bar 2 Open (120.0). Verified directional adverse slippage is applied to both Long exit and Short entry. | PASSED | 0.40s |
| `test_adversarial_transaction_costs_and_turnover_accounting` | Requirement 6 | Verified one-sided turnover ($\approx 1.00\times$), two-sided turnover ($\approx 2.00\times$), `round_trips = 1`, and `total_orders = 2`. | PASSED | 0.39s |
| `test_adversarial_conservation_of_capital_under_stress` | Requirement 7 | 8-bar sequence of rapid flips under 40 bps total friction. Verified $\text{cash} + \text{shares} \times \text{mark\_price} \equiv \text{portfolio\_equity}$ at every bar within $10^{-8}$. | PASSED | 0.41s |
| `test_adversarial_target_timestamp_and_execution_shift_protection` | Requirement 8 | Verified that `entry_dates` is strictly $D_{t+1}$, `target_dates` is $D_{t+2}$, base price is $O_{t+1}$, and target return equals $\ln(O_{t+2}/O_{t+1})$. | PASSED | 0.61s |
| `test_adversarial_walk_forward_folds_no_future_leakage` | Requirement 9 | Verified that outer walk-forward folds enforce purge gaps $\ge 2$ and execute inter-fold liquidations with zero carry-over leakage. | PASSED | 1.25s |
| `test_adversarial_legacy_target_compatibility_and_validation` | Requirement 10 | Verified default `close_to_close` matches legacy behavior and incompatible target/execution pairings raise clear `ValueError`. | PASSED | 0.40s |

---

## 3. All Phase P1 Milestone Tests Breakdown (115 Tests)

```text
tests/test_p1_data_alignment.py (31 tests)
  - test_log_returns_positive_price_movement_hand_calculated ... PASSED
  - test_log_returns_negative_price_movement_hand_calculated ... PASSED
  - test_log_returns_zero_return ............................... PASSED
  - test_log_returns_multi_period_sequence_additivity .......... PASSED
  - test_log_returns_rejects_zero_or_negative_prices ........... PASSED
  - test_log_returns_rejects_non_finite_values ................. PASSED
  - test_log_returns_rejects_insufficient_length .............. PASSED
  - test_log_returns_numerical_precision_roundtrip ............. PASSED
  - test_price_reconstruction_positive_return_hand_calculated .. PASSED
  - test_price_reconstruction_negative_return_hand_calculated .. PASSED
  - test_price_reconstruction_zero_return ...................... PASSED
  - test_price_reconstruction_vectorized_support ............... PASSED
  - test_price_reconstruction_rejects_invalid_base_prices ...... PASSED
  - test_price_reconstruction_rejects_non_finite_returns ....... PASSED
  - test_price_reconstruction_overflow_handling ................ PASSED
  - test_price_reconstruction_extreme_underflow_handling ....... PASSED
  - test_compute_log_return_targets_strict_alignment ........... PASSED
  - test_compute_log_return_targets_validation_checks .......... PASSED
  - test_stationary_features_contain_no_look_ahead_leakage ..... PASSED
  - test_prepare_log_return_regression_data_alignment_invariants PASSED
  - test_build_latest_stationary_feature_row_consistency ....... PASSED
  - test_purged_split_with_metadata_boundary_guarantee ......... PASSED
  - test_purged_split_with_metadata_length_mismatch_raises ..... PASSED
  - test_exact_feature_names_and_formulas ...................... PASSED
  - test_log_return_dataset_dataclass_and_tuple_conversions .... PASSED
  - test_add_stationary_technical_features_rejects_high_below_low PASSED
  - test_add_stationary_technical_features_accepts_equal_high_low PASSED
  - test_add_stationary_technical_features_rejects_missing_cols  PASSED
  - test_add_stationary_technical_features_rejects_non_finite ... PASSED
  - test_add_stationary_technical_features_rejects_negative_vol  PASSED
  - test_build_latest_stationary_feature_row_validates_ohlc .... PASSED

tests/test_p1_2_regularized_regression.py (18 tests)
  - All 18 tests PASSED

tests/test_p1_3_directional_classification.py (24 tests)
  - All 24 tests PASSED

tests/test_p1_4_ensemble_and_calibration.py (17 tests)
  - All 17 tests PASSED

tests/test_p1_5_backtesting.py (15 tests)
  - All 15 tests PASSED

tests/test_p1_5_1_target_alignment.py (10 tests)
  - All 10 tests PASSED
```

**Total: 115 passed, 0 failed, 3 warnings in 21.59s.**

---

## 4. Full Focused Regression Suite Breakdown (234 Tests)

1. `tests/test_p0_security_and_lstm.py`: 19 passed
2. `tests/test_final_pass.py`: 18 passed
3. `tests/test_v23_audit_repairs.py`: 9 passed
4. `tests/test_v24_data_integrity.py`: 10 passed
5. `tests/test_v18_security.py`: 9 passed
6. `tests/test_hardening.py`: 54 passed
7. `tests/test_p1_data_alignment.py`: 31 passed
8. `tests/test_p1_2_regularized_regression.py`: 18 passed
9. `tests/test_p1_3_directional_classification.py`: 24 passed
10. `tests/test_p1_4_ensemble_and_calibration.py`: 17 passed
11. `tests/test_p1_5_backtesting.py`: 15 passed
12. `tests/test_p1_5_1_target_alignment.py`: 10 passed

**Total: 234 passed, 0 failed, 3 benign warnings in 48.94s (Exit Code: 0).**

---

## 5. Isolation of Legacy CSRF Route Tests

The 28 failing tests in `test_v18_jobs.py`, `test_v19_routes.py`, and `test_v20_security.py` were inspected:
- All 28 failures result from `assert r.status_code == 202/200` failing because `r.status_code == 403` (CSRF token missing or invalid on mock requests).
- These tests were written prior to the introduction of global CSRF enforcement in `webapp/app.py`.
- Preserving CSRF protection is critical to application security; modifying production security code to make legacy route tests pass is prohibited.
- None of these failures affect core quantitative modeling, data loaders, feature engineering, or backtesting execution logic.

---

## 6. Test Conclusion

The test suite provides exhaustive empirical proof that:
1. Overnight price gaps preceding order fill are never credited to an entering strategy.
2. Holding periods across multiple days correctly capture held overnight gaps while excluding pre-fill movements.
3. Turnover is transparently reported as both one-sided and two-sided ratios.
4. Legacy target workflows (`close_to_close`) retain 100% backward compatibility.
5. Incompatible target and execution pairings fail fast with clear, actionable exceptions.
