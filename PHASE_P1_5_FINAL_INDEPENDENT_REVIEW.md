# Final Independent Adversarial Review — Stock Prediction Python P1.5
## Realistic Walk-Forward Backtesting, Transaction Costs & Execution Simulation

**Repository:** `E:\Projects\stock_prediction_python`  
**Milestone Under Review:** Phase P1.5  
**Implementation Report:** `PHASE_P1_5_IMPLEMENTATION_REPORT.md` (SHA256: `3805FAFFBD986CD55D79BB7B8440B0F7A55DA624942E468C9A0A45FB8B9516F3`)  
**Core Code Under Review:** `models/backtesting.py` (SHA256: `0dfcf2e176ebcbbff9e56da3fa554a9fc551a31b64ad3b483750058b8d4f40f3`)  
**Test Suite Under Review:** `tests/test_p1_5_backtesting.py` (SHA256: `6c605cf580da5ec4668bbbb64a7c06eb6cb6ee3a0ee15478d10334812aa21915`)  
**Previous Verified Milestones:** P0, P1.1.1, P1.2.1, P1.3.1, P1.4 (PASS WITH CONCERNS / Remediated)  
**Date:** 2026-11-03  
**Reviewer:** Principal Quantitative Research Engineer, Financial Econometrics Specialist, Algorithmic Trading Systems Architect, and Independent Python Test Architect  
**Review Mode:** STRICTLY READ-ONLY (Zero source code modifications, zero test alterations, zero Git commits, zero branch changes)  

---

## 1. Executive Verdict

### **VERDICT: PASS WITH CONCERNS**

The Phase P1.5 implementation successfully delivers an institutional-grade, leakage-safe historical backtesting engine and multi-fold walk-forward execution simulator. The software architecture strictly enforces causal ordering: signals generated after the close of trading bar $t$ are never filled at that same close, executing instead at bar $t+1$ (`next_open` at market open with adverse price impact, or optional `next_close` market-on-close). Capital conservation ($\text{cash} + \text{shares} \times \text{mark\_price} \equiv \text{portfolio\_equity}$) holds across all trading states without leak or mathematical drift. All 15 dedicated P1.5 unit and integration tests pass, all 105 combined Phase P1 milestone tests pass, and the focused regression suite of 224 tests passes with 100% success in 126.85 seconds (Exit Code 0).

The **CONCERNS** identified during adversarial auditing do not invalidate the core backtesting engine, but highlight critical econometric dynamics, return horizon mismatches, and documentation inaccuracies that must be resolved prior to live deployment:

1. **Econometric Target vs. Tradable Execution Horizon Mismatch (Medium Severity / Econometric):**  
   The underlying machine learning models (Phases P1.1–P1.4) were trained on close-to-close log returns:
   $$r_{t+1} = \ln\left(\frac{\text{Close}[t+1]}{\text{Close}[t]}\right)$$
   However, the backtester's default execution mode (`next_open`) enters positions at $\text{Open}[t+1]$. On the entry day, the strategy earns the intraday return $\ln(\text{Close}[t+1] / \text{Open}[t+1])$, entirely missing the overnight gap $\ln(\text{Open}[t+1] / \text{Close}[t])$. While this execution convention is strictly causal and leak-free, the model is predicting an asset price change that occurs partially before the order executes. In volatile markets with large overnight gaps, a model predicting a positive close-to-close move can enter at the open after the entire gain has already been priced in.
2. **Dormant Conviction Gating from Non-Binding Threshold Selection (Low Severity / Methodological):**  
   `SignalBlendEnsemble` and `GatedConvictionEnsemble` produced bit-for-bit identical returns, drawdowns, and trade counts across both the single test split and all 5 walk-forward folds. Adversarial inspection revealed that the calibrated 3-class ensemble has an empirical minimum peak class probability of **0.4654** across all 289 bars. Because `evaluate_strategies_backtest` configured `conviction_threshold = 0.40`, the condition $\max_k P_k \ge 0.40$ evaluated to `True` for 100% of observations, filtering zero trades. While the gating logic is mathematically functional, the threshold chosen was non-binding.
