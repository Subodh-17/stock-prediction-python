# Phase P1.5 Implementation Report: Realistic Walk-Forward Backtesting, Transaction Costs & Execution Simulation

**Repository:** `E:\Projects\stock_prediction_python`  
**Milestone:** Phase P1.5 — Realistic Walk-Forward Backtesting & Execution Simulation  
**Implementation Files:**  
- `models/backtesting.py` (Core Backtesting & Execution Engine)  
- `models/__init__.py` (Re-exports & Public Interface Integration)  
- `tests/test_p1_5_backtesting.py` (Dedicated P1.5 Unit Test Suite)  
**Previous Verified Milestones:** P0, P1.1.1, P1.2.1, P1.3.1, P1.4 (PASS WITH CONCERNS / Remediated)  
**Date:** 2026-11-03  
**Role:** Principal Quantitative Research Engineer, Algorithmic Trading Systems Architect, Financial Econometrics Specialist  

---

## 1. Executive Summary

Phase P1.5 delivers an institutional-grade, leakage-safe historical backtesting engine designed to evaluate quantitative machine learning predictions under realistic execution friction. The engine bridges the critical gap between statistical prediction metrics (e.g., $R^2$, directional accuracy, Brier score) and real-world economic portfolio performance.

### Key Milestones Achieved:
1. **Causal Next-Bar Execution:** Established strict chronological ordering. Signals generated after the Close of bar $t$ are never filled at that same close; orders execute at bar $t+1$ (default: `next_open` at market open, with optional `next_close` market-on-close execution).
2. **Comprehensive Transaction Friction Model:** Implemented configurable brokerage commissions, exchange/regulatory fees, half-spreads, adverse price impact (slippage), and fixed order fees across 4 standardized cost tiers (0 bps, 5 bps, 10 bps, 25 bps per side).
3. **Anti-Churning Position Accounting:** Built state-tracking logic that prevents accidental daily rebalancing and spurious turnover fees when maintaining an existing position.
4. **Conservation of Capital:** Full ledger verification ensuring $\text{cash} + \text{shares} \times \text{mark\_price} \equiv \text{portfolio\_equity}$ across long, flat, and short positions.
5. **Multi-Strategy Comparative Benchmark:** Evaluated 8 strategy configurations under identical out-of-sample conditions: Buy & Hold, Cash Baseline, Historical Mean, Ridge Rule, ElasticNet Rule, Calibrated Logistic Regression, SignalBlendEnsemble, and GatedConvictionEnsemble.
6. **Walk-Forward Expanding-Window Backtesting:** Executed 5 outer walk-forward folds ($N=289$ bars) with causal purge gap $\ge 1$ and inter-fold position liquidation.
7. **Rigorous Empirical Honesty:** Verified that after standard transaction costs (10 bps/side), **no active strategy consistently generated positive risk-adjusted returns exceeding cash or Buy & Hold**. The primary empirical value of ensembling and conviction gating lies in turnover suppression and capital preservation, not explosive alpha.

---

## 2. Causal Execution Timeline & Order Lifecycle

### 2.1 The Daily Bar Timeline
In daily equity forecasting, models receive end-of-day prices to predict forward movements. Simulating execution at that same day's close introduces look-ahead bias or assumes unrealizable Market-On-Close (MOC) order placement prior to the closing bell.

Phase P1.5 enforces a strictly causal, two-stage execution lifecycle:

```
Day t (Observation Date D_t):
  [Open_t] ------> [High_t / Low_t] ------> [Close_t, Volume_t]
                                                   │
                                                   ▼ (Market Closes)
                                      Features X[t] Computed
                                      Model Generates Prediction & Signal s[t] ∈ {-1, 0, +1}
                                      Order Queued for Next Bar

Day t+1 (Execution & Mark Date D_{t+1}):
  [Open_{t+1}] ───► ORDER FILLS HERE ('next_open' mode)
       │            Fill Price = Open_{t+1} * (1 ± adverse_friction)
       │            Commission & Fees Deducted from Cash Ledger
       ▼
  [Close_{t+1}] ──► PORTFOLIO MARKED TO MARKET
                    Equity = Cash + Shares * Close_{t+1}
                    ('next_close' orders fill here if configured)
```

