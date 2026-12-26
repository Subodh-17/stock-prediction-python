# Claude Change Audit (`12f376a..47b8f72`)

Audited every commit and changed file between pre-Claude base `12f376a` and `fix/engineering-excellence` HEAD `47b8f72`. Total diff: `55 files changed, 707 insertions(+), 175 deletions(-)`.

## Commit-by-Commit Classification

| Commit | Summary | Classification | Independent Notes |
|---|---|---|---|
| `346af0d` | Vercel Hobby live Flask entrypoint (`api/index.py`, slim `requirements.txt`, `requirements-full-local.txt`, `vercel.json`, `.vercelignore`) | **Verified (partial regression fixed later in `b7fb05e`)** | Removed `tensorflow-cpu` from `requirements.txt` cleanly for Vercel Hobby 500 MB limit. Replaced `vercel.json` `headers` with `routes`, accidentally stripping security headers from `/demo` (confirmed live on `346af0d`!). Note: `render.yaml` also installs from `requirements.txt`, so Render likewise omits `tensorflow-cpu`. |
| `b7fb05e` | Whole-portfolio limits, web order route enforcement, real entry closes, Sortino, single-model honesty, demo headers, branding, `.env.example`, rate-limit fixture | **Verified — Good, with gaps missed** | `check_paper_buy_limits` correctly counts cash + all holdings, blocks BUYs on missing quotes, leaves SELL unwinds unblocked, and runs after `paper_buy_currency_conflict`. **Gaps found:** (1) `paper_portfolio_value` failed open on `NaN` qty/cash/price; (2) Sortino was only fixed in `backtest.py`, NOT `models/backtesting.py`; (3) `backtest_calibrated` didn't deduplicate/sort duplicate provider dates. |
| `8536408` | Lazy-import `sklearn`, `scipy`, `matplotlib` in `data_loader.py` and `webapp/app.py` | **Verified — Strong Win** | Startup wall-clock dropped `3.357s → 1.670s` (-50.3%), RSS dropped `213.8 MB → 124.6 MB` (-89.2 MB). All `pipeline.` / `visualize.` call sites import locally; `_native_preload.preload()` order preserved at `config.py:23-24`. Test patches updated accurately (`webapp/test_app.py`, `tests/test_v26_honest_core.py`). |
| `bfe51e2` | Remove 47 unused imports across 18 files | **Verified — Clean** | Zero `NameError`/broken lazy imports across full 2,029-test suite + `webapp/test_app.py`. `pyflakes` confirms only `forecast_service.py:511` (intentional `# noqa: F401` warm-up) and `models/ensemble_and_calibration.py:1125` (unused local `sigma_err`). |
| `9fa6477` | Add 7 reports in `docs/engineering-quality/` | **Verified — Minor doc drift** | Written before `47b8f72`, so commit references end at `bfe51e2`. Overstates S5 (Sortino still broken in `models/backtesting.py`) and omits `soupsieve` Python `<3.11.5` marker nuance in `SECURITY_REVIEW.md`. |
| `47b8f72` | Point CI, `requirements-dev.txt`, `README.md`, `reproducibility.py` to `requirements-full-local.txt` | **Verified — Safe for Vercel Hobby** | Did **NOT** re-add `tensorflow-cpu` to `requirements.txt`! `requirements.txt` remains slim (no TensorFlow) for Vercel Hobby, while CI/tests/local full runs install `requirements-full-local.txt` + `webapp/requirements.txt` (plus constraints). Asserted in `tests/test_s1_deploy_consistency.py`. |

## Critical Deep-Dive Answers