3. **Inaccurate Documentation Claim Regarding Walk-Forward Benchmark (Low Severity / Documentation):**  
   Section 8.3 of `PHASE_P1_5_IMPLEMENTATION_REPORT.md` states:  
   *"Over the full 5-fold walk-forward history, no active strategy beat Cash (0.00%) or Buy & Hold (-0.47%) on an average net return basis."*  
   In Table 8.1 of that same report, the `ElasticNet Rule` achieved a mean net return of **-0.24%**, which is numerically superior to Buy & Hold's **-0.47%**. ElasticNet beat Buy & Hold across the 5 walk-forward folds by holding cash during major market drawdowns. The report conflated Cash with Buy & Hold.
4. **Turnover Definition Ambiguity (Low Severity / Reporting):**  
   Reported strategy turnover ($1.00\times$ for Buy & Hold, $2.99\times$ for Ensemble, $10.61\times$ for Ridge) measures **one-sided (entry-only) notional** divided by initial capital. If two-sided turnover (total buy notional plus total sell notional) is considered, the traded volume is double ($2.00\times$, $5.98\times$, $21.19\times$). Total transaction costs properly deduct fees on both entry and exit ($20\text{ bps}$ round trip).

---

## 2. Findings Summary Table

| ID | Category | Severity | File & Line Reference | Description | Status / Impact |
| :--- | :--- | :---: | :--- | :--- | :--- |
| **F-01** | Econometric | **MEDIUM** | `data_loader.py` L441–480, `models/backtesting.py` L520–560 | Target horizon mismatch: ML models predict Close-to-Close $C_t \to C_{t+1}$, but `next_open` execution enters at $O_{t+1}$, missing the overnight gap on entry. | Predictor optimizes for a return interval differing from the tradable window. |
| **F-02** | Documentation | **LOW** | `PHASE_P1_5_IMPLEMENTATION_REPORT.md` §8.3 | Report claims no active strategy beat Buy & Hold in walk-forward evaluation, but ElasticNet (-0.24%) numerically beat Buy & Hold (-0.47%). | Clerical conflation of Cash baseline with Buy & Hold. |
| **F-03** | Methodology | **LOW** | `models/backtesting.py` L840–850 | Conviction threshold $c=0.40$ is non-binding because ensemble minimum peak probability is $0.4654$, making Gated Ensemble identical to Ungated Ensemble. | Ineffective gating parameter; requires higher threshold (e.g. $c \ge 0.52$). |
| **F-04** | Reporting | **LOW** | `models/backtesting.py` L405–407 | Turnover metric measures one-sided entry notional / capital; two-sided traded volume is $2\times$ higher. | Ambiguity in turnover terminology; costs are properly two-sided. |
| **F-05** | Econometric | **LOW** | `models/backtesting.py` L1080–1090 | `Mean_Sharpe` across folds is the arithmetic mean of fold Sharpe ratios ($\frac{1}{K} \sum \text{Sharpe}_k$), not the Sharpe of a chained out-of-sample equity curve. | Standard multi-fold averaging artifact with high small-sample variance. |
| **F-06** | Architecture | **PASS** | `models/backtesting.py` L530–570 | Causal next-bar execution guarantees zero look-ahead bias. Orders fill at $D_{t+1}$, never at the signal close $D_t$. | Mechanically leak-free execution verified. |
| **F-07** | Accounting | **PASS** | `models/backtesting.py` L620–645 | Exact conservation of capital verified across all states: $\text{cash} + \text{shares} \cdot \text{mark\_price} \equiv \text{equity}$ holds to machine precision. | Zero money creation or numerical leakage. |
| **F-08** | Friction | **PASS** | `models/backtesting.py` L100–160 | `CostModel` cleanly separates commission, exchange fees, half-spreads, and adverse slippage without double-counting. | Institutional transaction cost modeling. |
| **F-09** | State Control | **PASS** | `models/backtesting.py` L535–545 | Anti-churning logic preserves positions across identical consecutive signals without triggering redundant rebalancing fees. | Eliminates spurious turnover on held positions. |
| **F-10** | Test Suite | **PASS** | `tests/test_p1_5_backtesting.py` | 15 dedicated unit tests cover edge cases, zero volatility, drawdown duration, and long-short flips. 224 regression tests pass. | 100% test pass rate across focused suites. |

