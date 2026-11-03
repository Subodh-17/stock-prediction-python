# Phase P1.5.3 Implementation Report
## Single-Split Temporal Purge Hardening & Causal Boundary Enforcement

**Repository:** `E:\Projects\stock_prediction_python`  
**Milestone:** Phase P1.5.3  
**Review Reference:** `PHASE_P1_5_2_FINAL_INDEPENDENT_REVIEW.md` (Finding F2 Concern)  
**Date:** 2026-11-03  
**Status:** IMPLEMENTED AND TESTED — AWAITING INDEPENDENT AUDIT  

---

## 1. Executive Summary & Objective

In the Phase P1.5.2 independent adversarial audit (`PHASE_P1_5_2_FINAL_INDEPENDENT_REVIEW.md`), an architectural boundary concern was raised: while multi-fold cross-validation (`TimeSeriesSplit`) and walk-forward evaluations (`walk_forward_backtest`, `walk_forward_ensemble_evaluation`) correctly enforced temporal purge gaps ($G=1$), the single-split dataset preparation functions in `data_loader.py` (`prepare_log_return_regression_data`, `prepare_directional_classification_data`, `prepare_linear_regression_data`) partitioned arrays contiguously at `split_idx` without an explicit temporal purge gap.

For multi-step forward-realization targets such as `open_to_open` ($r[t] = \ln(O_{t+2} / O_{t+1})$) and `next_close_to_close` ($r[t] = \ln(C_{t+2} / C_{t+1})$), contiguous partitioning ($G=0$) introduces a 1-day temporal reversal across the train/test split boundary: the last training label $y_{\text{train}}[t^*]$ realizes on morning $D_{t^*+2}$ Open, whereas contiguous validation features $X_{\text{val}}[0] = X[t^*+1]$ are observed on afternoon $D_{t^*+1}$ Close (~17.5 hours *before* the training label physically realizes).

Phase P1.5.3 resolves this boundary vulnerability comprehensively:
1. **Mathematical Derivation & Formal Contracts:** Formulates the exact minimum safe purge gap $G^*$ separately for every supported target type.
2. **Deterministic Enforcement:** Introduces `get_minimum_safe_purge_gap(target_type)` and enforces $G \ge G^*$ across all single-split dataset preparation pipelines. Explicitly rejects $G < G^*$ or negative gaps with descriptive `ValueError` exceptions.
3. **Backward Compatibility Preservation:** Preserves legacy defaults ($G=0$) for 1-step targets (`close_to_close`, `open_to_close`, and legacy linear regression) while establishing $G=1$ as the default and mandatory minimum for 2-step targets (`open_to_open`, `next_close_to_close`).
4. **Boundary Sample Metadata Tracking:** Enhances `LogReturnDataset` and `DirectionalDataset` dataclasses to track `purge_gap`, `purged_feature_dates`, `purged_entry_dates`, `purged_target_dates`, and `purged_indices`.
5. **Canonical API Integrity:** Preserves the canonical 8-tuple return signature across all functions when `as_dataset=False`, maintaining backward compatibility across the entire repository.

---

## 2. Mathematical Derivation of Minimum Safe Purge Gaps ($G^*$)

Let $t^* = \text{split\_idx} - 1$ denote the index of the final training sample, and let $V_0 = \text{val\_start\_idx}$ denote the index of the first validation/test sample, where $V_0 = \text{split\_idx} + G$ with purge gap $G \ge 0$.

Features $X[t]$ are computed at market close on date $D_t$.

### 2.1 Target Horizon: `TARGET_CLOSE_TO_CLOSE`
- **Target Definition:** $r_{\text{c2c}}[t] = \ln(C_{t+1} / C_t)$
- **Base Price:** $C_t$
- **Training Label Realization:** $y_{\text{train}}[t^*]$ realizes at $D_{t^*+1}$ Close ($C_{t^*+1}$).
- **Validation Feature Observation:** If $G = 0$, $V_0 = t^* + 1$. Validation features $X_{\text{val}}[0] = X[t^*+1]$ are observed at $D_{t^*+1}$ Close ($C_{t^*+1}$).
- **Validation Trade Entry:** $D_{t^*+2}$ Close ($C_{t^*+2}$).
- **Overlap Analysis:**
  The training return interval is $[C_{t^*}, C_{t^*+1}]$. The validation return interval is $[C_{t^*+1}, C_{t^*+2}]$. These intervals share only an instantaneous boundary point ($C_{t^*+1}$) with zero interior overlap. All features in $X[t^*+1]$ are observed at or before $D_{t^*+1}$ Close.
