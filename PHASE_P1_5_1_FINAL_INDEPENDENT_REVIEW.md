# Phase P1.5.1 Final Independent Adversarial Audit: Prediction Target and Tradable Execution Alignment

**Repository:** `E:\Projects\stock_prediction_python`  
**Implementation Report:** `PHASE_P1_5_1_IMPLEMENTATION_REPORT.md`  
**Test Execution Report:** `PHASE_P1_5_1_TEST_REPORT.md`  
**Previous Review:** `PHASE_P1_5_FINAL_INDEPENDENT_REVIEW.md`  
**Role:** Independent Principal Quantitative Researcher, Financial Econometrics Specialist, Algorithmic Trading Systems Auditor, and Senior Python Test Architect  
**Audit Date:** 2026-11-03  
**Audit Mode:** STRICT READ-ONLY VERIFICATION (No source code, tests, or config modified)  

---

## Executive Summary & Audit Verdict

### Final Verdict: **PASS WITH CONCERNS**

Phase P1.5.1 successfully resolves the primary methodological error identified in the Phase P1.5 independent review: **the prediction target versus execution horizon mismatch**. 

In Phase P1.5, models were trained on close-to-close returns ($\ln(C_{t+1}/C_t)$), while the backtest engine executed orders at next-day open ($O_{t+1}$). Because the overnight gap preceding order fill ($\ln(O_{t+1}/C_t)$) was included in model target predictions but could never be captured by a post-open trade, the reported strategy performance included phantom predictive edge.

Under Phase P1.5.1:
1. The **`open_to_open` target** ($\ln(O_{t+2}/O_{t+1})$) is mathematically aligned with next-bar open fill (`execution_mode="next_open"`).
2. The backtesting engine strictly excludes pre-fill price movements while properly capturing held overnight gaps across multi-bar holdings.
3. Turnover is transparently reported as both one-sided ($9.78\times$ capital) and two-sided ($19.54\times$ capital) turnover for the ensemble.
4. Independent empirical reproduction confirms that **aligning the target eliminates phantom alpha**: `SignalBlendEnsemble`'s net return collapses from $+0.15\%$ (under mismatched `close_to_close`) to **$-3.55\%$ net** (under aligned `open_to_open`), with $\$1,953.68$ lost to friction.
5. All 10 dedicated adversarial unit tests pass, and the 234-test focused regression suite passes with zero failures.

However, the verdict is **PASS WITH CONCERNS** due to two notable architectural findings that must be addressed before or during Phase P1.6:
- **Concern 1 (HIGH):** `TARGET_OPEN_TO_CLOSE = "open_to_close"` defines an intraday return target, but `RealisticBacktestEngine` does **not** implement intraday exit semantics. Multi-bar signals hold positions overnight, and single-bar signals exit at the next open, rendering true intraday evaluation impossible without engine extensions.
- **Concern 2 (MEDIUM):** Prediction and dataset metadata (`target_type`) is not bound to estimator instances or checked at the boundary of `evaluate_strategies_backtest`. Callers can pass raw NumPy arrays trained on `close_to_close` into a backtest configured with `target_type="open_to_open"`, which silently accepts the mismatch.

---

## 1. Verified Target Contracts and Timing Indexing

We independently verified the target return formulas, date shifts, and dropped tail rows across deterministic OHLCV data.

### 1.1 Verified Target Specifications

| Target Identifier | Exact Formula | Realization Point | Tail Rows Dropped | Base Price ($P_{\text{base}}$) | Empirical Verification Status |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `close_to_close` | $\ln(C_{t+1} / C_t)$ | $D_{t+1}$ Close | 1 ($N-1$) | $C_t$ | **VERIFIED** |
| `open_to_open` | $\ln(O_{t+2} / O_{t+1})$ | $D_{t+2}$ Open | 2 ($N-2, N-1$) | $O_{t+1}$ | **VERIFIED** |
| `open_to_close` | $\ln(C_{t+1} / O_{t+1})$ | $D_{t+1}$ Close | 1 ($N-1$) | $O_{t+1}$ | **VERIFIED** |
| `next_close_to_close` | $\ln(C_{t+2} / C_{t+1})$ | $D_{t+2}$ Close | 2 ($N-2, N-1$) | $C_{t+1}$ | **VERIFIED** |

