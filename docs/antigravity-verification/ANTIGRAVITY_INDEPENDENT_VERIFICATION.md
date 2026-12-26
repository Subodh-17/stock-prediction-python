# Antigravity Independent Verification Report

**Target worktree:** `E:\Projects_Archive\Historical_Workspaces\stock_prediction_python\excellence`  
**Audited branch / commit:** `fix/engineering-excellence` @ `47b8f7277fd88bf7c25d826fbd5ce5093347c3dc` (pre-Claude base `12f376a`, including `346af0d`)  
**Fix branch created:** `audit/antigravity-excellence` (branched off `47b8f72`; Claude's `47b8f72` left untouched)  
**Primary repo & backup:** `E:\Projects\stock_prediction_python` and `outputs/full-backup-2026-12-24/` read-only and untouched  
**Live trading:** `ENABLE_LIVE_TRADING=false` enforced throughout  
**Verification date:** 2026-12-26

## Executive Verdict

**PASS WITH TARGETED FIXES (NOT YET DEPLOYED).**

Claude's engineering-excellence pass (`346af0d..47b8f72`) delivered real, verifiable improvements — most notably whole-portfolio paper risk limits (`b7fb05e`), web order route enforcement (`b7fb05e`), same-day `entry_dates_test` close alignment in `backtest_calibrated()` (`b7fb05e`), `vercel.json` security header restoration (`b7fb05e`), lazy loading of `sklearn`/`scipy`/`matplotlib` (`8536408` — independently measured at **-50.3% startup time** and **-89.2 MB / -41.7% RSS**), keeping `tensorflow-cpu` out of Vercel's slim `requirements.txt` (`47b8f72`), and removing 47 unused imports (`bfe51e2`).

However, independent code auditing and reproduction uncovered **4 confirmed defects** missed by Claude (including 2 P1 accounting bugs in `models/backtesting.py`, the exact Sortino bug Claude claimed S5 fixed in the second backtest engine, and a fail-open `NaN` path in `trading/risk_manager.py::paper_portfolio_value`), plus a duplicate-date misalignment risk in `webapp/api_v2.py::backtest_calibrated` and minor documentation/deployment drift. All 4 confirmed defects plus the duplicate-date guard were fixed on `audit/antigravity-excellence` with 11 new regression tests.

## Score Summary (Claude vs Antigravity Independent)

| Metric | Claude Claim (`bfe51e2`) | Antigravity on `47b8f72` | Antigravity on `audit/antigravity-excellence` |
|---|---:|---:|---:|
| Quality Score (0–100, higher better) | 75.5 | **73.5** | **77.0** |
| AI-Slop Score (0–100, lower better) | 39.5 | **42.0** | **40.5** |

## Verification Matrix

| Check | Command / Target | Exit | Result | Timing |
|---|---|---:|---|---|
| Git state & base | `git rev-parse HEAD`, `git status --short` | 0 | Clean worktree on `fix/engineering-excellence` @ `47b8f72` | <1s |
| Backup integrity | `Get-ChildItem outputs\full-backup-2026-12-24` | 0 | 5 files untouched (2026-12-24 23:58:20) | <1s |
| Isolated Cosmic dep | `pip install --no-deps --target $env:TEMP\spy_astro_ag astronomy-engine==2.1.19` | 0 | Installed isolated (cleaned after run) | ~16s |
| Pytest Batch 1 (25 files) | `tests/test_alerts_presets_e2e.py .. tests/test_p1_5_3_purge_hardening.py` | 0 | **588 passed, 3 warnings** | 86.94s (wall 90.4s) |
| Pytest Batch 2 (25 files) | `tests/test_p1_5_backtesting.py .. tests/test_ux1_shell_e2e.py` | 0 | **713 passed** | 493.24s (wall 506.4s) |
| Pytest Batch 3 (25 files) | `tests/test_ux1_shell_static.py .. tests/test_v20_evaluation_stats.py` | 0 | **315 passed** | 122.31s (wall 127.9s) |
| Pytest Batch 4 (23 files) | `tests/test_v20_release_tools.py .. tests/test_v29_portfolio_limits.py` | 0 | **413 passed** | 134.23s (wall 137.8s) |
| **Pytest Total (98 files)** | All `tests/test_*.py` (incl. 32 Cosmic tests) | **0** | **2,029 passed, 0 failed, 0 skipped** | **836.7s pytest** |
| Webapp script | `python webapp/test_app.py` | 0 | **58 / 58 passed** | 13.37s |
| Release package | `scripts/package_release.py --out ...` & `--verify` | 0 | 293 files, 1,985,500 B (1.89 MB), SHA-256 `3596e256ad6c84892f02deddd26593e2c95871ba0ce0dc5813eb35929fe1a758` | ~13s |
| Release gate | `scripts/release_gate.py --skip-tests` | 1 | `pip check`, TF 2.21.0/Keras 3.15.1, compile, smoke all PASS; global lock drift FAIL (`astronomy-engine` missing from global env + extra global packages) | ~26.4s |
| Static check (`pyflakes`) | Changed `.py` files | 1 | `forecast_service.py:511` intentional `# noqa: F401` warm-up; `models/ensemble_and_calibration.py:1125` unused `sigma_err` | ~13s |
| Fix regression suite | 12 suites incl. `test_v30_antigravity_regressions.py` | 0 | **258 passed** (1st pass; 1 typo in new test) + **11/11 passed** on re-run | 221.86s + 3.88s |

## Startup & Memory Measurements (`import wsgi`, Python 3.11.0, 3 alternating runs)

| Measurement | `47b8f72` (lazy imports) | Simulated pre-`8536408` (`sklearn`+`scipy`+`matplotlib` loaded) | Delta |
|---|---|---|---|
| Median wall-clock (no `tracemalloc`) | **1.670 s** (1.582–1.708 s) | **3.357 s** (3.307–3.574 s) | **-1.687 s (-50.3%)** |
| Median RSS (`psutil`) | **124.6 MB** (124.5–124.8 MB) | **213.8 MB** (213.8–214.0 MB) | **-89.2 MB (-41.7%)** |
| `tracemalloc` heap (cur / peak) | **73.8 / 73.9 MB** | **139.5 / 139.5 MB** | **-65.7 MB (-47.1%)** |
| Heavy modules in `sys.modules` | `[]` | `['sklearn', 'scipy', 'matplotlib']` | Verified deferred |

Note: Claude reported 4.2–4.7 s → 2.0–2.1 s (different machine load/warm cache) and did not measure RSS. `_native_preload.preload()` remains safely executed at `config.py:23-24` before any TensorFlow import.

## Live Production Probe (`https://stock-prediction-python.vercel.app`, read-only)

| Path | HTTP | TTFB / Total | Key Headers / Body Summary |
|---|---:|---|---|
| `/` | 302 | 0.613 s | `Location: /login?next=/`, full security headers (CSP, `X-Frame-Options: DENY`, `nosniff`, `same-origin`, HSTS, `no-store`) |
| `/login` | 200 | 0.388 s | Full security headers, `Set-Cookie: session=...; Secure; HttpOnly; Path=/; SameSite=Lax` |
| `/api/health` | 200 | 0.359 s | `{"commit":"346af0d5ed65677992c440d7c6c3407f35a4fc61","service":"stock-prediction-ensemble","status":"ok"}` |
| `/api/ready` | 200 | 0.487 s | `{"checks":{"saved_data_readable":true,"sign_in_configured":true,"storage_writable":true},"status":"ready"}` |
| `/api/v2/auth/status` | 200 | 0.560 s | `{"auth_enabled":true,"authenticated":false,"csrf_token":"...","user":null}` |
| `/demo` | 200 | 0.425 s | **Missing CSP, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`**; sets `Access-Control-Allow-Origin: *` (live still on `346af0d`) |

## Backup Verification (`outputs/full-backup-2026-12-24/`, read-only)

- `ai_monthly_spend.json` (16 B)
- `paper_portfolio.json` (62 B)
- `SHA256SUMS` (371 B)
- `workstation-backup-2026-11-29.json` (1,024 B)
- `workstation-full-backup.json` (1,460 B)
All timestamps unchanged (`24-12-2026 11:58:20 PM`).

## Key Follow-Up Decisions for Owner

1. Redeploying `audit/antigravity-excellence` (or cherry-picking `vercel.json` + fixes) is required to restore security headers on live `/demo`.
2. Decide on stale `render.yaml:36` `CORS_ALLOWED_ORIGINS` (`stockpredictionpython.vercel.app` → `stock-prediction-python.vercel.app`), adding a `LICENSE`, and whether to archive/remove the ~5k LOC calibrated `models/` stack.