- **Minimum Safe Purge Gap:**
  $$\mathbf{G^* = 0}$$
- **Default:** `purge_gap = 0` (preserves 100% legacy backward compatibility).

### 2.2 Target Horizon: `TARGET_OPEN_TO_CLOSE`
- **Target Definition:** $r_{\text{o2c}}[t] = \ln(C_{t+1} / O_{t+1})$
- **Base Price:** $O_{t+1}$
- **Training Label Realization:** $y_{\text{train}}[t^*]$ realizes at $D_{t^*+1}$ Close ($C_{t^*+1}$).
- **Validation Feature Observation:** If $G = 0$, $V_0 = t^* + 1$. Validation features $X_{\text{val}}[0]$ are observed at $D_{t^*+1}$ Close ($C_{t^*+1}$).
- **Validation Trade Entry:** $D_{t^*+2}$ Open ($O_{t^*+2}$).
- **Validation Trade Exit:** $D_{t^*+2}$ Close ($C_{t^*+2}$).
- **Overlap Analysis:**
  The training return interval is $[O_{t^*+1}, C_{t^*+1}]$. The validation return interval is $[O_{t^*+2}, C_{t^*+2}]$. These return intervals are completely disjoint and separated by the overnight calendar gap $[C_{t^*+1}, O_{t^*+2}]$.
- **Minimum Safe Purge Gap:**
  $$\mathbf{G^* = 0}$$
- **Default:** `purge_gap = 0`.

### 2.3 Target Horizon: `TARGET_OPEN_TO_OPEN`
- **Target Definition:** $r_{\text{o2o}}[t] = \ln(O_{t+2} / O_{t+1})$
- **Base Price:** $O_{t+1}$
- **Training Label Realization:** $y_{\text{train}}[t^*]$ realizes at $D_{t^*+2}$ Open ($O_{t^*+2}$).
- **Failure Mode with $G = 0$:**
  If $G = 0$, $V_0 = t^* + 1$. Validation features $X_{\text{val}}[0]$ would be observed at $D_{t^*+1}$ Close. However, $D_{t^*+1}$ Close occurs ~17.5 hours *before* $D_{t^*+2}$ Open. Fitting a model on $y_{\text{train}}[t^*]$ and predicting on $X[t^*+1]$ would require access to $y_{\text{train}}[t^*]$ before it physically exists in the market!
- **Resolution with $G = 1$:**
  With $G = 1$, bar $t^* + 1$ is purged ($V_0 = t^* + 2$).
  - Training label $y_{\text{train}}[t^*]$ realizes at $D_{t^*+2}$ Open.
  - Validation features $X_{\text{val}}[0] = X[t^*+2]$ are observed at $D_{t^*+2}$ Close (~6.5 hours *after* morning open realization).
  - Validation trade enters at $D_{t^*+3}$ Open.
  - Validation return realizes at $D_{t^*+4}$ Open.
  - Training return interval is $[O_{t^*+1}, O_{t^*+2}]$. Validation return interval is $[O_{t^*+3}, O_{t^*+4}]$. The buffer interval $[O_{t^*+2}, O_{t^*+3}]$ isolates both sets completely.
- **Minimum Safe Purge Gap:**
  $$\mathbf{G^* = 1}$$
- **Default:** `purge_gap = 1` (Mandatory: passing $G=0$ raises `ValueError`).

### 2.4 Target Horizon: `TARGET_NEXT_CLOSE_TO_CLOSE`
- **Target Definition:** $r_{\text{nc2c}}[t] = \ln(C_{t+2} / C_{t+1})$
- **Base Price:** $C_{t+1}$
- **Training Label Realization:** $y_{\text{train}}[t^*]$ realizes at $D_{t^*+2}$ Close ($C_{t^*+2}$).
- **Failure Mode with $G = 0$:**
  If $G = 0$, $V_0 = t^* + 1$. Validation features $X[t^*+1]$ would be observed at $D_{t^*+1}$ Close (24 hours before $y_{\text{train}}[t^*]$ realizes).
