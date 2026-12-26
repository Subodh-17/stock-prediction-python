# Engineering Upgrade Report (`audit/antigravity-excellence`)

**Base branch:** `fix/engineering-excellence` @ `47b8f7277fd88bf7c25d826fbd5ce5093347c3dc` (left untouched)  
**Upgrade branch:** `audit/antigravity-excellence` (local only — no push, no merge, no deploy)

## Changes Applied

1. **`models/backtesting.py`**
   - Line 471–476: Fixed Sortino ratio downside deviation to compute RMS shortfall across **all** days (`np.minimum(excess_returns, 0.0)`), matching `backtest.py` and the standard MAR definition.
   - Line 855 & Line 1015: Included `current_trade.entry_commission` in multi-day LONG `net_pnl` calculation (both mid-run exits and end-of-simulation liquidation), reconciling per-trade PnL with portfolio equity and matching intraday LONG / short exits.
   - Line 940: Fixed short-entry `gross_cash` accounting from `-=` to `+=` so `gross_portfolio_value` and `gross_return_pct` are accurate on short and long-short backtests.

2. **`trading/risk_manager.py`**
   - Lines 162–188: Hardened `paper_portfolio_value()` to reject boolean, non-numeric, non-finite (`NaN`/`inf`), or non-positive target `price`, non-finite `cash`, and non-finite holding `qty` with `RiskLimitError` (fail-closed).

3. **`webapp/api_v2.py`**
   - Lines 1306–1307: Added index deduplication and sorting (`df[~df.index.duplicated(keep="last")].sort_index()`) in `backtest_calibrated()` immediately after `drop_partial_bar()`, matching `data_loader.py:1227` so `df.loc[dataset.entry_dates_test, "Close"]` cannot misalign on duplicate/unsorted provider bars.

4. **`tests/test_v30_antigravity_regressions.py`** (11 new regression tests)
   - Short-entry and held-to-end `gross_return_pct` parity at zero cost
   - Multi-day LONG `net_pnl` vs cash equity reconciliation (mid-run exit + end-of-run liquidation)
   - `models/backtesting.py` Sortino definition parity with all-days downside deviation
   - `paper_portfolio_value` fail-closed `RiskLimitError` across `NaN`/`inf`/negative inputs (5 parametrized cases)
   - `POST /api/v2/backtest/calibrated` with duplicate & shuffled bar dates

## Verification After Fixes

- **Targeted regression suite (12 files):** `test_v30_antigravity_regressions.py`, `test_v29_portfolio_limits.py`, `test_p1_5_backtesting.py`, `test_p1_5_1_target_alignment.py`, `test_p1_5_2_hardening.py`, `test_p1_5_3_purge_hardening.py`, `test_p1_6_strategy_evaluation.py`, `test_p1_7_integration.py`, `test_phase_improvements.py`, `test_startup_imports.py`, `test_v24_vercel_headers.py`, `test_s1_deploy_consistency.py`
  - Run 1: **258 passed, 1 failed** (typo in new test mocking `config.FORECASTING_ENABLED` instead of `config.is_forecasting_enabled`).
  - Run 2 (after 1-line test fix): `tests/test_v30_antigravity_regressions.py` → **11 passed in 3.88s (exit 0)**.
- **Full pre-fix baseline on `47b8f72`:** **2,029 / 2,029 pytest passed** (zero skips, zero failures, including all 32 Cosmic tests) + **58 / 58 `webapp/test_app.py`**.

## Intentionally Deferred (Owner Decisions / Out of Scope)

- `render.yaml` (`CORS_ALLOWED_ORIGINS` stale URL) — left untouched per strict no-Render-edit constraint.
- Deploying `vercel.json` header restoration to production — no push/deploy allowed.
- Removing ~5,000 LOC calibrated `models/` stack, merging dual backtest engines, deduplicating `ws.js`, choosing a `LICENSE`, connecting persistent database for Vercel hosting — structural/owner decisions.
- Updating `models/ensemble_and_calibration.py:1125` unused `sigma_err` and stale `webapp/app.py` docstring / `/api/health` service string — trivial P3 hygiene, kept out of minimal fix diff.