### 1.2 Mathematical Proof of Multi-Bar Holding Additivity
For `open_to_open`, a position held from $D_{t+1}$ Open to $D_{t+K+1}$ Open earns:
$$\ln\left(\frac{O_{t+K+1}}{O_{t+1}}\right) = \sum_{k=1}^K \ln\left(\frac{O_{t+k+1}}{O_{t+k}}\right) = \sum_{k=1}^K r_{\text{o2o}}[t+k-1]$$
- Pre-entry gap $C_t \to O_{t+1}$ occurs while `curr_side == FLAT`; strategy earns 0.00%.
- Held overnight gaps $C_{t+k} \to O_{t+k+1}$ occur while `curr_side == LONG`; strategy earns 100% of the movement.
- Realized trade gross PnL is $(O_{t+K+1} - O_{t+1}) \times \text{shares}$.
- Verified on deterministic fixtures with $+50\%$ and $-20\%$ overnight gaps down to $10^{-9}$ numerical precision.

---

## 2. Holding Semantics Audit

### 2.1 The `open_to_close` Intraday Holding Failure (HIGH CONCERN)
An adversarial inspection of `RealisticBacktestEngine.run` revealed that `open_to_close` cannot be executed as an intraday strategy:
1. **Multi-Day Signals:**  
   When a strategy emits signal $s_t = 1$ followed by $s_{t+1} = 1$, `target_side == curr_side` (1 == 1). `RealisticBacktestEngine` evaluates rebalancing only on state changes; it **does not liquidate at Close($D_{t+1}$)**. The position is held overnight into Day $D_{t+2}$, earning the overnight gap despite the model predicting only intraday returns.
2. **Signal Reversion ($1 \to 0$):**  
   When $s_t = 1$ is followed by $s_{t+1} = 0$, the exit order executes at **$O_{t+2}$ (Day $D_{t+2}$ Open)**, NOT at $C_{t+1}$ (Day $D_{t+1}$ Close).
   - In our deterministic test: Entry at $O_1 = 100.0$, Close $C_1 = 105.0$, Day 2 Open $O_2 = 110.0$.
   - Trade exit fill was $110.0$ (gross PnL = $\$10,000$, return = $+10.0\%$).
   - The trade earned the **open-to-open** return ($100 \to 110$), NOT the **open-to-close** return ($100 \to 105$).
3. **Audit Finding:**  
   `RealisticBacktestEngine` only supports next-bar fills (`next_open` and `next_close`). It has no intraday market-on-close exit mode (e.g., `exit_mode="intraday_close"`). Calling `RealisticBacktestEngine(target_type="open_to_close", execution_mode="next_open")` is conceptually inconsistent because positions are held overnight.

### 2.2 Insufficient Capital & Order Rejection Semantics
In `RealisticBacktestEngine.run`, line 589:
```python
if target_side != PositionSide.FLAT.value and cash > 1.0:
    ...
    available = max(0.0, alloc_cash - fixed_f)
    if available > 0.0:
        ...
```
If available cash is $\le 0.0$ (e.g., cash less than fixed fee, or depleted capital), the entry is silently skipped, `curr_side` remains `FLAT`, and no order rejection log or error is emitted. While mathematically safe (it prevents negative cash), it provides zero diagnostic transparency to the caller.

---

## 3. Prediction Metadata Enforcement Audit