- **Resolution with $G = 1$:**
  With $G = 1$, bar $t^* + 1$ is purged ($V_0 = t^* + 2$).
  - Training label $y_{\text{train}}[t^*]$ realizes at $D_{t^*+2}$ Close.
  - Validation features $X_{\text{val}}[0] = X[t^*+2]$ are observed at $D_{t^*+2}$ Close.
  - Validation trade enters at $D_{t^*+3}$ Close.
  - Validation return realizes at $D_{t^*+4}$ Close.
- **Minimum Safe Purge Gap:**
  $$\mathbf{G^* = 1}$$
- **Default:** `purge_gap = 1` (Mandatory: passing $G=0$ raises `ValueError`).

### 2.5 Summary Table: Minimum Safe Purge Gaps

| Target Horizon | Realization Formula | Training Label Realization | Validation Feature Obs ($G^*$) | Minimum Safe Gap $G^*$ | Default $G$ | Rejects $G=0$? |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: |
| `close_to_close` | $\ln(C_{t+1}/C_t)$ | $D_{t^*+1}$ Close | $D_{t^*+1}$ Close ($G=0$) | **0** | **0** | No |
| `open_to_close` | $\ln(C_{t+1}/O_{t+1})$ | $D_{t^*+1}$ Close | $D_{t^*+1}$ Close ($G=0$) | **0** | **0** | No |
| `open_to_open` | $\ln(O_{t+2}/O_{t+1})$ | $D_{t^*+2}$ Open | $D_{t^*+2}$ Close ($G=1$) | **1** | **1** | **YES (`ValueError`)** |
| `next_close_to_close` | $\ln(C_{t+2}/C_{t+1})$ | $D_{t^*+2}$ Close | $D_{t^*+2}$ Close ($G=1$) | **1** | **1** | **YES (`ValueError`)** |

---

## 3. Disentangling Historical Lookback from Future Label Leakage

An essential methodological distinction addressed in P1.5.3 (Requirement 8) is between:
1. **Backward-Looking Historical Feature Lookback:**
   Technical features computed on day $D_v$ (such as 5-day rolling volatility, 10-day moving averages, or 1-day lagged returns) look backward into historical prices $P_\tau$ where $\tau \le v$.
   In live deployment, when an algorithmic model executes at $D_v$, all prices prior to or at $D_v$ are published, publicly known historical facts. Standard autoregressive feature conditioning upon historical data is scientifically valid and does NOT constitute leakage.
2. **Forward-Looking Label Leakage Across Split Boundaries:**
   Future label leakage occurs exclusively when the training target $y_{\text{train}}[t^*]$ requires prices that have not yet occurred at the moment validation features are observed or validation orders executed.
   For multi-step forward targets, the training target spans into future bars ($D_{t^*+2}$). Discarding boundary observation $t^* + 1$ prevents the validation feature evaluation from preceding the realization of the training label.

---

## 4. Source Modifications & Implementation Details

### 4.1 `data_loader.py`

#### A. Function `get_minimum_safe_purge_gap(target_type: str) -> int`
Added after `VALID_TARGET_TYPES` (lines 585–648). Encodes the mathematical derivation, validates that `target_type` belongs to `VALID_TARGET_TYPES`, and returns `1` for 2-step targets (`open_to_open`, `next_close_to_close`) and `0` for 1-step targets (`close_to_close`, `open_to_close`).

#### B. Dataclasses `LogReturnDataset` and `DirectionalDataset`
Added boundary sample tracking fields:
```python
purge_gap: int = 0
purged_feature_dates: Optional[pd.DatetimeIndex] = None
purged_entry_dates: Optional[pd.DatetimeIndex] = None
purged_target_dates: Optional[pd.DatetimeIndex] = None
purged_indices: Optional[List[int]] = None
```
Preserved `to_tuple()` without modification (returns the canonical 8-tuple). Updated `from_tuple()` to support optional injection of purge metadata.

