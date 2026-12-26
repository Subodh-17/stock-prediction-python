# Regression and Security Report

## Confirmed Defects & Regressions Found (Not Fixed by Claude)

| ID | Severity | Location | Finding | Status |
|---|---|---|---|---|
| AG-1 | **P1** | `models/backtesting.py:940` | **Short entry `gross_cash` sign bug:** `gross_cash -= n_shares * exec_price` instead of `+=`. Combined with `gross_pv = gross_cash - abs(gross_shares) * mark_price`, shorting double-subtracts notional. Reproduced: `[1, -1, 0]` zero-cost test returned `gross_return_pct = -190.0%` vs `net_return_pct = +30.0%` (**220 pp error**). | **Fixed** on `audit/antigravity-excellence` |
| AG-2 | **P1** | `models/backtesting.py:855, 1015` | **Multi-day LONG `net_pnl` omits `entry_commission`:** `cost_basis` equals `entry_notional` (without fee), so mid-run exit and end-of-run liquidation both overstate `net_pnl` (and therefore `return_pct`, `win_rate_pct`, `profit_factor`). Reproduced: `trade.net_pnl = -99.9001` vs actual cash PnL `-199.8002` (diff = exact `entry_commission` `99.9001`). Intraday LONG and short exits already deducted `entry_commission`. | **Fixed** on `audit/antigravity-excellence` |
| AG-3 | **P2** | `models/backtesting.py:471-476` | **Sortino bug missed by Claude's S5:** Computed RMS over `excess_returns[excess_returns < 0.0]` only instead of ALL days (`np.minimum(excess_returns, 0.0)`). Reproduced: `0.782343` vs exact definition `1.018745`. | **Fixed** on `audit/antigravity-excellence` |
| AG-4 | **P2** | `trading/risk_manager.py:162-179` | **`paper_portfolio_value` fails open on `NaN`:** `if qty <= 0: continue` lets `NaN` flow into `total = NaN`, causing downstream limit checks to evaluate `False` and skip blocking. Reproduced: returned `(nan, nan)`. | **Fixed** on `audit/antigravity-excellence` (fail-closed `RiskLimitError` for non-finite `qty`, `cash`, or `price <= 0`) |
| AG-5 | **P2** | `webapp/api_v2.py:1305` | **Duplicate/unsorted bar dates in `backtest_calibrated`:** `data_loader.prepare_log_return_regression_data` deduplicates/sorts into `df_clean`, whereas `backtest_calibrated` indexed raw `df` via `df.loc[dataset.entry_dates_test, "Close"]`, causing length mismatch or crash on duplicate dates. | **Fixed** on `audit/antigravity-excellence` |
| AG-6 | **P2** | Live `https://stock-prediction-python.vercel.app/demo` | **Live `/demo` missing security headers:** Production still serves `346af0d`, returning `/demo` without `Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options`, or `Referrer-Policy` (and with `Access-Control-Allow-Origin: *`). Fixed in `vercel.json` at `b7fb05e`, awaiting owner deploy. | Open (deploy required) |
| AG-7 | **P2** | `render.yaml:36` | **Stale `CORS_ALLOWED_ORIGINS`:** Points to dead `https://stockpredictionpython.vercel.app` (404) instead of `https://stock-prediction-python.vercel.app`. Not modified per Render safety rule. | Open (owner decision) |
| AG-8 | **P3** | `portfolio_analytics.py:105-117` | `is_usable_quote()` does not reject `"served_cached_during_outage"` in `quality_flags`, unlike `webapp/api_v2.py:1877` for SELLs. | Documented |
| AG-9 | **P3** | `models/ensemble_and_calibration.py:1125` | Unused local variable `sigma_err` flagged by `pyflakes`. | Documented |
| AG-10 | **P3** | `webapp/app.py:13-14`, `/api/health` | Stale docstring claiming "no authentication layer"; `/api/health` service string still says `stock-prediction-ensemble`. | Documented |

## Security Posture Verification

- **Live trading lock:** `ENABLE_LIVE_TRADING=false` verified; live routes fail closed in `webapp/test_app.py` (no operator secret → 403, short secret → 403, wrong secret → 401, forged token → 403, wrong phrase → cancelled, `execute_trade_decision` never called).
- **Auth & CSRF:** Live `/` redirects `302 → /login?next=/`; `/api/v2/auth/status` reports `auth_enabled: true, authenticated: false` with CSRF token; session cookie has `Secure; HttpOnly; Path=/; SameSite=Lax`.
- **Secrets & packaging:** `package_release.py` archive (293 files, 1.89 MB) verified clean with `--verify` against manifest & SHA-256. No secrets tracked or exposed.
- **Dependency nuance (`requirements-constraints-py311.txt:90-92`):** Claude's `SECURITY_REVIEW.md` noted `soupsieve 2.10` without clarifying the environment marker:
  - `soupsieve==4.1.6 ; python_full_version >= "3.11.5"` (Render 3.11.9 & CI receive the patched version)
  - `soupsieve==2.10 ; python_full_version < "3.11.5"` (local Python 3.11.0 receives 2.10 due to regex compatibility)
  - `pillow==13.0.0` remains pinned in both `requirements-lock.txt` and `requirements-constraints-py311.txt`.
- **Risk limit fail-closed hardening:** `paper_portfolio_value` now raises `RiskLimitError` on non-finite cash, holding quantity, or price (`<= 0` or `NaN`/`inf`), eliminating the fail-open path.
- **No regressions from `8536408` or `bfe51e2`:** `_native_preload.preload()` runs before TensorFlow import; `test_v18_native_preload.py` and `test_startup_imports.py` both pass.