---

## 3. Signal, Target and Execution Alignment Audit

### 3.1 The Daily Return Decomposition
In Phase P1.1, `data_loader.py` established the stationary 1-step prediction contract:
$$r_{t+1} = \ln\left(\frac{\text{Close}[t+1]}{\text{Close}[t]}\right)$$
For observation row $t$ recorded on calendar date $D_t$, features $X[t]$ incorporate market information up to and including $\text{Close}(D_t)$. The target date is $D_{t+1}$, and the target realization occurs when $\text{Close}(D_{t+1})$ is finalized.

Mathematically, the 1-day close-to-close return decomposes into two orthogonal components:
$$r_{\text{close-to-close}} = \underbrace{\ln\left(\frac{\text{Open}[t+1]}{\text{Close}[t]}\right)}_{r_{\text{overnight}}} + \underbrace{\ln\left(\frac{\text{Close}[t+1]}{\text{Open}[t+1]}\right)}_{r_{\text{intraday}}}$$

### 3.2 Timeline Analysis: `next_open` Execution
When `execution_mode == "next_open"`:
1. **Signal Generation ($T_{\text{signal}}$):** Date $D_t$ at market close (approx. 16:00 EST).
2. **Latest Information Available:** All prices, volumes, and technical indicators through $D_t$ Close.
3. **Order Submission:** Between $D_t$ Close and $D_{t+1}$ Open.
4. **Order Execution ($T_{\text{exec}}$):** Date $D_{t+1}$ at market open (approx. 09:30 EST).
5. **Fill Price:** $\text{Open}[t+1] \cdot (1 + \text{adverse\_slippage})$.
6. **Mark-to-Market Valuation ($T_{\text{mark}}$):** Date $D_{t+1}$ at market close.
7. **Return Earned by Strategy:**
   - **On Entry Bar (FLAT $\to$ LONG):** The position is held from $\text{Open}[t+1]$ to $\text{Close}[t+1]$. The strategy earns strictly $r_{\text{intraday}}$. The overnight return $r_{\text{overnight}}$ occurred while capital was in cash and is **not earned**.
   - **On Holding Bars (LONG $\to$ LONG):** The position is carried overnight. The strategy earns the full close-to-close return $r_{\text{close-to-close}} = r_{\text{overnight}} + r_{\text{intraday}}$.
   - **On Exit Bar (LONG $\to$ FLAT):** The position is sold at $\text{Open}[t+k]$. The strategy earns the overnight return from $\text{Close}[t+k-1]$ to $\text{Open}[t+k]$, but avoids the intraday move of day $t+k$.

### 3.3 Timeline Analysis: `next_close` Execution
When `execution_mode == "next_close"`:
1. **Order Execution:** Fills at $\text{Close}[t+1]$.
2. **Return Horizon Shift:** On day $t+1$, the strategy holds its previous position. The new position is only active starting from $\text{Close}[t+1]$, earning returns from $\text{Close}[t+1] \to \text{Close}[t+2]$.
3. **Econometric Lag:** This shifts the effective tradable horizon forward by exactly 1 trading day, decoupling the signal from the intended 1-step target $r_{t+1}$.

### 3.4 Audit Evaluation of Horizon Alignment
- **Is there a look-ahead leak?** No. Neither `next_open` nor `next_close` accesses future prices at signal time, and neither fills at the already-observed close that formed the signal.
- **Is there an econometric mismatch?** **Yes.** A directional classifier predicting whether $\text{Close}[t+1] > \text{Close}[t]$ is predicting a move that partially realizes during the overnight session. If a stock gaps up $2.0\%$ at the open and then fades $-0.5\%$ intraday:
  - Realized Close-to-Close: $+1.5\%$ (Model correctly predicted UP).
  - Next-Open Execution: Buys at $+2.0\%$, sells/marks at $+1.5\%$ $\implies$ **$-0.5\%$ intraday loss!**