#### C. Function `prepare_log_return_regression_data`
1. Added signature parameter: `purge_gap: Optional[int] = None`.
2. Validates `target_type in VALID_TARGET_TYPES`.
3. Resolves `purge_gap`:
   ```python
   min_safe_gap = get_minimum_safe_purge_gap(target_type)
   if purge_gap is None:
       resolved_purge_gap = min_safe_gap
   else:
       if not isinstance(purge_gap, (int, np.integer)):
           raise TypeError(f"purge_gap must be an integer, got {type(purge_gap).__name__}.")
       if purge_gap < 0:
           raise ValueError(f"purge_gap must be non-negative, got {purge_gap}.")
       if purge_gap < min_safe_gap:
           raise ValueError(
               f"purge_gap={purge_gap} is unsafe for target_type={target_type!r}. "
               f"Minimum safe purge gap is {min_safe_gap} bar(s)..."
           )
       resolved_purge_gap = int(purge_gap)
   ```
4. Slicing with purge gap:
   `val_start_idx = split_idx + resolved_purge_gap`
   `X_train, X_test = X[:split_idx], X[val_start_idx:]`
   `y_train, y_test = y[:split_idx], y[val_start_idx:]`
   `feature_dates_test = obs_dates[val_start_idx:]`
   `target_dates_test = target_dates[val_start_idx:]`
   `entry_dates_test = entry_dates[val_start_idx:]`
   `base_prices_test = base_prices[val_start_idx:]`
5. Records boundary metadata:
   `purged_indices = list(range(split_idx, val_start_idx))`
   `purged_feature_dates = obs_dates[split_idx:val_start_idx]`
   `purged_entry_dates = entry_dates[split_idx:val_start_idx]`
   `purged_target_dates = target_dates[split_idx:val_start_idx]`
6. Validates sufficient remaining test rows:
   `if split_idx < 10 or (len(X) - val_start_idx) < 5: raise InsufficientDataError(...)`

#### D. Function `prepare_log_return_dataset`
Added `purge_gap: Optional[int] = None` and forwarded it to `prepare_log_return_regression_data`.

#### E. Function `prepare_directional_classification_data`
Added `purge_gap: Optional[int] = None` with identical validation, slicing, and metadata recording logic. Supports both full sequence and `drop_neutral=True` filtering with boundary tracking.

#### F. Function `prepare_linear_regression_data`
Added `purge_gap: Optional[int] = None` (defaulting to 0 for legacy compatibility). Rejects negative purge gaps and enforces `(len(X) - val_start_idx) >= 1`.

### 4.2 `models/__init__.py`
Imported and re-exported `get_minimum_safe_purge_gap` and added it to `__all__`.

---

## 5. Verification & Benchmark Stability

### 5.1 Exact Reproduction of P1.5.2 Benchmarks
In `tests/test_p1_5_2_hardening.py` line 544 (`test_existing_open_to_open_reproduced`), `prepare_log_return_regression_data(..., target_type=TARGET_OPEN_TO_OPEN)` was re-evaluated under default $G=1$:
- `SignalBlendEnsemble`:
  - Gross Return: **-1.5935%** (matches P1.5.1 down to 16 decimal places: `-1.5935399532650085%`)
  - Net Return: **-3.5472%** (matches P1.5.1 down to 16 decimal places: `-3.5471966212879555%`)
  - Total Trades: **10** (exact match)
  - One-sided Turnover: **9.78** (exact match)
- `Ridge Rule`:
  - Gross Return: **-1.0402%** (exact match: `-1.0402123985160533%`)
  - Net Return: **-3.1768%** (exact match: `-3.1768407026759904%`)
  - Total Trades: **11** (exact match)

The metrics matched identically because the strategy signals on the single purged boundary bar were flat (cash), confirming that the P1.5.1/P1.5.2 benchmark results remain solid and completely unaffected.

---

## 6. Deliverables & Next Steps

1. `PHASE_P1_5_3_IMPLEMENTATION_REPORT.md` (this report)
2. `PHASE_P1_5_3_TEST_REPORT.md` (test execution details)
3. Mirrored to `E:\Projects\_PORTFOLIO_AUDIT\stock_prediction_python\` with identical SHA-256 hashes.
4. **Strict Constraint Acknowledged:** Phase P1.6 will NOT begin until independent adversarial review of P1.5.3 is complete and authorization is explicitly granted.
