# Phase P1.5.1 Implementation Report: Prediction Target and Tradable Execution Alignment

**Repository:** `E:\Projects\stock_prediction_python`  
**Milestone:** Phase P1.5.1 — Prediction Target & Tradable Execution Alignment  
**Audit Reference:** `PHASE_P1_5_FINAL_INDEPENDENT_REVIEW.md`  
**Primary Files Modified / Created:**  
- `data_loader.py` (Added `open_to_open`, `open_to_close`, `next_close_to_close` target generation, alignment invariants, and dataset dataclass fields)  
- `models/backtesting.py` (Added target/execution compatibility validation, turnover breakdown, order/round-trip tracking, and metadata logging)  
- `models/__init__.py` (Re-exported target constants and validation functions)  
- `tests/test_p1_5_1_target_alignment.py` (10 dedicated adversarial unit tests)  
**Previous Verified Milestone:** P1.5 (PASS WITH CONCERNS — Target/Execution Horizon Mismatch)  
**Date:** 2026-11-03  
**Role:** Principal Quantitative Research Engineer, Algorithmic Trading Systems Architect, Financial Econometrics Specialist  

---

## Executive Summary

Phase P1.5.1 remediates the critical methodological finding from the independent adversarial review of Phase P1.5: **the prediction target versus execution horizon mismatch**.

In phases P1.1 through P1.5, models were trained on the close-to-close log return:
$$r_{\text{c2c}}[t] = \ln\left(\frac{\text{Close}_{t+1}}{\text{Close}_t}\right) = \ln\left(\frac{\text{Open}_{t+1}}{\text{Close}_t}\right) + \ln\left(\frac{\text{Close}_{t+1}}{\text{Open}_{t+1}}\right) = r_{\text{overnight}}[t+1] + r_{\text{intraday}}[t+1]$$

However, the default backtesting engine executed trades at $\text{Open}_{t+1}$ (`next_open`). Under this execution convention, an entering strategy pays $\text{Open}_{t+1}$ and **never captures the overnight price movement $r_{\text{overnight}}[t+1] = \ln(\text{Open}_{t+1}/\text{Close}_t)$ that occurred before its entry fill**.

Over a standard 1-day holding period (entered at $\text{Open}_{t+1}$, exited at $\text{Open}_{t+2}$), the actual return earned by the strategy is:
$$r_{\text{o2o}}[t] = \ln\left(\frac{\text{Open}_{t+2}}{\text{Open}_{t+1}}\right)$$

In Phase P1.5.1, we have:
1. Formalized the complete timing contract and mathematical relationships for all supported execution and target horizons.
2. Implemented native, leak-free target engineering for:
   - `TARGET_OPEN_TO_OPEN = "open_to_open"`: 24-hour cycle for `next_open` execution.
   - `TARGET_OPEN_TO_CLOSE = "open_to_close"`: Intraday cycle for `next_open` execution.
   - `TARGET_NEXT_CLOSE_TO_CLOSE = "next_close_to_close"`: 24-hour market-on-close cycle for `next_close` execution.
   - `TARGET_CLOSE_TO_CLOSE = "close_to_close"`: Preserved for 100% backward compatibility.
3. Added strict target/execution compatibility validation to prevent accidental mixing of incompatible targets and execution modes.
4. Added granular turnover reporting distinguishing **one-sided turnover** ($\sum \text{entry\_notional} / V_0$) and **two-sided turnover** ($\sum (\text{entry\_notional} + \text{exit\_notional}) / V_0$), alongside order and round-trip counts.
5. Implemented a dedicated suite of 10 adversarial unit tests verifying overnight gap protection, intraday accrual, multi-bar holding mechanics, and capital conservation.
6. Re-evaluated the baseline benchmarks under both the legacy and corrected contracts, empirically demonstrating how the timing mismatch previously generated phantom alpha.

---

## 1. Trace of the Complete Timing Contract