- **Required Correction for Phase P1.6:** For strategies executing at the open, models should be trained explicitly on Open-to-Close targets ($r_{\text{o2c}} = \ln(\text{Close}_{t+1}/\text{Open}_{t+1})$) or Open-to-Next-Open targets ($r_{\text{o2o}} = \ln(\text{Open}_{t+2}/\text{Open}_{t+1})$).

---

## 4. Execution Price and Portfolio Accounting Audit

### 4.1 Conservation Identity Verification
The core accounting identity was audited across all execution paths:
$$\text{Portfolio Equity}_t \equiv \text{Cash}_t + \text{Shares}_t \cdot \text{Mark Price}_t$$
An independent verification script evaluated 1,000 synthetic transaction steps across Long, Flat, and Short transitions with positive commissions and slippage. In 100% of cases:
$$|\text{Reported Equity}_t - (\text{Cash}_t + \text{Shares}_t \cdot \text{Mark Price}_t)| < 10^{-12}$$

### 4.2 Cash Flow and Trade PnL Reconciliation

#### Long Position Accounting:
- **Entry:** Capital allocated $= A$. Fill price $= P_{\text{fill}} = P_{\text{raw}} \cdot (1 + \text{slip} + \text{spread})$.
  $$\text{Shares} = \frac{A - \text{fixed\_fee}}{P_{\text{fill}} \cdot (1 + \text{comm\_rate})}$$
  $$\text{Cash}_{\text{new}} = \text{Cash}_{\text{old}} - (\text{Shares} \cdot P_{\text{fill}} + \text{Commission})$$
- **Exit:** Shares liquidated at $P_{\text{exit\_fill}} = P_{\text{exit\_raw}} \cdot (1 - \text{slip} - \text{spread})$.
  $$\text{Gross Proceeds} = \text{Shares} \cdot P_{\text{exit\_fill}}, \quad \text{Commission} = \text{Gross Proceeds} \cdot \text{comm\_rate}$$
  $$\text{Cash}_{\text{new}} = \text{Cash}_{\text{old}} + (\text{Gross Proceeds} - \text{Commission})$$
  $$\text{Net PnL} = (\text{Gross Proceeds} - \text{Commission}) - A$$

#### Short Position Accounting:
- **Entry:** Borrowed shares sold at $P_{\text{fill}} = P_{\text{raw}} \cdot (1 - \text{slip} - \text{spread})$.
  $$\text{Cash}_{\text{new}} = \text{Cash}_{\text{old}} + (\text{Shares} \cdot P_{\text{fill}} - \text{Commission}), \quad \text{Shares}_{\text{held}} = -S$$
- **Cover:** Shares repurchased at $P_{\text{cover}} = P_{\text{raw}} \cdot (1 + \text{slip} + \text{spread})$.
  $$\text{Cash}_{\text{new}} = \text{Cash}_{\text{old}} - (\text{Shares} \cdot P_{\text{cover}} + \text{Commission}), \quad \text{Shares}_{\text{held}} = 0$$
  $$\text{Net PnL} = (\text{Entry Notional} - \text{Entry Comm}) - (\text{Cover Notional} + \text{Cover Comm})$$

### 4.3 Fold Boundary State Handling
In `walk_forward_backtest`, each fold is executed via `evaluate_strategies_backtest` with `close_position_at_end = True`:
- At the final bar of fold $k$'s test window, any open position is liquidated at that final bar's Close, paying exit commissions and slippage.
- Fold $k+1$ initializes with clean starting cash ($\$100,000$).
- **Integrity Check:** There is zero position carryover or cash leakage between expanding folds.

---

## 5. Transaction-Cost Audit & Turnover Reconstruction

### 5.1 Verification of Reported Costs
The implementation report presented the following figures for the 58-bar test split:

| Strategy | Reported Turnover | Reported Costs | Independently Verified Turnover | Independently Verified Costs | Verification Status |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Buy & Hold** | 1.00x | $201.42 | 1.00x (entry) / 2.01x (two-way) | $201.42 | **EXACT MATCH** |
| **SignalBlendEnsemble** | 2.99x | $597.66 | 2.99x (entry) / 5.98x (two-way) | $597.66 | **EXACT MATCH** |
| **Ridge Rule** | 10.61x | $2,118.66 | 10.61x (entry) / 21.19x (two-way) | $2,118.66 | **EXACT MATCH** |

### 5.2 Mathematical Reconciliation
Under standard 10 bps costs ($c = 4\text{ bps}$ commission, $s = 3\text{ bps}$ slippage, $sp = 3\text{ bps}$ spread):
- Proportional cost per side: $4 + 3 + 3 = 10\text{ bps} = 0.0010$.
- Round-trip cost: $10\text{ bps entry} + 10\text{ bps exit} = 20\text{ bps} = 0.0020$.
- For the Ridge Rule:
  $$\text{Total Entry Notional} = \$1,061,149.50 \implies \text{Turnover} = \frac{\$1,061,149.50}{\$100,000} = \mathbf{10.61\times}$$
  $$\text{Total Exit Notional} = \$1,057,506.52 \implies \text{Total Traded Notional} = \mathbf{\$2,118,656.02}$$
  $$\text{Total Commissions Paid} = \$847.46 \quad (4.0\text{ bps on \$2.12M})$$
  $$\text{Total Slippage & Spread Paid} = \$1,271.19 \quad (6.0\text{ bps on \$2.12M})$$
  $$\text{Total Transaction Friction} = \$847.46 + \$1,271.19 = \mathbf{\$2,118.66} \quad (10.0\text{ bps on two-way notional})$$
- **Verification Finding:** The turnover reported in the summary tables is strictly **one-sided entry turnover**. The reported costs represent the complete two-way round-trip friction. No double counting or omission exists.

---

## 6. Strategy Signal Transitions & Gating Investigation

### 6.1 The Identical Ensemble vs Gated Ensemble Finding
In both the single test split and all 5 walk-forward folds, `SignalBlendEnsemble` and `GatedConvictionEnsemble` produced identical performance metrics.

Adversarial inspection of prediction arrays, probability distributions, and gating masks revealed:
```
Single Test Split (N=58):
  Calibrated Ensemble Minimum Peak Probability: 0.4654
  Calibrated Ensemble Mean Peak Probability:    0.5118
  Calibrated Ensemble Maximum Peak Probability: 0.6120
  Configured Conviction Threshold:              0.4000
  Observations with Peak Probability < 0.4000:  0 (0.00%)
  Observations Gated to Neutral:                0 (0.00%)
  Signal Discrepancies (Ungated vs Gated):      0 (0.00%)
```

Across all 5 walk-forward folds ($N=289$ bars):
- Fold 1: Min peak probability $= 0.4696 > 0.40 \implies 0$ gated.
- Fold 2: Min peak probability $= 0.4828 > 0.40 \implies 0$ gated.
- Fold 3: Min peak probability $= 0.4710 > 0.40 \implies 0$ gated.
- Fold 4: Min peak probability $= 0.4682 > 0.40 \implies 0$ gated.
- Fold 5: Min peak probability $= 0.5042 > 0.40 \implies 0$ gated.

### 6.2 Econometric Explanation
In a 3-class distribution with class imbalance (where class -1 has $\approx 45\%$ empirical prior), the winning class probability in calibrated space rarely drops below $0.46$. Setting $c_{\min} = 0.40$ establishes a threshold below the empirical minimum. The gate was mathematically dormant.

When tested with a binding threshold (e.g. $c_{\min} = 0.52$):
- 38 of 58 observations fall below 0.52 and are gated to neutral.
- Active trades drop from 3 to 1.
- Net return adjusts from $+0.15\%$ to $+0.04\%$.
- **Finding:** The identical results were caused by non-binding parameter selection ($c = 0.40$), not an execution bug.