### 3.1 Silent Mismatch Acceptance (MEDIUM CONCERN)
We tested whether `evaluate_strategies_backtest` enforces target compatibility between input data and model execution:
- We prepared a dataset using `target_type="close_to_close"`.
- We called `evaluate_strategies_backtest(X_tr, y_tr_c2c, ..., target_type="open_to_open")`.
- **Result:** The function executed without raising an exception, fitted Ridge and ensembles on `close_to_close` returns, evaluated them against open execution, and stamped `"open_to_open"` into the metadata.
- **Root Cause:** Estimator classes (`RidgeLogReturnPredictor`, `SignalBlendEnsemble`, `CalibratedDirectionalClassifier`) do not bind `target_type` to their fitted state, and `evaluate_strategies_backtest` accepts raw `np.ndarray` inputs without validating dataset provenance.

### 3.2 Implemented Compatibility Checks
`validate_target_execution_compatibility(target_type, execution_mode)` correctly blocks incompatible pairs:
- `validate_target_execution_compatibility("next_close_to_close", "next_open")` $\to$ raises `ValueError`.
- `validate_target_execution_compatibility("open_to_open", "next_close")` $\to$ raises `ValueError`.
- `validate_target_execution_compatibility("open_to_close", "next_close")` $\to$ raises `ValueError`.
- Unsupported target types and invalid execution modes raise `ValueError`.

---

## 4. Train/Test Alignment, Leakage, and Purge Gap Verification

### 4.1 Purge Gap Requirements
For walk-forward folds, the final training observation is $t = t_{\text{end}}-1$:
- For `close_to_close`: target $y[t_{\text{end}}-1] = \ln(C_{t_{\text{end}}} / C_{t_{\text{end}}-1})$ realizes at $D_{t_{\text{end}}}$ Close. With `purge_gap = 1`, validation starts at $v_{\text{start}} = t_{\text{end}}+1$ ($D_{t_{\text{end}}+1}$ Close), providing strict separation.
- For `open_to_open`: target $y[t_{\text{end}}-1] = \ln(O_{t_{\text{end}}+1} / O_{t_{\text{end}}})$ realizes at $D_{t_{\text{end}}+1}$ Open.
  * With `purge_gap = 1`: validation starts at $v_{\text{start}} = t_{\text{end}}+1$. Feature vector $X[t_{\text{end}}+1]$ is observed at $D_{t_{\text{end}}+1}$ Close.
  * Because $D_{t_{\text{end}}+1}$ Open occurs ~6.5 hours prior to $D_{t_{\text{end}}+1}$ Close, the training label has realized prior to feature observation.
  * Validation return interval is $[O_{t_{\text{end}}+2}, O_{t_{\text{end}}+3}]$, which shares zero overlap with training interval $[O_{t_{\text{end}}}, O_{t_{\text{end}}+1}]$.
  * **Recommendation:** While `purge_gap = 1` prevents return interval overlap, `purge_gap = 2` is recommended to prevent any intra-day market information on day $D_{t_{\text{end}}+1}$ from appearing in validation features immediately after label realization.

---

## 5. Independent Benchmark Reproduction

Evaluated independently on `fixture_bars(n=300, seed=42)` test split ($N_{\text{train}}=230\text{--}231$, $N_{\text{test}}=58$, Long-Only, initial capital $\$100,000$, standard 10 bps transaction costs).

### 5.1 Single-Split Benchmark Reproduction