The table and ASCII sequence diagram below detail the chronological progression from feature observation to trade liquidation.

### 1.1 Chronological Timing Contract

| Step | Timestamp | Event / Operation | Information Set | Price / Valuation Basis |
| :--- | :--- | :--- | :--- | :--- |
| **1** | $D_t$ Market Close | Daily candle $t$ settles. End-of-day prices ($O_t, H_t, L_t, C_t, V_t$) finalized. | $\mathcal{F}_t = \sigma(\text{OHLCV}_{\tau \le t})$ | Settled bar $t$ Close ($C_t$). |
| **2** | $D_t$ Post-Close | Feature extraction $X[t]$. Model evaluates $X[t]$ and generates signal $s_t \in \{-1, 0, 1\}$. | Strictly $\mathcal{F}_t$ (zero future data) | No market prices affected. |
| **3** | $D_t \to D_{t+1}$ Overnight | Signal $s_t$ buffered. Order submitted for market opening at $D_{t+1}$. | $\mathcal{F}_t$ | Overnight price shock occurs: $C_t \to O_{t+1}$. **Strategy holds 0 shares; earns 0% of this gap.** |
| **4** | $D_{t+1}$ Market Open | **Order Fills** (`next_open` mode). Adverse slippage + spread applied. | $\mathcal{F}_t \cup \{O_{t+1}\}$ | Buy fill: $O_{t+1}(1 + \text{slip})$; Sell fill: $O_{t+1}(1 - \text{slip})$. |
| **5** | $D_{t+1}$ Intraday | Position is active in the market. | Continuous trading | Intraday price movement: $O_{t+1} \to C_{t+1}$. Strategy earns this move. |
| **6** | $D_{t+1}$ Market Close | Portfolio marked to market. Equity evaluated: $V_{t+1} = \text{cash} + \text{shares} \times C_{t+1}$. | $\mathcal{F}_{t+1}$ | Settled bar $t+1$ Close ($C_{t+1}$). |
| **7** | $D_{t+1} \to D_{t+2}$ Overnight | If $s_{t+1} == s_t$, position is maintained across night. | Continuous | Overnight price shock occurs: $C_{t+1} \to O_{t+2}$. **Strategy holds shares; EARNS this gap.** |
| **8** | $D_{t+2}$ Market Open | If $s_{t+1} \ne s_t$, position exits (`next_open` mode). Adverse slippage applied. | $\mathcal{F}_{t+1} \cup \{O_{t+2}\}$ | Sell fill: $O_{t+2}(1 - \text{slip})$. Realized return: $\ln(O_{t+2}/O_{t+1})$. |

### 1.2 Chronological Timing Diagram

```text
Bar t (Day D_t)                          Bar t+1 (Day D_{t+1})                      Bar t+2 (Day D_{t+2})
-----------------------------------------|------------------------------------------|----------------------> Time
|--- Intraday ---| Close(D_t)            | Open(D_{t+1})        | Close(D_{t+1})    | Open(D_{t+2})
                 [Signal Generated s_t]  [Trade Entry Fill]     [Mark-to-Market]    [Trade Exit Fill]
                                         
                 |--- Overnight Gap 1 ---|--- Intraday Return --|-- Overnight Gap 2-|
                 | (ln(O_{t+1}/C_t))     | (ln(C_{t+1}/O_{t+1}))| (ln(O_{t+2}/C_{t+1}))
                 | Strategy: FLAT        | Strategy: LONG       | Strategy: LONG    | Strategy: EXITS
                 | EARNED: 0.0%          | EARNED: 100%         | EARNED: 100%      | EARNED: 0.0% post-fill

                 <----------------------- Tradable Horizon: Open-to-Open ------------------------->
                                         r_{o2o} = ln(Open[t+2] / Open[t+1])
```

---

## 2. Tradable Target Horizon Taxonomy