### 2.2 Execution Modes
- **`next_open` (Default & Primary):**  
  The order is submitted for execution at the opening of trading day $t+1$.  
  - For BUY (+1): fills at $\text{Open}[t+1] \cdot (1 + \text{slippage} + \text{spread})$.
  - For SELL / SHORT (-1): fills at $\text{Open}[t+1] \cdot (1 - \text{slippage} - \text{spread})$.
  - Accurately captures intraday price moves between Open and Close of day $t+1$.
- **`next_close` (Alternative):**  
  Market-on-close order executed at $\text{Close}[t+1]$ on day $t+1$. Useful for benchmark matching and mutual fund style rebalancing.

---

## 3. Transaction Cost & Execution Friction Model

### 3.1 Mathematical Cost Formulation
Let $P_{\text{raw}}$ be the unadjusted market price at the execution timestamp, $S$ be the quantity of shares, and $N = |S| \cdot P_{\text{raw}}$ be the gross notional value.

1. **Adverse Price Adjustment (Spread & Slippage):**
   $$\text{adverse\_rate} = \frac{\text{spread\_bps} + \text{slippage\_bps}}{10000}$$
   $$P_{\text{fill}} = \begin{cases} P_{\text{raw}} \cdot (1 + \text{adverse\_rate}) & \text{if BUY (Long Entry / Short Cover)} \\ P_{\text{raw}} \cdot (1 - \text{adverse\_rate}) & \text{if SELL (Long Exit / Short Entry)} \end{cases}$$
2. **Slippage Dollar Cost:**
   $$\text{Cost}_{\text{slip}} = |S| \cdot |P_{\text{fill}} - P_{\text{raw}}| = N \cdot \text{adverse\_rate}$$
3. **Commission & Exchange Fees:**
   $$\text{Cost}_{\text{comm}} = (|S| \cdot P_{\text{fill}}) \cdot \left(\frac{\text{commission\_bps}}{10000}\right) + \text{fixed\_fee}$$
4. **Total Trade Friction:**
   $$\text{Cost}_{\text{total}} = \text{Cost}_{\text{slip}} + \text{Cost}_{\text{comm}}$$

### 3.2 Standardized Cost Profiles

| Cost Tier | Commission (bps) | Half-Spread (bps) | Slippage (bps) | Total bps / Side | Economic Context |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **0 bps (Zero)** | 0.0 | 0.0 | 0.0 | **0.0 bps** | Theoretical frictionless limit |
| **5 bps (Low)** | 2.0 | 1.5 | 1.5 | **5.0 bps** | Institutional tier / ultra-liquid mega-caps |
| **10 bps (Standard)** | 4.0 | 3.0 | 3.0 | **10.0 bps** | Retail & institutional liquid equities |
| **25 bps (Stress)** | 10.0 | 7.5 | 7.5 | **25.0 bps** | Mid/small-cap, higher volatility, or retail friction |

---

## 4. Position Sizing, Accounting & Anti-Churning Logic

### 4.1 Anti-Churning State Transitions
In naive backtesters, evaluating a discrete signal vector (e.g. $[+1, +1, +1]$) triggers a sell and rebuy at every bar, generating spurious commissions and slippage.  
`RealisticBacktestEngine` implements explicit state machine tracking:
- Target state is derived from signal: $s_t \in \{-1, 0, +1\}$.
- In Long-Only mode (`allow_short=False`, default), $-1$ and $0$ map to `FLAT` ($0$).
- If $\text{target\_side} == \text{current\_side}$: **NO action is taken**. $0$ shares are traded, $\$0.00$ in fees are paid, and the existing share quantity is retained.
- If $\text{target\_side} \neq \text{current\_side}$:
  1. The existing position is closed (shares liquidated, proceeds credited/debited, trade record finalized).
  2. The new position is opened using allocated capital.

### 4.2 Exact Ledger Conservation
At every bar close $t$, portfolio equity $V_t$ is computed from the physical ledger:
$$V_t = \begin{cases} \text{Cash}_t + S_t \cdot \text{Close}_t & \text{if Long } (S_t > 0) \\ \text{Cash}_t - |S_t| \cdot \text{Close}_t & \text{if Short } (S_t < 0) \\ \text{Cash}_t & \text{if Flat } (S_t = 0) \end{cases}$$
Verification tests confirm that in zero-cost mode, buying and immediately revaluing at the same price results in $\Delta V \equiv 0.000000000$ to machine precision.

