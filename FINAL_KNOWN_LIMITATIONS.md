# FINAL KNOWN LIMITATIONS AND RISK DISCLOSURES

**Project:** `stock_prediction_python`  
**Repository:** `E:\Projects\stock_prediction_python`  
**Date:** 2026-11-03  
**Status:** Canonical Reference Document  

---

## 1. Econometric and Modeling Limitations

### 1.1 Bull Market Cash Drag
In sustained, strong upward trends (e.g. `AAPL` +31.86% over 2 years), the `GatedConvictionEnsemble` underperforms passive `Buy & Hold`. Because daily returns have a very low signal-to-noise ratio ($R^2 < 0.05$), the ensemble's regularized shrinkage and conviction gating ($c=0.40$) deliberately refuse low-confidence trades, holding cash during periods when a blind long position would have profited. This cash drag is the necessary mathematical cost of downside protection.

### 1.2 Low Signal-to-Noise Ratio (SNR) in Daily Equities
Asset price changes at the daily frequency exhibit high noise, stochastic volatility, and fat-tailed return distributions. Cross-validated $R^2$ on out-of-sample log returns typically hovers near zero or is slightly negative. Point predictions of exact prices must never be interpreted as precise forecasts, but rather as statistical conditional expectations with wide prediction intervals.

### 1.3 Static vs Regime-Aware Weighting
The ensemble blends regularized regression point forecasts and calibrated classifier probabilities using fixed weights ($w_{\text{clf}}=0.50, w_{\text{reg}}=0.50$). While robust across typical market cycles, it does not dynamically transition weights based on macroeconomic regime switches (e.g. hidden Markov models or volatility clustering).

---

## 2. Execution and Backtesting Limitations

### 2.1 Daily Candle Fill Approximations
The backtesting engine simulates trade execution at the daily Open ($Open_{t+1}$) for `next_open` or daily Close ($Close_{t+1}$) for `next_close`. In live trading:
- Market orders at the open are subject to auction volatility and uncrossing imbalances.
- Limit orders may fail to fill if market prices move rapidly away from the limit price.
- Large block orders incur non-linear market impact beyond the modeled constant slippage (2.0 bps).

### 2.2 Short-Selling and Borrow Costs
While `RealisticBacktestEngine` supports short-side positions (`allow_short=True`), it models shorting friction using standard transaction costs and does not explicitly account for:
- Hard-to-borrow (HTB) fees or negative borrow rebate rates.
- Locate requirements under SEC Regulation SHO.
- Short squeeze recall risk or forced buy-in dynamics.

### 2.3 Whole-Position Allocation Assumption
The backtesting engine assumes an all-in / all-out binary capital allocation (100% position vs 100% cash). While this clearly highlights signal quality and eliminates multi-asset portfolio rebalancing confounding factors, live institutional execution typically uses continuous volatility targeting or fractional Kelly sizing.

---

## 3. Market Data and Provider Dependencies

### 3.1 Upstream Data Provider Fragility
The system primary provider is Yahoo Finance (`yfinance`), which is subject to:
- Unannounced API rate limits or HTTP 429 throttling.
- Occasional missing dividend/split adjustments or backfilled data revisions.
- Incomplete intraday volume bars during active trading hours (which distorts stationary volume ratio features if partial candles are not dropped).

### 3.2 Survivorship Bias in Asset Selection
Testing was conducted on established, highly liquid large-cap equities (`AAPL`, `RELIANCE.NS`). Applying these models to small-cap or illiquid universes without accounting for delisted securities, widening bid-ask spreads, and liquidity dry-ups would introduce significant survivorship bias.

---

## 4. Test Suite and Legacy Harness Debt

### 4.1 Pre-P0 Web Route Unit Tests
There are 28 known test failures in `test_v18_jobs.py` (3), `test_v19_routes.py` (6), and `test_v20_security.py` (19).
- **Cause**: These tests were authored prior to the P0 milestone and issue raw HTTP POST requests without the session-bound `X-CSRF-Token` header.
- **Safety Policy**: In compliance with strict engineering constraints, CSRF protection is never disabled or weakened to make tests pass.
- **Remediation**: The test fixtures should be updated in a future maintenance sprint to inject valid session tokens into test client sessions.

---

## 5. Regulatory and Operational Boundaries

### 5.1 Prohibition of Live Capital Deployment
The software in this repository is strictly an educational, academic, and research platform. It is **NOT** authorized or intended for unattended live capital deployment. Real-money algorithmic trading requires:
1. Low-latency Direct Market Access (DMA) or FIX protocol broker interfaces.
2. Real-time pre-trade risk controls (Fat Finger limits, SEC Rule 15c3-5 compliant filters).
3. Redundant disaster recovery hardware with automated heartbeat failsafes.
4. Formal legal and regulatory registration (e.g. SEC/FINRA/SEBI broker-dealer compliance).

Antigravity AI and the project authors disclaim all liability for financial losses incurred from deploying these models in live trading environments.
