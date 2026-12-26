# Final Quality Scorecard

Independent rubric scoring (20/15/15/15/15/10/5/5 = 100) and AI-slop scoring (0–100, lower is better). Scored from direct code inspection, reproduced bugs, live probes, benchmarks, and executed test suites — not copied from Claude's reports.

## 8-Dimension Quality Rubric (100 Points)

| Dimension | Max | Claude (`bfe51e2`) | Antigravity (`47b8f72`) | Antigravity (`audit/antigravity-excellence`) | Rationale |
|---|---:|---:|---:|---:|---|
| Functional correctness | 20 | 16.0 | **14.5** | **16.5** | `47b8f72` fixed paper limits, web order route, and entry closes, but left 3 bugs in `models/backtesting.py` (short `gross_cash`, long `entry_commission`, Sortino) + `NaN` fail-open in `paper_portfolio_value`. All fixed on `audit/antigravity-excellence`. |
| Security and privacy | 15 | 13.0 | **12.5** | **13.0** | Live trading off, CSRF/auth strong, `vercel.json` headers restored. Deductions: live `/demo` (`346af0d`) still lacks CSP/anti-framing headers, local Py 3.11.0 gets `soupsieve==2.10` (Render 3.11.9 & CI get `4.1.6`), `pillow==13.0.0` advisory. Fail-closed `NaN` guard adds +0.5. |
| Reliability and fault tolerance | 15 | 11.5 | **11.0** | **11.5** | Atomic writes, locks, fail-closed missing quotes. Still capped by ephemeral disk on free Vercel host, stale `render.yaml` CORS origin, and cached-outage quotes accepted by `is_usable_quote`. Duplicate-date fix adds +0.5. |
| Architecture and maintainability | 15 | 9.5 | **9.0** | **9.0** | Dual forecasting stacks, dual backtest engines (directly caused S5 to miss `models/backtesting.py`), dual web UIs, duplicated `ws.js`. |
| Test quality and verification | 15 | 13.0 | **13.5** | **14.0** | All 2,029/2,029 pytest tests pass (incl. all 32 Cosmic tests with isolated `astronomy-engine==2.1.19`) + 58/58 `webapp/test_app.py`. Existing backtest tests missed short `gross_return_pct`, `entry_commission`, and Sortino. +11 regression tests bring score to 14.0. |
| Performance and resources | 10 | 6.5 | **7.5** | **7.5** | Independently measured `import wsgi`: **1.670 s vs 3.357 s (-50.3%)**, RSS **124.6 MB vs 213.8 MB (-89.2 MB / -41.7%)**, `tracemalloc` **73.8 vs 139.5 MB (-47.1%)**. Live warm endpoints 359–613 ms. |
| Simplicity (little AI slop) | 5 | 2.5 | **2.5** | **2.5** | 47 unused imports removed and honest "Research Workstation" branding are real gains; ~5k LOC unused calibrated stack, dual engines, and duplicated `ws.js` remain. |
| Documentation and operation | 5 | 3.5 | **3.0** | **3.0** | Complete `.env.example` and honest README, but no `LICENSE`, stale `webapp/app.py` auth docstring, stale `render.yaml` CORS URL, Claude docs predating `47b8f72`, and omitted `soupsieve` marker note. |
| **Total** | **100** | **75.5** | **73.5** | **77.0** | |

## AI-Slop Score Breakdown (0 = Clean, 100 = Worst)

| Component | Max | Claude (`bfe51e2`) | Antigravity (`47b8f72`) | Antigravity (`audit/antigravity-excellence`) | Notes |
|---|---:|---:|---:|---:|---|
| Look and wording | 15 | 7.5 | **7.0** | **7.0** | Branding improved; `/api/health` still emits `stock-prediction-ensemble`. |
| Substance behind claims | 25 | 6.5 | **7.5** | **6.0** | S5 claimed fixed while `models/backtesting.py` stayed broken; docs predated `47b8f72`. Fixed on `audit/antigravity-excellence`. |
| Code bloat / duplication | 20 | 9.5 | **10.5** | **10.5** | Dual backtest engines, ~5k LOC unused calibrated stack, duplicated `ws.js`, unused `sigma_err`. |
| Documents | 15 | 8.5 | **9.0** | **9.0** | No `LICENSE`, stale `webapp/app.py` docstring, `9fa6477` vs `47b8f72` lag. |
| Usefulness | 15 | 5.5 | **5.5** | **5.5** | No model beats naive baseline; forecasting disabled on free Vercel tier. |
| Engineering habits | 10 | 2.0 | **2.5** | **2.5** | Missing backtest accounting assertions; global lock drift. |
| **Total** | **100** | **39.5** | **42.0** | **40.5** | |

## Overall Verdict

**READY FOR OWNER REVIEW & CONTROLLED DEPLOYMENT** once the owner decides on:
1. Merging/cherry-picking `audit/antigravity-excellence` (keeps `fix/engineering-excellence` @ `47b8f72` intact for comparison).
2. Redeploying Vercel to restore `/demo` security headers (currently live on `346af0d`).
3. Updating `render.yaml:36` `CORS_ALLOWED_ORIGINS` and adding a repository `LICENSE`.
4. Optional future cleanup: retire/consolidate the secondary calibrated stack (`models/`) and dual backtest engines.