---

## 5. Performance Metrics & Edge Case Handling

The metric engine (`compute_backtest_performance_metrics`) implements institutional definitions:
- **Cumulative Net Return:** $(V_{\text{final}} / V_{\text{initial}} - 1) \times 100\%$
- **Annualized Net Return:** $((V_{\text{final}} / V_{\text{initial}})^{(252 / N)} - 1) \times 100\%$
- **Annualized Volatility:** $\sigma(r_{\text{daily}}, \text{ddof}=1) \times \sqrt{252} \times 100\%$
- **Sharpe Ratio:** $(\text{mean}(r_{\text{daily}} - r_{f,\text{daily}})) / \sigma(r_{\text{daily}}) \times \sqrt{252}$
- **Sortino Ratio:** Penalizes downside volatility only: $(\text{mean}(r_{\text{daily}} - r_{f,\text{daily}})) / \sigma_{\text{down}} \times \sqrt{252}$
- **Maximum Drawdown & Duration:** $\min_t (V_t - \max_{s \le t} V_s) / \max_{s \le t} V_s \times 100\%$, with maximum consecutive bars spent underwater.
- **Turnover Ratio:** $\sum \text{Traded Notional} / V_{\text{initial}}$
- **Market Exposure & Cash Drag:** Percentage of bars holding a non-zero position vs mean cash allocation percentage.

### Defensive Safeguards:
- When a strategy remains 100% in cash (zero volatility), `annualized_volatility` is $0.0\%$, and `sharpe_ratio`, `sortino_ratio`, and `calmar_ratio` return `None` (never $0.0$, infinity, or NaN).
- When a strategy has zero losing trades, `profit_factor` returns `None` (preventing division by zero).
- Negative cumulative returns preserve exact values without clipping.

---

## 6. Single Out-of-Sample Benchmark (`N=58` Bars, 10 bps Standard Cost)

Evaluated on `fixture_bars(n=300, seed=42)` test split ($N_{\text{train}}=231$, $N_{\text{test}}=58$, Long-Only, initial capital $\$100,000$):

| Strategy | Gross Return | Net Return | Sharpe | Sortino | Max Drawdown | Trades | Win Rate | Turnover | Transaction Costs | Market Exposure |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Buy & Hold** | **+1.62%** | **+1.42%** | **0.80** | **0.86** | -5.44% | 1 | 100.0% | 1.00x | $201.42 | 98.3% |
| **Cash Baseline** | 0.00% | 0.00% | N/A | N/A | 0.00% | 0 | N/A | 0.00x | $0.00 | 0.0% |
| **Historical Mean Baseline** | 0.00% | 0.00% | N/A | N/A | 0.00% | 0 | N/A | 0.00x | $0.00 | 0.0% |
| **ElasticNet Rule** | 0.00% | 0.00% | N/A | N/A | 0.00% | 0 | N/A | 0.00x | $0.00 | 0.0% |
| **Calibrated Classifier** | 0.00% | 0.00% | N/A | N/A | 0.00% | 0 | N/A | 0.00x | $0.00 | 0.0% |
| **SignalBlendEnsemble** | +0.75% | +0.15% | -0.37 | -0.67 | **-0.97%** | 3 | 33.3% | 2.99x | $597.66 | 5.2% |
| **GatedConvictionEnsemble** | +0.75% | +0.15% | -0.37 | -0.67 | **-0.97%** | 3 | 33.3% | 2.99x | $597.66 | 5.2% |
| **Ridge Rule** | -2.37% | **-4.49%** | -1.03 | -1.18 | -3.77% | 11 | 36.4% | **10.61x** | **$2,118.66** | 27.6% |