### 1. Whole-Portfolio Risk Limits (`b7fb05e`)
- **Existing positions:** Summed accurately (`same_value + other_value + cash`).
- **Pending orders:** Paper broker executes synchronously inside `PaperBroker.transaction()` (`_STATE_LOCK`), so there are no asynchronous pending paper orders to double-spend.
- **Currency mixing (INR vs USD):** Both `trading/trade_executor.py:269` and `webapp/api_v2.py:1888` call `portfolio_analytics.paper_buy_currency_conflict()` **before** `check_paper_buy_limits()`, rejecting mixed-currency and unknown-currency BUYs fail-closed.
- **SELL unwinds:** Neither `trade_executor.py` nor `webapp/api_v2.py` calls `check_paper_buy_limits()` on `SELL`, so unwinds are never blocked by `MAX_PORTFOLIO_EXPOSURE_PCT` or `DAILY_LOSS_LIMIT_PCT`.
- **Missing FX / missing quotes:** No FX conversion exists; missing quotes for any held position raise `RiskLimitError` (fail-closed).
- **Defect found:** `if qty <= 0: continue` let `NaN` pass through into `total = NaN`, causing downstream comparisons (`projected > cap + 1e-6`, `pct_change <= -limit`) to evaluate `False` and fail **open**. Fixed on `audit/antigravity-excellence`.
- **Residual note:** `portfolio_analytics.is_usable_quote()` does not exclude `"served_cached_during_outage"` in `quality_flags` (whereas `paper_order` SELL rejects it). Also `get_day_start_value()` persists on disk even if a subsequent exposure/order validation check rejects the BUY.

### 2. Backtest Real Entry Closes (`b7fb05e`)
- `webapp/api_v2.py:1335` changed `df.loc[dataset.target_dates_test, "Close"]` → `df.loc[dataset.entry_dates_test, "Close"]`.
- **Lookahead check:** Verified against `data_loader.py:1236-1246` and `models/backtesting.py`. For `open_to_open` and `next_close_to_close`, `entry_dates` is `t+1` and `target_dates` is `t+2`; previously, bar `t+1` was marked to `Close[t+2]` (1-day lookahead!). Now `Open[t+1]` and `Close[t+1]` come from the same day.
- **Off-by-one / edge cases:** Duplicate or unsorted dates in `df` would misalign `df.loc[dataset.entry_dates_test, "Close"]` against `data_loader`'s deduplicated `df_clean`. Fixed on `audit/antigravity-excellence`.
- **Underlying engine defects missed by Claude:** `models/backtesting.py` still had short-entry `gross_cash` sign bug (line 940), omitted `entry_commission` on multi-day LONG `net_pnl` (lines 855 & 1015), and broken Sortino (lines 471–476). All fixed on `audit/antigravity-excellence`.

### 3. Vercel Hobby 500 MB & `requirements.txt` (`346af0d` & `47b8f72`)
- `requirements.txt` does **NOT** contain `tensorflow-cpu` (`346af0d` moved it to `requirements-full-local.txt`, and `47b8f72` did NOT restore it). Vercel Hobby bundle safety is preserved.
- `api/index.py` wraps `wsgi.app` cleanly; `.vercelignore` and `vercel.json` `excludeFiles` omit `tests/`, `docs/`, `reports/`, `scripts/`, `outputs/`, `checkpoints/`, `data/`, and `public/demo/` from the function bundle.

## File-by-File Classification Summary (55 files)
- **Production code modified — sound (19):** `api/index.py`, `backtest.py`, `config.py`, `data_loader.py`, `evaluation.py`, `main.py`, `pipeline.py`, `trading/trade_executor.py`, `vercel.json`, `.vercelignore`, `webapp/app.py`, `webapp/static/ws.js`, `public/static/ws.js`, `webapp/templates/base.html`, `requirements.txt`, `requirements-full-local.txt`, `requirements-dev.txt`, `reproducibility.py`, `ai_integrations/*` / `data_sources/*` / `forecast_service.py` / `research.py` / `trading/brokers/*` / `validation.py` / `visualize.py` / `models/*` (unused-import removals in `bfe51e2`).
- **Production code with missed defects (2):** `trading/risk_manager.py` (`NaN` fail-open in `paper_portfolio_value`), `webapp/api_v2.py` (duplicate-date alignment in `backtest_calibrated`), plus unedited `models/backtesting.py` (3 accounting/Sortino bugs).
- **CI / Config / Docs (10):** `.github/workflows/ci.yml`, `.env.example`, `README.md`, 7 files in `docs/engineering-quality/`.
- **Tests (8):** `tests/conftest.py`, `tests/test_phase_improvements.py`, `tests/test_s1_deploy_consistency.py`, `tests/test_startup_imports.py`, `tests/test_v24_vercel_headers.py`, `tests/test_v26_honest_core.py`, `tests/test_v28_static_demo.py`, `tests/test_v29_portfolio_limits.py`, plus `webapp/test_app.py`.