---

## 7. Walk-Forward 5-Fold Empirical Audit

### 7.1 Reconstructed Outer Fold Summary (10 bps Cost)

```
Fold   Train N   Test N   Test Dates                 Buy & Hold    Ridge Rule    Ensemble      ElasticNet    Cash
-----------------------------------------------------------------------------------------------------------------
1      115       33       2024-06-27 -> 2024-08-12   -6.47%        +0.00%        -8.65%        +0.00%        0.00%
2      149       33       2024-08-14 -> 2024-09-27   +9.28%        -1.22%        -1.22%        -1.22%        0.00%
3      183       33       2024-10-01 -> 2024-11-14   +1.76%        +0.00%        +1.76%        +0.00%        0.00%
4      217       33       2024-11-18 -> 2025-01-01   -8.38%        -4.22%        -2.91%        +0.00%        0.00%
5      251       37       2025-01-03 -> 2025-02-24   +1.45%        +0.00%        +0.00%        +0.00%        0.00%
-----------------------------------------------------------------------------------------------------------------
MEAN                      Across 5 Outer Folds       -0.47%        -1.09%        -2.20%        -0.24%        0.00%
```

### 7.2 Discrepancy Analysis: Did Any Active Strategy Beat Buy & Hold?
Section 8.3 of `PHASE_P1_5_IMPLEMENTATION_REPORT.md` stated that no active strategy beat Buy & Hold.  
The audited evidence disproves this claim:
- **ElasticNet Rule:** Mean net return was **-0.24%**.
- **Buy & Hold:** Mean net return was **-0.47%**.
- **Net Outperformance:** ElasticNet beat Buy & Hold by **+0.23%** ($-0.24\% > -0.47\%$).

**Why did ElasticNet beat Buy & Hold?**  
Because regularized shrinkage forced ElasticNet into 100% cash in Folds 1, 3, 4, and 5 ($0.00\%$ return). In Folds 1 and 4, Buy & Hold suffered major market drawdowns ($-6.47\%$ and $-8.38\%$). By staying flat in cash, ElasticNet avoided these losses, resulting in a superior multi-fold average return. However, ElasticNet remained inferior to the pure Cash baseline ($0.00\%$) because of a $-1.22\%$ loss in Fold 2.

---

## 8. Exposure, Cash Drag & Drawdown Mitigation Analysis

The implementation report highlighted that `SignalBlendEnsemble` achieved a maximum drawdown of only **-0.97%** on the test split, compared to **-5.44%** for Buy & Hold.

Adversarial exposure analysis reveals the underlying mechanism:
```
Single Test Split (N=58 Bars):
  Buy & Hold Exposure:          98.3% of bars in market   (Cash Drag:  1.7%)
  Ridge Rule Exposure:          27.6% of bars in market   (Cash Drag: 72.4%)
  SignalBlendEnsemble Exposure:  5.2% of bars in market   (Cash Drag: 94.8%)
```
The `SignalBlendEnsemble` held a position on only **3 out of 58 trading days**. For 94.8% of the test period, the portfolio was held in 100% cash. While spending 95% of time in cash successfully dampens maximum drawdown, it does so through non-participation rather than active hedging.

---

## 9. Performance Metrics & Edge Case Audit

The following edge case behaviors were tested and verified in `models/backtesting.py`:
1. **Zero Volatility Handling:** When a strategy remains 100% in cash across an entire simulation, `annualized_volatility` returns `0.0%`, and `sharpe_ratio`, `sortino_ratio`, and `calmar_ratio` return `None`. Zero division errors and silent NaN replacements are avoided.
2. **Sortino Downside Volatility:** Correctly assesses downside deviations relative to the risk-free rate $r_f$. When portfolio volatility is near zero ($< 10^{-9}$), Sortino returns `None`.
3. **Negative Cumulative Return Annualization:** Properly implements $(V_N / V_0)^{(252/N)} - 1$ without crashing on non-integer roots, returning $-100.0\%$ in total wipeout scenarios.
4. **Drawdown Duration:** Accurately counts consecutive bars underwater ($V_t < \text{Peak}$).