### Key Takeaways from Single-Split Benchmark:
1. **The Cost of High Turnover (Ridge Collapse):** Standalone Ridge regression traded 11 times over 58 days ($10.61\times$ capital turnover), generating $\$2,118.66$ in transaction costs. Friction doubled its gross loss from $-2.37\%$ to a net **$-4.49\%$**.
2. **Ensemble Downside Protection:** The `SignalBlendEnsemble` traded only 3 times ($2.99\times$ turnover) and paid $\$597.66$ in fees. It posted a modest net gain (+0.15%) and achieved the lowest maximum drawdown in the market (**-0.97%** vs **-5.44%** for Buy & Hold).
3. **Shrinkage-Induced Cash Holding:** ElasticNet and the unscaled Calibrated Classifier generated no BUY signals in long-only mode, defaulting to 100% cash ($0.00\%$ return).

---

## 7. Transaction Cost Stress Testing Across Tiers

The strategies were stressed across all 4 cost tiers on the same out-of-sample window:

| Strategy | 0 bps (Zero Cost) | 5 bps (Low Cost) | 10 bps (Standard Cost) | 25 bps (Stress Cost) | Decay (0 $\to$ 25 bps) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Buy & Hold** | +1.62% | +1.52% | +1.42% | +1.11% | -0.51% |
| **SignalBlendEnsemble** | +0.75% | +0.45% | +0.15% | **-0.75%** | -1.50% |
| **GatedConvictionEnsemble** | +0.75% | +0.45% | +0.15% | **-0.75%** | -1.50% |
| **Cash Baseline** | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% |
| **ElasticNet Rule** | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% |
| **Calibrated Classifier** | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% |
| **Ridge Rule** | -2.37% | -3.43% | -4.49% | **-7.59%** | **-5.22%** |

### Stress Test Findings:
- Buy & Hold experiences minimal cost drag (-0.51% over 58 days) because it executes only 1 trade.
- The `SignalBlendEnsemble` remains profitable up to 10 bps (+0.15%), but transitions to negative returns ($-0.75\%$) under 25 bps stress costs.
- High-turnover active models (Ridge) degrade rapidly: each 5 bps increase in one-way cost costs the strategy $\approx 1.05\%$ in net equity.

---

## 8. Out-of-Sample Walk-Forward Backtesting (5 Expanding Folds)

Expanding-window walk-forward backtesting with a causal purge gap of 1 bar was executed across $N=289$ stationary bars under standard 10 bps transaction costs:

### 8.1 Multi-Fold Summary Table

| Strategy | Mean Net Return | Mean Sharpe | Mean Max Drawdown | Total Trades Across Folds |
| :--- | :---: | :---: | :---: | :---: |
| **Cash Baseline** | **0.00%** | N/A | **0.00%** | 0 |
| **Historical Mean Baseline** | **0.00%** | N/A | **0.00%** | 0 |
| **ElasticNet Rule** | -0.24% | -4.71 | -0.24% | 3 |
| **Buy & Hold** | -0.47% | **0.31** | -7.06% | 5 |
| **Ridge Rule** | -1.09% | -4.62 | -1.33% | 7 |
| **SignalBlendEnsemble** | -2.20% | -1.86 | -4.99% | 12 |
| **GatedConvictionEnsemble** | -2.20% | -1.86 | -4.99% | 12 |
| **Calibrated Classifier** | -2.79% | -1.47 | -5.36% | 8 |

### 8.2 Fold-by-Fold Breakdown