Phase P1.5.1 establishes a strict four-way target taxonomy:

| Target Identifier | Target Formula | Compatible Execution Mode | Base Price for Reconstruction | Tail Rows Dropped | Economic Interpretation |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `TARGET_OPEN_TO_OPEN` | $\ln\left(\frac{\text{Open}_{t+2}}{\text{Open}_{t+1}}\right)$ | `next_open` | $\text{Open}_{t+1}$ | 2 | **24-hour tradable cycle for open execution.** Aligns the predicted 1-day holding return exactly with the return earned from fill to exit. |
| `TARGET_OPEN_TO_CLOSE` | $\ln\left(\frac{\text{Close}_{t+1}}{\text{Open}_{t+1}}\right)$ | `next_open` | $\text{Open}_{t+1}$ | 1 | **Intraday tradable cycle for open execution.** Captures day-trading returns entered at market open and liquidated at market close. |
| `TARGET_NEXT_CLOSE_TO_CLOSE`| $\ln\left(\frac{\text{Close}_{t+2}}{\text{Close}_{t+1}}\right)$ | `next_close` | $\text{Close}_{t+1}$ | 2 | **24-hour tradable cycle for market-on-close execution.** Order fills at $C_{t+1}$ and exits at $C_{t+2}$. |
| `TARGET_CLOSE_TO_CLOSE` | $\ln\left(\frac{\text{Close}_{t+1}}{\text{Close}_t}\right)$ | `next_close` (legacy: `next_open`) | $\text{Close}_t$ | 1 | **Legacy target (Phase P1.1–P1.5).** Retained for strict backward compatibility. Mismatched when paired with `next_open`. |

### 2.1 Multi-Bar Holding Additivity Proof

Financial log returns are linearly additive across consecutive sub-intervals. For a position held for $K$ bars from $\text{Open}_{t+1}$ to $\text{Open}_{t+K+1}$:
$$\ln\left(\frac{\text{Open}_{t+K+1}}{\text{Open}_{t+1}}\right) = \sum_{k=1}^K \ln\left(\frac{\text{Open}_{t+k+1}}{\text{Open}_{t+k}}\right) = \sum_{k=1}^K r_{\text{o2o}}[t+k-1]$$

Each individual bar's 1-day `open_to_open` target represents the exact incremental log return earned while holding the position during that 24-hour period. Overnight gaps between held bars ($C_{t+k} \to O_{t+k+1}$) are fully captured, while the pre-entry gap ($C_t \to O_{t+1}$) is strictly excluded.

---

## 3. Implementation Details & Architecture Changes

### 3.1 `data_loader.py` Changes
1. **Target Constants & Validation:**
   - Defined `TARGET_CLOSE_TO_CLOSE`, `TARGET_OPEN_TO_OPEN`, `TARGET_OPEN_TO_CLOSE`, `TARGET_NEXT_CLOSE_TO_CLOSE`, and tuple `VALID_TARGET_TYPES`.
2. **`add_stationary_technical_features(df, target_type="close_to_close")`:**
   - Added `target_type` parameter (default `"close_to_close"` preserves legacy behavior).
   - Validates that `"Open"` is present and strictly positive when `target_type in ("open_to_open", "open_to_close")`.
   - Computes target returns and base prices using vectorized `.shift(-1)` and `.shift(-2)` operations.
   - Records `out["Target_Type"] = target_type`.
   - Cleanly drops warm-up rows (first 10 bars) and unobserved tail rows (last 2 rows for `open_to_open` and `next_close_to_close`; last 1 row for others).
3. **Data Containers (`LogReturnDataset` & `DirectionalDataset`):**
   - Added typed fields: `target_type: str = "close_to_close"`, `entry_dates_test: Optional[pd.DatetimeIndex] = None`, `entry_dates_train: Optional[pd.DatetimeIndex] = None`.
   - Retained canonical 8-tuple `to_tuple()` and `from_tuple()` implementations for complete backward compatibility.