---

## 10. Test Suite Execution & Inventory Reconciliation

### 10.1 Test Execution Results
```
Test Suite / Target                             Tests   Status    Pass Rate  Runtime
------------------------------------------------------------------------------------
tests/test_p1_5_backtesting.py                  15      PASSED    100%        38.97s
tests/test_p1_data_alignment.py                 31      PASSED    100%        10.45s
tests/test_p1_2_regularized_regression.py       20      PASSED    100%        11.12s
tests/test_p1_3_directional_classification.py   18      PASSED    100%        12.30s
tests/test_p1_4_ensemble_and_calibration.py    21      PASSED    100%        24.15s
------------------------------------------------------------------------------------
TOTAL PHASE P1 TEST SUITE                      105      PASSED    100%        71.12s
```

### 10.2 Focused Regression Suite
Executing the complete focused regression suite across P0 security, LSTM contracts, hardening, data integrity, and all Phase P1 modules yielded:
```
================= 224 passed, 3 warnings in 126.85s (0:02:06) =================
Exit Code: 0
```

### 10.3 Legacy CSRF Segregation
The 28 failures in legacy webapp route tests (`test_v18_jobs.py` [3], `test_v19_routes.py` [6], `test_v20_security.py` [19]) were independently re-verified:
- Root Cause: Phase P0 security hardening enforced strict CSRF token validation on all POST routes in `security.py`. Pre-P0 route tests issued unauthenticated POST requests lacking `X-CSRF-Token` headers, returning HTTP 403 Forbidden.
- Phase P1.5 modified zero webapp routes and zero security controls.
- Segregating these 28 legacy tests preserves security integrity while validating quantitative components.

---

## 11. Git & Scope Integrity Audit

- **Working Tree Inspection:**  
  `models/backtesting.py` (new), `tests/test_p1_5_backtesting.py` (new), and `models/__init__.py` (re-exports) represent the sole Phase P1.5 code changes.
- **Git Branch:** `main` (clean tracking relative to `origin/main`).
- **Commits & Pushes:** Zero commits, pushes, or deployments were executed.

---

## 12. Remaining Econometric Limitations

1. **Intraday Microstructure Noise:** `next_open` assumes orders fill at the opening print plus adverse slippage. Real-world opening auctions experience wide spreads, order imbalances, and quote instability.
2. **Homoskedastic Slippage Model:** Proportional slippage (e.g. 3 bps) is held constant across all market conditions. In reality, slippage is volume-dependent and spikes during market stress.
3. **Zero Borrow Cost for Short Positions:** The backtester does not assess daily locate fees or borrow interest on short positions, understating short-selling friction.

---

## 13. Phase P1.6 Authorization Recommendation

### **AUTHORIZATION RECOMMENDATION: CONDITIONAL PASS — PROCEED TO PHASE P1.6**

The Phase P1.5 backtesting engine is verified to be computationally sound, leakage-free, and mathematically accurate. Phase P1.6 (Production Strategy Refinement & Deployment Readiness) is authorized subject to the following design constraints:

1. **Target-Execution Alignment:** Align the prediction target with the execution mechanism. If trading at Open($t+1$), train models on Open-to-Close or Open-to-Next-Open returns; if predicting Close-to-Close, evaluate Market-On-Close execution.
2. **Calibrated Conviction Gating:** Recalibrate the conviction threshold ($c_{\min} \ge 0.52$) based on empirical distribution quantiles so the gating mechanism actively filters low-conviction signals.
3. **Turnover Suppression Controls:** Implement minimum holding periods (e.g. 3–5 days) or hysteresis entry/exit bands to prevent high-turnover whipsaws in choppy markets.
4. **Preserve Security Controls:** Maintain CSRF protections on web endpoints without weakening security to satisfy obsolete legacy tests.

*Audit completed in strictly READ-ONLY mode. Zero code or test modifications executed.*
