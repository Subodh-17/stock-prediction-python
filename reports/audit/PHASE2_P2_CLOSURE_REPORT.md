# Phase 2 P2 Closure & Verification Report

- **Branch:** `phase2/reconciled-hardening` (local working tree uncommitted on top of `f7410e1`)
- **Date:** `2026-12-24`
- **Review Baseline:** `outputs/phase2_review_package/CLAUDE_INDEPENDENT_REVIEW_PHASE2.md`
- **Verdict:** **PASS — All P1 fixes preserved and all P2-1 through P2-5 findings resolved and verified (no commits, pushes, PR merges, or deployments performed).**

---

## 1. Summary of Findings Closed (P1 Preserved + P2 Resolved)

### Pre-existing Local P1 Fixes Preserved
| ID | Summary | Files |
|---|---|---|
| `P1-1` | Explicit LSE (`GBp`/`GBP`/`USD`) & unlisted currency resolution (no US fallback guess) | `portfolio_analytics.py` (`resolve_symbol_currency`), `tests/test_v24_n2_currency.py` |
| `P1-2` | Pre-fetch non-target held currencies outside `PaperBroker.transaction()`, then evaluate `paper_buy_currency_conflict()` against current holdings inside the lock & fail closed on unknown/mixed currencies | `webapp/api_v2.py` (`paper_order`), `tests/test_v24_n2_currency.py` |
| `P1-3` | CI `browser-smoke` selects test IDs explicitly without `-k` shadowing and fails on skipped tests | `.github/workflows/ci.yml` |

### P2 Findings Resolved in This Closure

#### `P2-1` — Classic `/trade` and CLI `execute_trade_decision` Cross-Currency BUY Enforcement
- **Root Cause:** `webapp/api_v2.py` (`paper_order`) enforced single-currency / confirmed-currency restrictions for paper `BUY` orders, but classic `POST /trade` (`webapp/app.py`) and CLI `trade.py` -> `trading/trade_executor.py` (`execute_trade_decision`) lacked the currency conflict check and could still create mixed-currency paper holdings.
- **Fix:**
  - Extracted `fetch_held_quote_currencies` and `paper_buy_currency_conflict` into [`portfolio_analytics.py`](../../portfolio_analytics.py).
  - Updated [`trading/trade_executor.py`](../../trading/trade_executor.py) (`execute_trade_decision`) to pre-fetch non-target held quotes and target quote currency outside `PaperBroker.transaction()` when `mode == "paper"` and `signal["action"] == "BUY"`, then enforce `paper_buy_currency_conflict(...)` inside `with txn:` (raising `risk_manager.RiskLimitError` so it logs `BLOCKED` and returns `executed=False`, preserving same-currency `BUY`s and `SELL` unwinds). Since classic `POST /trade` delegates to `execute_trade_decision`, both CLI (`trade.py`) and `/trade` share identical enforcement.
- **Regression Tests:** Added `test_n2_cli_execute_trade_decision_enforces_currency` and `test_n2_classic_trade_route_enforces_currency_and_allows_same_currency` in [`tests/test_v24_n2_currency.py`](../../tests/test_v24_n2_currency.py).

#### `P2-2` — Forecast Job Recovery, Ownership Guard, Timeout Ordering, and Restore Race
- **Root Cause:**
  1. `poll()` threw immediately on a single transient HTTP/network error, and `run()` / `resumeIfActive()` unconditionally called `clearActiveJob()` inside `catch (e)`, erasing `ws.activeJob`.
  2. `clearActiveJob()` cleared `S.activeJob` / `ws.activeJob` without verifying job ID ownership, letting an older run's failure delete a newer job's resume record.
  3. `poll()` checked `Date.now() - t0 > maxWaitMs` before polling `/jobs/${id}` once, discarding finished jobs when returning after >15 minutes.
  4. `bootstrap()` called `render()` (triggering `resumeIfActive()`) before `restoreSavedForecast()`, which incremented the shared `_forecastRestoreSeq`, causing `runSeq !== _forecastRestoreSeq` and stranding `#run` permanently disabled if `restoreSavedForecast()` errored or raced.