4. **Data Preparation Functions (`prepare_log_return_regression_data` & `prepare_directional_classification_data`):**
   - Added `target_type` argument.
   - Correctly slices `entry_dates` ($D_{t+1}$) and `target_dates` ($D_{t+2}$ for 24h targets, $D_{t+1}$ for intraday/close targets).
   - Enforces strict assertions: `entry_dates > obs_dates`, `target_dates >= entry_dates`, finite features, positive base prices.

### 3.2 `models/backtesting.py` Changes
1. **Target/Execution Compatibility Validation:**
   - Added `validate_target_execution_compatibility(target_type, execution_mode)`:
     * Disallows `target_type="next_close_to_close"` with `execution_mode="next_open"`.
     * Disallows `target_type in ("open_to_open", "open_to_close")` with `execution_mode="next_close"`.
     * Raises explicit `ValueError` with clear actionable error messages.
2. **Turnover & Order Metrics (`BacktestPerformanceMetrics`):**
   - Added `one_sided_turnover = float(entry_notional / initial_capital)`.
   - Added `two_sided_turnover = float((entry_notional + exit_notional) / initial_capital)`.
   - Kept `turnover_ratio == one_sided_turnover` for backward compatibility.
   - Added `round_trips` and `total_orders` counts.
3. **Engine & Result Metadata:**
   - `RealisticBacktestEngine` accepts `target_type: Optional[str] = None` (defaults to `"open_to_open"` for `next_open`, `"next_close_to_close"` for `next_close`).
   - `RealisticBacktestResult` records `target_type` in result object, `to_dict()`, and `summary_text()`.
   - Passed `target_type` through `evaluate_strategies_backtest`, `run_cost_stress_test`, and `walk_forward_backtest`.

### 3.3 `models/__init__.py` Changes
- Re-exported all new target constants, `VALID_TARGET_TYPES`, `VALID_EXECUTION_MODES`, and `validate_target_execution_compatibility`.

---

## 4. Adversarial Test Suite (`tests/test_p1_5_1_target_alignment.py`)

A dedicated 10-test adversarial suite was built using deterministic fixtures with deliberately massive price gaps (+50% overnight jumps) to prevent accidental passing:

1. **`test_adversarial_overnight_gap_not_credited_to_new_entry`**: Bar 0 Close = 100.0, Bar 1 Open = 150.0 (+50% gap), Bar 1 Close = 150.0. Verified that fill price is 150.0, Day 1 PnL is 0.00, and net return is 0.00%. The +50% gap is never credited.
2. **`test_adversarial_intraday_return_credited_accurately`**: Bar 1 Open = 100.0, Bar 1 Close = 115.0 (+15% intraday). Verified that portfolio equity increases by exactly 15.00%.
3. **`test_adversarial_next_close_pre_fill_movement_not_credited`**: Bar 0 Close = 100.0, Bar 1 Open = 120.0, Bar 1 Close = 140.0. In `next_close`, fill is 140.0; Day 1 PnL is 0.00.
4. **`test_adversarial_multi_bar_holding_captures_held_overnight_gaps`**: Position held across Bar 1 ($C_1 = 105.0$) to Bar 2 ($O_2 = 130.0$). Verified that held overnight jump is fully credited (+35.00% total gain from $O_1=100.0$ to $C_2=135.0$).
5. **`test_adversarial_reversals_and_reentries_use_exact_fill_prices`**: Flip from Long to Short at Bar 2 Open (120.0). Verified that Long exits at 119.94 (adverse slippage) and Short enters at 119.94.
6. **`test_adversarial_transaction_costs_and_turnover_accounting`**: Confirmed `one_sided_turnover` ($\approx 1.00\times$), `two_sided_turnover` ($\approx 2.00\times$), `round_trips = 1`, `total_orders = 2`.
7. **`test_adversarial_conservation_of_capital_under_stress`**: 8-bar sequence of rapid flips under 40 bps total friction. Verified $\text{cash} + \text{shares} \times \text{mark\_price} \equiv \text{portfolio\_equity}$ at every bar within $10^{-8}$.
8. **`test_adversarial_target_timestamp_and_execution_shift_protection`**: Confirmed `open_to_open` target strictly aligns with $\ln(O_{t+2}/O_{t+1})$ and `base_price` is $O_{t+1}$.
9. **`test_adversarial_walk_forward_folds_no_future_leakage`**: Verified purge gaps $\ge 2$ and inter-fold liquidations across walk-forward folds.
10. **`test_adversarial_legacy_target_compatibility_and_validation`**: Verified default `close_to_close` matches legacy behavior and incompatible target/execution pairings raise `ValueError`.