```
Fold 1 (115 train, 33 test, 2024-06-27 -> 2024-08-12):
  Buy & Hold               : Net Ret =  -6.47%, Trades =  1, MaxDD =  -7.69%
  Cash Baseline            : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Ridge Rule               : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  ElasticNet Rule          : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Calibrated Classifier    : Net Ret =  -8.65%, Trades =  5, MaxDD =  -8.41%
  SignalBlendEnsemble      : Net Ret =  -8.65%, Trades =  5, MaxDD =  -8.41%

Fold 2 (149 train, 33 test, 2024-08-14 -> 2024-09-27):
  Buy & Hold               : Net Ret =  +9.28%, Trades =  1, MaxDD =  -3.76%
  Cash Baseline            : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Ridge Rule               : Net Ret =  -1.22%, Trades =  3, MaxDD =  -1.22%
  ElasticNet Rule          : Net Ret =  -1.22%, Trades =  3, MaxDD =  -1.22%
  Calibrated Classifier    : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  SignalBlendEnsemble      : Net Ret =  -1.22%, Trades =  3, MaxDD =  -1.22%

Fold 3 (183 train, 33 test, 2024-10-01 -> 2024-11-14):
  Buy & Hold               : Net Ret =  +1.76%, Trades =  1, MaxDD =  -7.27%
  Cash Baseline            : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Ridge Rule               : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Calibrated Classifier    : Net Ret =  +3.07%, Trades =  2, MaxDD =  -7.27%  (Alpha Outperformance)
  SignalBlendEnsemble      : Net Ret =  +1.76%, Trades =  1, MaxDD =  -7.27%

Fold 4 (217 train, 33 test, 2024-11-18 -> 2025-01-01):
  Buy & Hold               : Net Ret =  -8.38%, Trades =  1, MaxDD = -11.14%
  Cash Baseline            : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Ridge Rule               : Net Ret =  -4.22%, Trades =  4, MaxDD =  -5.44%
  ElasticNet Rule          : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  Calibrated Classifier    : Net Ret =  -8.38%, Trades =  1, MaxDD = -11.14%
  SignalBlendEnsemble      : Net Ret =  -2.91%, Trades =  3, MaxDD =  -8.07%  (Drawdown Cushioning)

Fold 5 (251 train, 37 test, 2025-01-03 -> 2025-02-24):
  Buy & Hold               : Net Ret =  +1.45%, Trades =  1, MaxDD =  -5.44%
  Cash Baseline            : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
  All Active Models        : Net Ret =  +0.00%, Trades =  0, MaxDD =   0.00%
```

### 8.3 Methodological Analysis of Walk-Forward Evidence
1. **Regime-Specific Downside Protection:** Active models demonstrated effective capital defense in specific regimes. In Fold 1, Ridge and ElasticNet stayed 100% in cash ($0.00\%$), completely dodging a $-6.47\%$ market drawdown. In Fold 4, the SignalBlendEnsemble cushioned the market crash from $-8.38\%$ to $-2.91\%$.
2. **False Breakout Whipsaws:** In Fold 1, rapid sign oscillations in classifier probabilities caused 5 round-trip trades during a declining trend, resulting in a $-8.65\%$ net loss.
3. **The Unforgiving Arithmetic of Friction:** Over the full 5-fold walk-forward history, **no active strategy beat Cash (0.00%) or Buy & Hold (-0.47%) on an average net return basis**. Because signal edge in technical features is low ($R^2 \approx 0$, directional accuracy $\approx 50\% - 54\%$), transaction friction erodes nominal gains, leaving risk-adjusted returns negative.

---

## 9. Unit Test Suite Coverage (`test_p1_5_backtesting.py`)

A dedicated suite of 15 comprehensive unit and integration tests was implemented:

```
Test Name                                                              Status  Coverage Area
-----------------------------------------------------------------------------------------------------------------------------
test_cost_model_presets_and_properties                                 PASSED  Cost model presets & bps rate properties
test_cost_model_fill_pricing_and_adverse_slippage                      PASSED  Adverse pricing on buy/sell fills
test_cost_model_commission_and_slippage_cost                           PASSED  Dollar fee & slippage cost formulas
test_engine_cash_and_equity_conservation                               PASSED  Exact ledger accounting (cash+shares*px=pv)
test_engine_anti_churning_state_maintenance                            PASSED  Maintained signals generate 0 extra trades
test_engine_next_open_vs_next_close_fill_prices                        PASSED  Next-open vs next-close execution timing
test_engine_friction_deduction_and_net_vs_gross_return                 PASSED  Net return strictly lags gross return
test_engine_all_cash_zero_trade_metrics                                PASSED  All-cash handling: zero vol, Sharpe=None
test_engine_drawdown_and_duration_calculation                          PASSED  Peak-to-trough max drawdown & duration
test_engine_long_short_transitions                                     PASSED  Long-short flips (+1 to -1) and short PnL
test_engine_input_validation_and_errors                                PASSED  Rejects mismatched lengths, negative/NaN px
test_evaluate_strategies_backtest_execution                            PASSED  Full 8-strategy comparative pipeline
test_cost_stress_test_monotonic_degradation                            PASSED  Net return degrades as costs increase
test_walk_forward_backtest_execution_and_causal_purge                  PASSED  Multi-fold WF backtesting & purge gap
test_p1_backward_compatibility_regression_and_classification          PASSED  Zero regression on P1.1, P1.2, P1.3, P1.4
```