- **Fix (`public/static/ws.js` & mirrored `webapp/static/ws.js`):**
  - Added ownership check to `clearActiveJob(expectedId)` so a stale run only clears its own job ID (and pre-submission `POST /forecast` failures never clear a newer job).
  - Updated `poll()` to check `GET /api/v2/jobs/${id}` **before** evaluating the 15-minute `maxWaitMs` deadline, and retry up to 3 transient non-404/non-auth errors (`500 * consecutiveErrs` ms backoff) instead of failing on a single hiccup.
  - Updated `trackJob()`, `resumeIfActive()`, and `run()` so `ws.activeJob` is only cleared on `404` or terminal job completion (`done`/`failed`/`cancelled`/`timeout`), never on transient status-check errors.
  - Introduced `_forecastRunSeq` independent of `_forecastRestoreSeq`, and updated `restoreSavedForecast()` to skip/abort when `getActiveJob()` matches the current symbol so reload + restore races never leave `#run` disabled.
- **Regression Tests:** Added `test_p2_transient_status_failure_preserves_active_job_and_recovers`, `test_p2_stale_run_failure_does_not_clear_newer_active_job`, and `test_p2_resume_after_15m_claims_finished_job_and_reload_keeps_run_enabled` in [`tests/test_phase2_ui_contracts.py`](../../tests/test_phase2_ui_contracts.py).

#### `P2-3` — POST Route Fuzz-Test Session/CSRF Isolation (`tests/test_v24_fuzz_post.py`)
- **Root Cause:** `test_t6_every_post_route_from_url_map_never_returns_500_on_malformed_inputs` reused one `test_client()` across all 36 `POST` routes sorted alphabetically; hitting `/api/v2/auth/logout` cleared the session CSRF token and caused the subsequent 25 routes to fail fast with `403 {"error": "csrf"}` without exercising route input parsing.
- **Fix:**
  - Updated [`tests/test_v24_fuzz_post.py`](../../tests/test_v24_fuzz_post.py) with `_fresh_csrf_client()` per route (and per probe on session-mutating auth routes), `_FastSvc.get_history` stubbing, explicit CSRF-403 failure assertions (`assert not _is_csrf_block(resp)`), API non-`403` verification, and separate `tested`, `skipped`, `failed`, `blocked_csrf`, and `blocked_other` route tallies.
- **Observed Tally:** `POST fuzz summary: total_routes=36 tested=36 skipped=0 failed=0 blocked_csrf=0 blocked_other=0`.

#### `P2-4` — Deployment Authentication Configuration & Startup/Runtime Validation
- **Root Cause:** `render.yaml` omitted `WEBAPP_ADMIN_PASSWORD_HASH`, startup checks in `wsgi.py` only validated `WEBAPP_SECRET_KEY`, malformed `WEBAPP_ADMIN_PASSWORD_HASH` values silently failed every login with `401`, and `docs/API.md` / `README.md` omitted production hash enforcement details.
- **Fix:**
  - Declared `- key: WEBAPP_ADMIN_PASSWORD_HASH` with `sync: false` in [`render.yaml`](../../render.yaml) (no secrets or hashes in Git).
  - Added `is_valid_password_hash(pwhash)` in [`config.py`](../../config.py) validating Werkzeug `<method>$<salt>$<digest>` format (`scrypt` / `pbkdf2`) with no whitespace.
  - Added `check_production_auth()` in [`wsgi.py`](../../wsgi.py) (invoked at startup alongside `check_production_secret()`) refusing startup on malformed `WEBAPP_ADMIN_PASSWORD_HASH` (all envs) or missing admin credentials in production when auth is enabled.
  - Added `_admin_auth_state()` in [`webapp/app.py`](../../webapp/app.py) and wired both `POST /login` ([`webapp/app.py`](../../webapp/app.py)) and `POST /api/v2/auth/login` ([`webapp/api_v2.py`](../../webapp/api_v2.py)) to fail closed with `503 misconfigured` on missing or malformed password hashes.
  - Updated [`README.md`](../../README.md), [`docs/API.md`](../../docs/API.md), and [`reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md`](../../reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md).
- **Regression Tests:** Added 5 unit/integration tests (parametrizing missing hashes, malformed hashes in dev/prod, valid `scrypt`/`pbkdf2:sha256` hashes, explicit `WEBAPP_AUTH_ENABLED=false` opt-out, `render.yaml` `sync: false` check, and runtime `503` on `/login` & `/api/v2/auth/login`) in [`tests/test_s1_deploy_consistency.py`](../../tests/test_s1_deploy_consistency.py).