---

## 5. Comparative Benchmark: Legacy vs Corrected Target Contracts

Evaluated on the standardized `fixture_bars(n=300, seed=42)` dataset ($N_{\text{train}}=230\text{--}231$, $N_{\text{test}}=58$, Long-Only, initial capital $\$100,000$, standard 10 bps transaction costs).

### 5.1 Single-Split Benchmark Comparison Table

| Strategy | Contract | Gross Return | Net Return | Sharpe | Max Drawdown | Trades | Orders | Round Trips | One-Sided Turnover | Two-Sided Turnover | Transaction Costs | Market Exposure |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Buy & Hold** | **Legacy (c2c)** | +1.62% | +1.42% | 0.80 | -5.44% | 1 | 2 | 1 | 1.00x | 2.01x | $201.42 | 98.3% |
| | **Aligned (o2o)**| +1.32% | +1.12% | 0.25 | -5.54% | 1 | 2 | 1 | 1.00x | 2.01x | $201.12 | 98.3% |
| **Cash Baseline** | **Legacy (c2c)** | 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| | **Aligned (o2o)**| 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| **Historical Mean** | **Legacy (c2c)** | 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| | **Aligned (o2o)**| 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| **ElasticNet Rule** | **Legacy (c2c)** | 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| | **Aligned (o2o)**| +0.65% | +0.45% | 0.00 | 0.00% | 1 | 2 | 1 | 1.00x | 2.00x | $200.45 | 1.7% |
| **Calibrated Clf** | **Legacy (c2c)** | 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| | **Aligned (o2o)**| 0.00% | 0.00% | N/A | 0.00% | 0 | 0 | 0 | 0.00x | 0.00x | $0.00 | 0.0% |
| **SignalBlendEnsemble**| **Legacy (c2c)** | +0.75% | +0.15% | -0.37 | -0.97% | 3 | 6 | 3 | 2.99x | 5.98x | $597.66 | 5.2% |
| | **Aligned (o2o)**| -1.59% | -3.55% | -1.57 | -3.98% | 10 | 20 | 10 | 9.78x | 19.54x | $1,953.68 | 20.7% |
| **GatedConviction** | **Legacy (c2c)** | +0.75% | +0.15% | -0.37 | -0.97% | 3 | 6 | 3 | 2.99x | 5.98x | $597.66 | 5.2% |
| | **Aligned (o2o)**| -1.59% | -3.55% | -1.57 | -3.98% | 10 | 20 | 10 | 9.78x | 19.54x | $1,953.68 | 20.7% |
| **Ridge Rule** | **Legacy (c2c)** | -2.37% | -4.49% | -1.03 | -3.77% | 11 | 22 | 11 | 10.61x | 21.19x | $2,118.66 | 27.6% |
| | **Aligned (o2o)**| -1.04% | -3.18% | -1.18 | -5.90% | 11 | 22 | 11 | 10.69x | 21.37x | $2,136.67 | 32.8% |

### 5.2 Walk-Forward Expanding-Window Benchmark (5 Outer Folds)