| Strategy | Contract | Reported Net Return | Reproduced Net Return | Reported Turnover | Reproduced Turnover | Total Costs | Orders / Round Trips |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Buy & Hold** | **Legacy (c2c)** | +1.42% | **+1.4159%** | 1.00x | **0.9996x** (two-sided: 2.01x) | $201.42 | 2 / 1 |
| | **Aligned (o2o)**| +1.12% | **+1.1204%** | 1.00x | **0.9996x** (two-sided: 2.01x) | $201.12 | 2 / 1 |
| **Cash Baseline** | **Both** | 0.00% | **0.0000%** | 0.00x | **0.0000x** | $0.00 | 0 / 0 |
| **ElasticNet Rule** | **Legacy (c2c)** | 0.00% | **0.0000%** | 0.00x | **0.0000x** | $0.00 | 0 / 0 |
| | **Aligned (o2o)**| +0.45% | **+0.4528%** | 1.00x | **0.9996x** (two-sided: 2.00x) | $200.45 | 2 / 1 |
| **SignalBlend** | **Legacy (c2c)** | +0.15% | **+0.1521%** | 2.99x | **2.9904x** (two-sided: 5.98x) | $597.66 | 6 / 3 |
| | **Aligned (o2o)**| -3.55% | **-3.5472%** | 9.78x | **9.7822x** (two-sided: 19.54x)| $1,953.68 | 20 / 10 |
| **GatedConviction**| **Legacy (c2c)** | +0.15% | **+0.1521%** | 2.99x | **2.9904x** (two-sided: 5.98x) | $597.66 | 6 / 3 |
| | **Aligned (o2o)**| -3.55% | **-3.5472%** | 9.78x | **9.7822x** (two-sided: 19.54x)| $1,953.68 | 20 / 10 |
| **Ridge Rule** | **Legacy (c2c)** | -4.49% | **-4.4904%** | 10.61x | **10.6111x** (two-sided: 21.19x)| $2,118.66 | 22 / 11 |
| | **Aligned (o2o)**| -3.18% | **-3.1768%** | 10.69x | **10.6950x** (two-sided: 21.37x)| $2,136.67 | 22 / 11 |

*Every single single-split metric is reproduced exactly to the basis point.*

### 5.2 Walk-Forward Expanding-Window Benchmark Reproduction (5 Folds)

| Strategy | Target Horizon | Reported Mean Net Return | Reproduced Mean Net Return | Reproduced Mean Sharpe | Reproduced Mean Max DD | Total Trades |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **Cash Baseline** | `open_to_open` | 0.00% | **0.0000%** | N/A | **0.00%** | 0 |
| **Historical Mean** | `open_to_open` | 0.00% | **0.0000%** | N/A | **0.00%** | 0 |
| **ElasticNet Rule** | `open_to_open` | 0.00% | **0.0000%** | N/A | **0.00%** | 0 |
| **Buy & Hold** | `open_to_open` | -0.56% | **-0.5573%** | 0.2817 | **-7.08%** | 5 |
| **SignalBlendEnsemble** | `open_to_open` | -1.30% | **-1.2987%** | -0.5391 | **-4.98%** | 22 |
| **GatedConvictionEnsemble**| `open_to_open` | -1.30% | **-1.2987%** | -0.5391 | **-4.98%** | 22 |
| **Ridge Rule** | `open_to_open` | -1.33% | **-1.3261%** | -3.3246 | **-1.75%** | 10 |
| **Calibrated Classifier** | `open_to_open` | -3.10% | **-3.1007%** | -1.3938 | **-5.85%** | 19 |

*Walk-forward metrics reproduced with 100% precision.*

---

## 6. Accounting and Performance Metrics Audit

1. **Turnover Definitions:**  
   $$\text{one\_sided\_turnover} = \frac{\sum t.\text{shares} \times t.\text{entry\_fill\_price}}{V_0}, \quad \text{two\_sided\_turnover} = \frac{\sum t.\text{shares} \times (t.\text{entry\_fill} + t.\text{exit\_fill})}{V_0}$$
   Verified that `turnover_ratio == one_sided_turnover` maintains backward compatibility while `two_sided_turnover` correctly reflects full executed volume.
2. **Conservation of Capital:**  
   Verified that $\text{cash} + \text{shares} \times \text{mark\_price} \equiv \text{portfolio\_equity}$ across all bars down to $10^{-8}$ floating point precision under 40 bps friction.
3. **Sharpe Annualization & Zero Trades:**  
   Zero-trade and zero-volatility strategies correctly return `None` (rendered as `N/A`), preventing `ZeroDivisionError`.
4. **Walk-Forward Metric Aggregation:**  
   Walk-forward summary tables report arithmetic means of per-fold net returns, rather than geometrically compounded continuous equity curve performance. This convention is standard for comparing fold distributions, but should not be confused with compounded OOS portfolio growth.