---

## 2. Full Verification Results (Clean Environment, `ENABLE_LIVE_TRADING=false`)

All checks below were run after the final code edit:

| Check | Command | Observed Result |
|---|---|---|
| Full `pytest` suite (normal order, `STOCK_E2E=1`) | `pytest tests -q -p no:cacheprovider -rfEs` | **1769 passed, 0 failed, 0 skipped** (3 sklearn warnings in `test_dynamic_thresholds_causality_and_scaling`) in **783.52s (13m 03s)** |
| Classic web functional script | `python webapp/test_app.py` | **ALL 58 WEBAPP TESTS PASSED** (`exit 0`) |
| Exact CI `browser-smoke` suite (`STOCK_E2E=1`) | `pytest -p no:cacheprovider -rfEs tests/test_v24_render_race.py tests/test_phase2_ui_contracts.py tests/test_ux1_shell_e2e.py::test_stage22c_landmarks_topbar_pills_and_portfolio_ux tests/test_ux1_shell_e2e.py::test_stage22d_screener_alerts_backtest_settings_ai_and_health_ergonomics` | **20 passed, 0 skipped** in **44.97s** |
| Script-style test 1 | `python tests/test_brokers.py` | **ALL BROKER TESTS PASSED** (`exit 0`) |
| Script-style test 2 | `python tests/test_data_sources.py` | **ALL DATA SOURCE TESTS PASSED** (`exit 0`) |
| Script-style test 3 | `python tests/test_integration_pipeline_trade.py` | **ALL INTEGRATION TESTS PASSED** (`exit 0`; Test 3 internally skipped on deterministic HOLD seed as designed) |
| Script-style test 4 | `python tests/test_llm_integration.py` | **ALL UNIT TESTS PASSED** (`exit 0`) |
| Script-style test 5 | `python tests/test_metrics_utils.py` | **ALL METRICS_UTILS TESTS PASSED** (`exit 0`) |
| Script-style test 6 | `python tests/test_pipeline_synthetic.py` | **ALL TESTS PASSED** (`exit 0`) |
| Script-style test 7 | `python tests/test_trading.py` | **ALL TRADING TESTS PASSED** (`exit 0`) |
| Static mirror SHA-256 parity (`public/static/*` vs `webapp/static/*`) | Python SHA-256 check across all 6 file pairs | **6/6 pairs identical** (`job_poll.js`, `style.css`, `theme-init.js`, `tokens.css`, `ws.css`, `ws.js` = `124a77151384...`) |
| POST route fuzzer (`test_v24_fuzz_post.py`) | `pytest -p no:cacheprovider -s -rfEs tests/test_v24_fuzz_post.py` | **3 passed in 4.26s** (`total_routes=36 tested=36 skipped=0 failed=0 blocked_csrf=0 blocked_other=0`) |
| Backup preservation check | Stat check on `backups/workstation-backup-2026-11-29.json` | Untouched (`1024` bytes, original `mtime` `1795934421.075114`) |

---

## 3. Dependency & Security Audit (`P2-5`)

### Dependency Strategy & Compatibility Evidence
- [`requirements.txt`](../../requirements.txt) and [`webapp/requirements.txt`](../../webapp/requirements.txt) remain **intentionally unpinned** to preserve wheel compatibility across platforms (notably `tensorflow-cpu` / `tensorflow_cpu` across Windows and Linux architectures).
- Exact known-good pins exist in [`requirements-lock.txt`](../../requirements-lock.txt) and [`requirements-dev-lock.txt`](../../requirements-dev-lock.txt), verified for **CPython 3.12 / Linux x86_64** (`numpy==2.5.4`, `pandas==3.0.6`, `Flask==3.1.3`, `Werkzeug==3.1.9`, `tensorflow_cpu==2.21.0`, `yfinance==1.7.0`, `playwright` optional).
- Local verification environment (Windows `CPython 3.11.0`) ran `pip check`: **`No broken requirements found.`** Installed runtime/test versions observed: `Flask==3.1.3`, `Werkzeug==3.1.8`, `numpy==2.4.6`, `pandas==3.0.5`, `scikit-learn==1.9.1`, `tensorflow_cpu==2.21.0`, `keras==3.15.1`, `yfinance==1.7.0`, `matplotlib==3.11.1`, `anthropic==1.6.0`, `openai==3.14.1`, `requests==2.34.2`, `python-dotenv==1.2.3`, `reportlab==5.0.1`, `playwright==1.63.0`, `pytest==9.0.2`.
- **Reproducibility Risk (`render.yaml`):** `render.yaml` runs `pip install -r requirements.txt -r webapp/requirements.txt gunicorn` on Python `3.11.9` Linux without a Python 3.11 Linux constraint/lock file, meaning upstream minor/patch releases can drift between Render rebuilds. No blind pinning was introduced (per constraints); generating a Python 3.11 Linux `-c constraints` lock in CI/CD during release hardening would eliminate build drift cleanly.