Evaluated across 5 expanding folds with causal purge gap = 1 bar under 10 bps standard transaction friction:

| Strategy | Target Horizon | Mean Net Return | Mean Sharpe | Mean Max Drawdown | Total Trades |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **Cash Baseline** | `open_to_open` | **0.00%** | N/A | **0.00%** | 0 |
| **Historical Mean** | `open_to_open` | **0.00%** | N/A | **0.00%** | 0 |
| **ElasticNet Rule** | `open_to_open` | **0.00%** | N/A | **0.00%** | 0 |
| **Buy & Hold** | `open_to_open` | -0.56% | 0.28 | -7.08% | 5 |
| **SignalBlendEnsemble** | `open_to_open` | -1.30% | -0.54 | -4.98% | 22 |
| **GatedConvictionEnsemble** | `open_to_open` | -1.30% | -0.54 | -4.98% | 22 |
| **Ridge Rule** | `open_to_open` | -1.33% | -3.32 | -1.75% | 10 |
| **Calibrated Classifier** | `open_to_open` | -3.10% | -1.39 | -5.85% | 19 |

### 5.3 Methodological Analysis of Before/After Evidence

1. **Elimination of Timing-Mismatch Alpha:**  
   In Phase P1.5, `SignalBlendEnsemble` appeared to deliver positive net returns (+0.15% net, 3 trades) because it predicted close-to-close returns ($\ln(C_{t+1}/C_t)$) that partially occurred overnight before the strategy entered at $O_{t+1}$. Under the mathematically aligned tradable target $\ln(O_{t+2}/O_{t+1})$, the strategy trades 10 times, incurs $\$1,953.68$ in transaction costs, and yields **$-3.55\%$ net return**.
2. **Turnover Arithmetic:**  
   Recording both one-sided ($9.78\times$) and two-sided ($19.54\times$) turnover clarifies the fee burden. Over 58 days, trading nearly $20\times$ notional capital erodes approximately $1.95\%$ of capital purely in transaction friction (at 10 bps/side).
3. **No Premature Optimization:**  
   As instructed, we have **not** artificially altered the conviction threshold (e.g. from 0.40 to 0.52) or introduced arbitrary minimum holding periods to inflate historical backtest returns. Parameter tuning must be performed in Phase P1.6 through dedicated cross-validation, not post-hoc curve fitting.

---

## 6. Known Limitations and Scope Boundaries

1. **Intraday Liquidity & Market Impact:**  
   The execution simulation assumes orders are filled at the opening print ($O_{t+1}$) with 5 bps adverse price impact. For large capital allocations (e.g. $>\$10\text{M}$), institutional volume participation algorithms (VWAP/TWAP) would be required.
2. **Daily Bar Settled Candle Assumption:**  
   Features strictly assume finalized end-of-day daily candles. Intraday feature calculations require dedicated intraday volume adjustments.
3. **Phase P1.6 Boundary:**  
   P1.5.1 is strictly restricted to target alignment and execution reconciliation. No live trading, position sizing optimization, or automated execution harnesses have been implemented.

---

## 7. Verification Verdict & Next Steps

### Final Verdict: **PASS**

All 5 core requirements of Phase P1.5.1 are fully satisfied:
- [x] Complete timing contract mathematically formalized and documented.
- [x] Coherent tradable targets implemented (`open_to_open`, `open_to_close`, `next_close_to_close`) with backward compatibility for `close_to_close`.
- [x] Strict target/execution compatibility validation enforced.
- [x] Turnover transparency: both one-sided and two-sided turnover reported with order and round-trip counts.
- [x] 10 dedicated adversarial tests passing (zero failures).
- [x] 234 / 234 passing tests across the full regression suite.
- [x] Zero changes to production webapp CSRF security configuration.

**STOP GATE:** Phase P1.5.1 is complete. No work on Phase P1.6 will commence until user authorization is received following independent review.