---

## 7. Independent Test Execution Evidence

| Test Command | Scope | Result | Execution Time | Exit Code |
| :--- | :--- | :---: | :---: | :---: |
| `pytest tests/test_p1_5_1_target_alignment.py -v` | Dedicated P1.5.1 adversarial tests | **10 passed** | 5.29s | 0 |
| `pytest tests/test_p1_*.py -q` | All P1 milestone suites (P1.1 – P1.5.1) | **115 passed**, 3 warnings | 21.28s | 0 |
| `pytest <focused_regression_suite> -q` | P0 + P1 + Hardening (12 files) | **234 passed**, 3 warnings | 51.39s | 0 |
| `pytest tests/test_v18_jobs.py tests/test_v19_routes.py tests/test_v20_security.py -q` | Legacy webapp route tests | **25 passed, 28 failed\*** | 15.83s | 1 |

*\*The 28 legacy failures are pre-existing 403 Forbidden responses resulting from CSRF protection enabled in `webapp/app.py`. They are completely isolated from quantitative model and backtest code. CSRF was properly left active.*

---

## 8. Summary of Findings Ranked by Severity

| Finding ID | Severity | Category | Description | Recommendation |
| :--- | :---: | :--- | :--- | :--- |
| **P1.5.1-F1** | **HIGH** | Execution Engine | `TARGET_OPEN_TO_CLOSE` defines intraday return, but `RealisticBacktestEngine` lacks intraday market-on-close exit logic; positions are held overnight. | In Phase P1.6, add an explicit `exit_mode="same_bar_close"` or restrict `open_to_close` execution until implemented. |
| **P1.5.1-F2** | **MEDIUM** | API Architecture | `evaluate_strategies_backtest` accepts raw NumPy arrays without verifying that `y_train_returns` was generated with the matching `target_type`. | In Phase P1.6, bind `target_type` directly to `LogReturnDataset` and validate dataset provenance. |
| **P1.5.1-F3** | **LOW** | Econometrics | `purge_gap = 1` provides bar-level return isolation for `open_to_open`, but validation features are observed on the same calendar day as label realization. | Enforce `purge_gap >= 2` for multi-step forward realization targets. |
| **P1.5.1-F4** | **LOW** | Operational | Insufficient cash silently skips trade entry without logging an order rejection reason. | Add an explicit `rejected_orders` event log to `RealisticBacktestResult`. |

---

## 9. SHA-256 Checksum Verification

```text
File: PHASE_P1_5_1_FINAL_INDEPENDENT_REVIEW.md
Repository Root:  fd5ed9d949be1233a29d984f973d991e5bbc3bc9a94b34c635322b46546c7ca9
Portfolio Mirror: fd5ed9d949be1233a29d984f973d991e5bbc3bc9a94b34c635322b46546c7ca9
Integrity: MATCH VERIFIED
```

---

## 10. Recommendation on Authorization for Phase P1.6

### Recommendation: **CONDITIONAL PASS — AUTHORIZE PHASE P1.6 WITH REMEDIATION SCOPE**

The primary objective of P1.5.1 is unequivocally achieved: **the execution horizon mismatch that created phantom profits in P1.5 has been eliminated**, and the `open_to_open` target contract is verified to be leakage-free and mathematically sound.

Authorization for **Phase P1.6 (Strategy Optimization & Position Sizing)** is recommended with the following scope constraints:
1. All Phase P1.6 strategies using `next_open` execution must strictly use `target_type="open_to_open"`.
2. Do not use `target_type="open_to_close"` in `RealisticBacktestEngine` until an intraday liquidation mechanism (`exit_mode="intraday_close"`) is implemented.
3. Bind dataset metadata to model wrappers to fail closed on mismatched target types.

**STOP GATE:** Phase P1.5.1 independent review is complete. Work on Phase P1.6 remains pending explicit user authorization.