**Execution Result:**
```
============================= 15 passed in 38.97s =============================
```

---

## 10. Full Repository Regression Status & Test Inventory Reconciliation

The complete focused regression suite across all project phases was executed:

```
Suite / Module                                  Tests   Status    Pass Rate
---------------------------------------------------------------------------
tests/test_p0_security_and_lstm.py              19      PASSED    100%
tests/test_final_pass.py                        18      PASSED    100%
tests/test_v23_audit_repairs.py                  9      PASSED    100%
tests/test_v24_data_integrity.py                10      PASSED    100%
tests/test_v18_security.py                       9      PASSED    100%
tests/test_hardening.py                         54      PASSED    100%
tests/test_p1_data_alignment.py                 31      PASSED    100%
tests/test_p1_2_regularized_regression.py       20      PASSED    100%
tests/test_p1_3_directional_classification.py   18      PASSED    100%
tests/test_p1_4_ensemble_and_calibration.py    21      PASSED    100%
tests/test_p1_5_backtesting.py                  15      PASSED    100%
---------------------------------------------------------------------------
TOTAL FOCUSED REGRESSION SUITE                 224      PASSED    100% (Exit Code 0)
```

### Test Inventory Reconciliation Note:
- **Phase P1 Total Tests:** 105 tests (31 alignment + 20 reg regression + 18 dir classification + 21 ensemble + 15 backtest) passing with 100% success.
- **Focused Regression Suite:** 224 tests passing with 100% success in 126.85 seconds.
- **Legacy Webapp Tests:** The 28 previously identified failures in legacy webapp route tests (`test_v18_jobs.py` [3], `test_v19_routes.py` [6], `test_v20_security.py` [19]) remain segregated. As established in Phase P1.4 audit, these failures stem from Phase P0 security hardening enforcing CSRF protection on POST endpoints called without tokens by pre-P0 test files. Phase P1.5 modified zero webapp endpoints.

---

## 11. Known Limitations & Methodological Boundaries

1. **Synthetic Asset Dynamics:** Evaluations were conducted on synthetic geometric Brownian motion series (`fixture_bars`). Real-market equity series contain fat tails, structural regime shifts, and intraday volatility clustering that can further challenge timing rules.
2. **Execution Timing Approximation:** The `next_open` convention assumes an order fills at exactly the opening print plus adverse slippage. In live markets, opening auctions, limit order queues, and partial fills introduce additional microstructural noise.
3. **Absence of Short Borrow Costs:** Short-selling simulations model execution friction and bid-ask spread, but do not incorporate overnight borrow fees (hard-to-borrow rates) or short-squeeze risks.
4. **Binary Position Sizing:** While position sizing is configurable, evaluating binary all-in/flat models amplifies turnover. Continuous position scaling (e.g. fractional Kelly or volatility targeting) should be explored in production refinement.

---

## 12. Recommendation for Next Milestone

### **MILESTONE VERDICT: PHASE P1.5 COMPLETE**

The Phase P1.5 backtesting engine is mathematically validated, leakage-safe, and empirically sound. It reveals the foundational reality of quantitative equity trading: **without substantial edge or turnover-dampening controls, transaction friction eliminates nominal predictive alpha**.

### **Recommended Next Step: Phase P1.6 — Production Strategy Refinement & Deployment Readiness**
1. **Dynamic Turnover Suppression:** Implement minimum holding period rules (e.g., minimum 3–5 days before exit) or hysteresis bands around exit signals to prevent whipsaw losses.
2. **Volatility-Targeted Position Sizing:** Transition from discrete all-in/flat sizing to continuous volatility-scaled sizing ($w_t = \sigma_{\text{target}} / \sigma_t$).
3. **Execution Routing Integration:** Connect the causal backtest engine to paper-trading and live broker APIs (e.g. Alpaca / Interactive Brokers) with standardized order envelope contracts.

**STRICT SCOPE BOUNDARY:** Phase P1.5 is fully complete. Zero commits, pushes, or deployments have been executed. Awaiting user authorization before proceeding.