### Security Audit
- **Secrets Hygiene:** `git diff` scan confirmed zero credentials, API keys, secrets, or real password hashes were added (`render.yaml` uses `generateValue: true` for `WEBAPP_SECRET_KEY` and `sync: false` for `WEBAPP_ADMIN_PASSWORD_HASH`; tests generate ephemeral hashes dynamically at runtime).
- **Auth & Session Hardening:** Production boot (`wsgi.py`) fails closed on missing/short `WEBAPP_SECRET_KEY`, missing `WEBAPP_ADMIN_PASSWORD_HASH` (when auth enabled), or malformed `WEBAPP_ADMIN_PASSWORD_HASH`; runtime `/login` and `/api/v2/auth/login` fail closed with `503 misconfigured` on malformed or absent credentials; `SESSION_COOKIE_HTTPONLY=True`, `SameSite=Lax`, and `SESSION_COOKIE_SECURE=True` in production.
- **CSRF & Origin Protection:** Verified across all 36 POST routes with isolated client sessions (`blocked_csrf=0`); CORS exact-origin checks tested across 25+ deployment/origin cases in `test_s1_deploy_consistency.py`.
- **Currency & API/UI Consistency:** `/api/v2/paper/order`, classic `POST /trade`, and CLI `execute_trade_decision` all share `portfolio_analytics` currency resolution and mixed/unconfirmed BUY blocking; `public/static/*` and `webapp/static/*` remain 100% byte-for-byte identical.

---

## 4. Remaining Risks / Non-Blocking P3 & Deployment Notes

- **P3 Items Retained Outside Scope:** Extreme-integer JSON parsing edge cases (e.g. `10**400` causing `OverflowError` on `float()` coercion noted in P3-1) and older static analysis/style nits noted in `CLAUDE_INDEPENDENT_REVIEW_PHASE2.md` remain P3 backlog items.
- **Live Hosting Recovery Pending Operator Action:** As documented in [`reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md`](../../reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md), Vercel and Render hosts still require manual owner provisioning/deployment and configuring `WEBAPP_ADMIN_PASSWORD_HASH` in Render Dashboard.
- **Git State Preserved:** Changes remain intentionally uncommitted in the working tree on `phase2/reconciled-hardening` (`17` modified files including the 3 prior P1 edits + P2 closures, plus this report under `reports/audit/PHASE2_P2_CLOSURE_REPORT.md`).

---

## 5. Changed Files Inventory (`git status` Summary)

- **Modified (P1 pre-existing + P2 fixes & docs):**
  - `.github/workflows/ci.yml` (P1-3 preserved)
  - `portfolio_analytics.py` (P1-1 preserved + P2-1 shared currency conflict helpers)
  - `trading/trade_executor.py` (P2-1 CLI & classic paper BUY currency enforcement)
  - `public/static/ws.js`, `webapp/static/ws.js` (P2-2 forecast job recovery, ownership guard, timeout ordering, restore sequence isolation; SHA-256 synced)
  - `config.py`, `wsgi.py`, `webapp/app.py`, `webapp/api_v2.py` (P1-2 preserved + P2-4 `WEBAPP_ADMIN_PASSWORD_HASH` format & startup/runtime fail-closed validation)
  - `render.yaml`, `README.md`, `docs/API.md`, `reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md` (P2-4 deployment & auth documentation)
  - `tests/test_v24_n2_currency.py`, `tests/test_phase2_ui_contracts.py`, `tests/test_v24_fuzz_post.py`, `tests/test_s1_deploy_consistency.py` (regression tests across P2-1..P2-4)
- **Added Report:**
  - `reports/audit/PHASE2_P2_CLOSURE_REPORT.md`
