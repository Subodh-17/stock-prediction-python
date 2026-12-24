# Phase 2 Final P2 Remediation & Readiness Report

- **Repository:** `Subodh-17/stock_prediction_python`
- **Branch:** `phase2/reconciled-hardening` (`HEAD` = `f7410e1b63d81765bb8b38563b4d3bd0f662f0cd`, merge base with `origin/main` = `2b10699ed18bcd2cc5e295d96d7cb231f135ff38`)
- **Date:** `2026-12-24`
- **Review Baseline:** [`outputs/phase2_review_package_final/CLAUDE_FINAL_INDEPENDENT_REVIEW_PHASE2.md`](../../outputs/phase2_review_package_final/CLAUDE_FINAL_INDEPENDENT_REVIEW_PHASE2.md)
- **Commit Readiness Verdict:** **READY TO COMMIT BY EXPLICIT FILE LIST AND PUSH FOR LINUX CI (`phase2/reconciled-hardening`) — NOT MERGED / NOT DEPLOYED YET.**
  - Do **NOT** use `git add -A` or `git add .` (the untracked `backups/workstation-backup-2026-11-29.json` file must remain untracked/excluded).
  - Final merge to `main` awaits a green Linux CI run across all three jobs and explicit owner approval to add the missing required branch-protection status checks.

---

## 1. Original P1/P2 & Final Review Findings Closure Summary

| ID | Category / Issue | Status | Resolution Summary |
|---|---|---|---|
| `P1-1` | London currency resolution (`GBp` / `GBP` / `USD`) | **Closed** | Preserved explicit quote-first currency resolution in `portfolio_analytics.resolve_symbol_currency` + completed `F-09` fix below |
| `P1-2` | Unlisted exchange / concurrent holding lock | **Closed** | Preserved pre-lock quote prefetch + inside-lock re-validation in `portfolio_analytics.paper_buy_currency_conflict` |
| `P1-3` | Browser CI test selection & skip enforcement | **Closed in CI workflow** | Preserved explicit 4-target selection (`20` tests) + skip failure check in `.github/workflows/ci.yml` |
| `P2-1` | Currency enforcement on classic `/trade` & CLI | **Closed** | Unified across API, classic `/trade`, and CLI (`trade.py` -> `trading/trade_executor.py`) |
| `P2-2` | Forecast job recovery, ownership, timeout & restore race | **Closed** | Ownership-guarded `clearActiveJob(expectedId)`, status-before-timeout & retry in `poll()`, `_forecastRunSeq` separation in `public/static/ws.js` & `webapp/static/ws.js` |
| `P2-3` | POST fuzz-test session/CSRF isolation (`tests/test_v24_fuzz_post.py`) | **Closed** | Isolated client + CSRF per route & per probe on auth routes (`36/36` tested, `0` CSRF blocks), rate-limiter hit cleanup |
| `P2-4` | Deployment authentication config & startup/runtime validation | **Closed** | Added `WEBAPP_ADMIN_PASSWORD_HASH` (`sync: false`) in `render.yaml`, `config.is_valid_password_hash`, `wsgi.check_production_auth()`, and `503 misconfigured` on missing/malformed hashes |
| `F-01` | Classic `/trade` & CLI `BUY` paths accepted stale prices/quotes | **Closed** | Unified `market_data.validate_quote_for_buy()` enforced identically across `/api/v2/paper/order`, classic `/trade`, and CLI `trade.main()` / `execute_trade_decision` |
| `F-02` | Branch protection requires only 1 of 3 CI jobs | **Ready for Owner Approval** | Inspected via `gh api` (`rulesets: []`, only `Security, CSRF and route tests` required); exact `PUT` payload prepared in Section 5 |
| `F-03` / `P2-5` | Unpinned production packages & Python 3.11 vs 3.12 lock incompatibility | **Closed** | Created `requirements-constraints-py311.txt`, wired `-c` in `render.yaml` & `.github/workflows/ci.yml`, verified in clean Python 3.11 venv & Linux dry-run |
| `F-09` | `YahooProvider` / `_query_one` fell back to `inst.currency_hint` (`GBP`) on omitted currency | **Closed** | Removed `inst.currency_hint` fallback from all 4 `YahooProvider` paths & `MarketDataService._query_one`; paper BUY orders now require `portfolio_analytics.verified_quote_currency(q)` |
| `F-10` | Duplicate currency conflict logic in `webapp/api_v2.py` | **Closed** | `webapp/api_v2.py` now delegates directly to `portfolio_analytics.fetch_held_quote_currencies` and `portfolio_analytics.paper_buy_currency_conflict` |
| `F-12` | Tests overwrote repo-root `.upstox_instruments_cache_NSE.json` | **Closed & Recovered** | Corrupted cache quarantined, authoritative 2,829-entry NSE cache restored, and test isolation added to `tests/test_data_sources.py` + `tests/conftest.py` |

---

## 2. Upstox Instrument Cache Recovery Evidence (`F-12`)

1. **Corrupted State Found:**
   - File: `.upstox_instruments_cache_NSE.json` (`65` bytes, `mtime: 1798118026.703591` = `2026-12-24 18:43:46+05:30`).
   - Exact content: `{"RELIANCE": "NSE_EQ|INE002A01018", "TCS": "NSE_EQ|INE467B01029"}` (the 2 fake `EQ` entries injected at module level by `tests/test_data_sources.py` during script execution / pytest collection).
   - Git history & local search confirmed no pre-test file backup existed on disk.
2. **Quarantine & Authoritative Restoration:**
   - Moved the 65-byte corrupted file to `outputs/quarantine/.upstox_instruments_cache_NSE.json.corrupted_20261224`.
   - Regenerated `.upstox_instruments_cache_NSE.json` directly from Upstox's authoritative instrument master (`https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz`: HTTP `200`, `2,260,030` bytes compressed, `90,410` total records -> `2,829` plain `EQ` equities, `97,285` bytes written).
   - Verified ordinary NSE symbol lookups afterward:
     - `RELIANCE -> NSE_EQ|INE002A01018`
     - `TCS -> NSE_EQ|INE467B01029`
     - `INFY -> NSE_EQ|INE009A01021`
     - `HDFCBANK -> NSE_EQ|INE040A01034`
     - `SBIN -> NSE_EQ|INE062A01020`
     - `ITC -> NSE_EQ|INE154A01025`
     - `ICICIBANK -> NSE_EQ|INE090A01021`
     - `WIPRO -> NSE_EQ|INE075A01022`
3. **Permanent Prevention & Post-Suite Integrity:**
   - Updated `data_sources/upstox_source.py` (`_load_instrument_map`) to perform atomic temp + `os.replace` writes.
   - Updated `tests/test_data_sources.py` (uses temporary cache directory cleaned up in `finally:`) and `tests/conftest.py` (isolates both `upstox_source.INSTRUMENT_CACHE_PATH` and `upstox_source.TOKEN_CACHE_PATH` into `tmp_path` for every pytest test).
   - Verified after running all 7 script tests AND the full 1,784-test pytest suite: `.upstox_instruments_cache_NSE.json` remained untouched (`97,285` bytes, `2,829` entries), and `backups/workstation-backup-2026-11-29.json` remained untouched (`1,024` bytes, `mtime: 1795934421.075114`).

---

## 3. Unified Stale Quote & Currency Verification Policy (`F-01`, `F-09`, `F-10`)

### Freshness Policy (`market_data.validate_quote_for_buy`)
Applied uniformly across **API** (`POST /api/v2/paper/order`), **Classic Web** (`POST /trade` -> `execute_trade_decision`), and **CLI** (`trade.main()` -> `execute_trade_decision`) for all `mode == "paper"` `BUY` orders, using existing thresholds in `config.py` (`config.LIVE_MAX_AGE_SECONDS = 20`, `config.DELAYED_STALE_AFTER_SECONDS = 1800`, and `4 * 86400` for closed-session / `end_of_day` quotes):
1. **Price / availability:** Rejects `q is None`, non-finite / non-positive `price`, or `freshness == "unavailable"`.
2. **Outage fallback:** Rejects `"served_cached_during_outage" in q.quality_flags`.
3. **Stale flag/state:** Rejects `q.is_stale == True` or `q.freshness == "stale"`.
4. **Unknown / unverified freshness:** Rejects any `freshness` outside `{"live", "delayed", "end_of_day"}` (e.g., `"unverified"`, `"unknown"`, `"historical"`, `""`, `None`).
5. **Missing / invalid / future timestamps:** Rejects `source_ts` when missing/blank, unparseable by `_parse_ts`, or in the future (`age < -60s`).
6. **Age threshold re-evaluation:** Re-evaluates `classify_freshness()` at execution time so cached or stub quotes whose timestamps exceed `LIVE_MAX_AGE_SECONDS` / `DELAYED_STALE_AFTER_SECONDS` / EOD limits are rejected even if `freshness` was statically marked `"live"` or `"delayed"`.
7. **Fill price integrity:** On CLI / classic `/trade` paper `BUY`, sizing, risk validation, and `broker.place_order` now use the fresh verified quote price (`exec_price = float(buy_quote.price)`) rather than an aged forecast snapshot price.
8. **Preserved behaviors:** Legitimate `SELL` unwinds (including mixed-currency portfolios) and valid same-currency `BUY` orders (`USD`, `INR`, verified `GBP` / `GBp`) are preserved.

### Currency Fallback Hardening (`F-09`)
- Removed `or inst.currency_hint` from all four `YahooProvider` extractors (`_quote_from_info`, 1m chart, 5d daily, `fast_info`) and from `MarketDataService._query_one` (`market_data.py`), flagging `"currency_omitted_by_provider"` when omitted.
- Added `portfolio_analytics.verified_quote_currency(q)` and `normalize_currency_code()` (accepts strict `[A-Z]{3}` or subunit codes like `GBp`; rejects lowercase/malformed values like `"usd"` or `"  "`).
- `portfolio_analytics.paper_buy_currency_conflict(..., require_target_currency=True)` now fails closed with `unknown_currency` (`409` on API, `BLOCKED` / `executed=False` on `/trade` and CLI) whenever target currency is unconfirmed — **even on an empty portfolio** — while preserving verified `VOD.L` (`GBp`) / `GBP` operations and blocking `GBp`/`GBP` mixing.

---

## 4. Dependency Reproducibility Strategy (`P2-5` / `F-03`, Py 3.11 vs 3.12)

### Root Cause of Python 3.11 vs 3.12 Incompatibility
- Production runtime (`render.yaml`: `PYTHON_VERSION: "3.11.9"`) and all 3 GitHub CI jobs (`.github/workflows/ci.yml`: `python-version: "3.11"`) run **Python 3.11**, whereas `requirements-lock.txt` (`V18`) was frozen on CPython 3.12 and pins `numpy==2.5.4` (which requires Python `>=3.12`).
- Unpinned `pip install -r requirements.txt -r webapp/requirements.txt gunicorn` on Linux Python 3.11 would install untested newer releases (`pandas 3.1.2`, `tensorflow-cpu 2.22.1`, `anthropic 2.25.0`, `openai 3.76.1`, `yfinance 1.9.0`).

### Selected Reproducible Strategy
- Added [`requirements-constraints-py311.txt`](../../requirements-constraints-py311.txt) pinning all verified Python 3.11 runtime dependencies (and optional CI tools `pytest==9.0.2`, `playwright==1.63.0`) matching the locally tested suite without blind upgrades.
- Wired `-c requirements-constraints-py311.txt` into:
  - [`render.yaml`](../../render.yaml) (`buildCommand: pip install -r requirements.txt -r webapp/requirements.txt gunicorn -c requirements-constraints-py311.txt`) — keeps `PYTHON_VERSION: "3.11.9"` and all production env vars untouched.
  - [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) (all 3 CI jobs: `security`, `browser-smoke`, `full`).
  - Documented in `README.md` and `reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md`, leaving `requirements-lock.txt` / `requirements-dev-lock.txt` as explicit CPython 3.12 Linux snapshots.

### Selected Core Package Versions & Verification
Verified in BOTH:
1. **Linux Python 3.11 wheel resolution dry-run** (`--platform manylinux_2_17_x86_64 manylinux2014_x86_64 manylinux_2_27_x86_64 manylinux_2_28_x86_64 --python-version 3.11 --only-binary=:all:`): `LINUX_PY311_RENDER_DRYRUN_EXIT: 0` (all 80 packages resolved identically).
2. **Fresh clean Windows Python 3.11 virtual environment** (`python -m venv`, clean install `-r requirements.txt -r webapp/requirements.txt gunicorn pytest -c requirements-constraints-py311.txt`):
   - `pip check`: `No broken requirements found.`
   - Verified runtime versions & functional smoke execution:
     - `numpy==2.4.6`
     - `pandas==3.0.5` (`DataFrame` verified)
     - `scipy==1.17.1` (`scipy.stats.zscore` verified)
     - `scikit-learn==1.9.1` (`LinearRegression.fit` / `predict` verified)
     - `tensorflow-cpu==2.21.0` & `keras==3.15.1` (Sequential `LSTM` + `Dense` inference verified)
     - `Flask==3.1.3`, `Werkzeug==3.1.8`, `wsgi.app` WSGI app import verified
     - `gunicorn==25.1.0` (package installed cleanly; Linux runtime compatibility verified via manylinux wheel resolution — Windows cannot execute POSIX `fcntl`-based master loop natively)
     - `yfinance==1.7.0`, `matplotlib==3.11.1`, `anthropic==1.6.0`, `openai==3.14.1`, `requests==2.34.2`, `python-dotenv==1.2.3`, `reportlab==5.0.1`, `pytest==9.0.2`, `playwright==1.63.0` (CI browser-smoke).

---

## 5. GitHub Branch Protection Inspection & Proposal (`F-02`) — Approval Required Before Modifying

Read-only inspection via `gh api`:
- **Rulesets (`repos/Subodh-17/stock_prediction_python/rulesets`):** `[]` (none)
- **Classic Branch Protection (`branches/main/protection`):**
  - `required_status_checks.strict`: `true`
  - `required_status_checks.contexts`: **`["Security, CSRF and route tests"]`** *(ONLY 1 of the 3 CI jobs blocks merging!)*
  - `required_pull_request_reviews`: `dismiss_stale_reviews: true`, `required_approving_review_count: 0`, `require_code_owner_reviews: false`
  - `enforce_admins.enabled`: `true`
  - `required_conversation_resolution.enabled`: `true`
  - `allow_force_pushes.enabled`: `false`, `allow_deletions.enabled`: `false`

**Workflow Job Names in `.github/workflows/ci.yml`:**
1. `Security, CSRF and route tests` (currently required)
2. `Deterministic browser smoke` (NOT required)
3. `Full pytest suite` (NOT required)

**Exact Proposed Settings Change (awaiting explicit owner approval after first green Linux CI run):**
Update `branches/main/protection/required_status_checks` via `gh api --method PATCH repos/Subodh-17/stock_prediction_python/branches/main/protection/required_status_checks` with:
```json
{
  "strict": true,
  "contexts": [
    "Security, CSRF and route tests",
    "Deterministic browser smoke",
    "Full pytest suite"
  ]
}
```
*(No GitHub branch protection changes were applied automatically.)*

---

## 6. Verification Matrix (Clean Environment, `ENABLE_LIVE_TRADING=false`)

All application code checks below ran after the final runtime/deploy edit, and the full 1,784-test `pytest` suite ran after the final test-fixture update (`tests/test_f_be_06_malformed_bodies.py`):

| Suite / Check | Command | Result |
|---|---|---|
| Full `pytest` suite (normal order, `STOCK_E2E=1`) | `pytest tests -q -p no:cacheprovider -rfEs` | **1,784 passed, 0 failed, 0 skipped** (`3` sklearn warnings in `test_dynamic_thresholds_causality_and_scaling`) in **1015.22s (16m 55s)** — log saved at `outputs/phase2_final_full_pytest.log` |
| Targeted stale-quote, F-09 currency, deploy/auth, security, static, parity, fuzz & release tools | `pytest -p no:cacheprovider -rfEs tests/test_v24_p2_remediation.py tests/test_v24_n2_currency.py tests/test_s1_deploy_consistency.py tests/test_p0_security_and_lstm.py tests/test_v19_session.py tests/test_v20_security.py tests/test_v18_security.py tests/test_csrf_contract.py tests/test_v19_static_analysis.py tests/test_v24_shell_parity.py tests/test_v24_vercel_headers.py tests/test_s2_ui_integrity.py tests/test_v24_fuzz_post.py tests/test_v20_release_tools.py` | **252 passed, 0 failed** in **29.25s** |
| Exact CI `browser-smoke` Playwright suite (`STOCK_E2E=1`) | `pytest -p no:cacheprovider -rfEs tests/test_v24_render_race.py tests/test_phase2_ui_contracts.py tests/test_ux1_shell_e2e.py::test_stage22c_landmarks_topbar_pills_and_portfolio_ux tests/test_ux1_shell_e2e.py::test_stage22d_screener_alerts_backtest_settings_ai_and_health_ergonomics` | **20 passed, 0 skipped** in **39.73s** |
| Classic web functional suite | `python webapp/test_app.py` | **ALL 58 WEBAPP TESTS PASSED** (`exit 0`) |
| Script-style test 1 | `python tests/test_brokers.py` | **ALL BROKER TESTS PASSED** (`exit 0`) |
| Script-style test 2 | `python tests/test_data_sources.py` | **ALL DATA SOURCE TESTS PASSED** (`exit 0`) |
| Script-style test 3 | `python tests/test_integration_pipeline_trade.py` | **ALL INTEGRATION TESTS PASSED** (`exit 0`; Test 3 internally skipped on deterministic HOLD seed) |
| Script-style test 4 | `python tests/test_llm_integration.py` | **ALL UNIT TESTS PASSED** (`exit 0`) |
| Script-style test 5 | `python tests/test_metrics_utils.py` | **ALL METRICS_UTILS TESTS PASSED** (`exit 0`) |
| Script-style test 6 | `python tests/test_pipeline_synthetic.py` | **ALL TESTS PASSED** (`exit 0`) |
| Script-style test 7 | `python tests/test_trading.py` | **ALL TRADING TESTS PASSED** (`exit 0`) |
| Dependency consistency (`pip check`) | `python -m pip check` | `No broken requirements found.` (`exit 0`) |
| Clean Python 3.11 venv install & critical dep check | Fresh `venv` + `-r requirements.txt -r webapp/requirements.txt gunicorn pytest -c requirements-constraints-py311.txt` | Clean install + `pip check` + `numpy`/`pandas`/`scipy`/`scikit-learn`/`tensorflow`/`keras`/`wsgi` (`CLEAN_PY311_CRITICAL_DEPS_OK`) |
| Static mirror SHA-256 parity | All 6 file pairs in `public/static/*` vs `webapp/static/*` | **6/6 pairs identical** (`ws.js` = `124a77151384...`) |
| Diff hygiene | `git diff --check` | Zero whitespace errors (`exit 0`) |

---

## 7. Remaining Risks

1. **Linux CI Execution Pending Push:** All runtime & Playwright tests passed locally on Windows Python `3.11.0`, and Linux wheel resolution passed `pip --dry-run`; actual Ubuntu Linux GitHub Actions execution happens once committed & pushed (`phase2/reconciled-hardening`).
2. **GitHub Branch Protection Gap (`F-02`):** Until the owner approves adding `"Deterministic browser smoke"` and `"Full pytest suite"` to `main` branch protection, only `"Security, CSRF and route tests"` formally blocks GitHub PR merges.
3. **Production Services Offline (`404` Baseline):** Per [`reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md`](../../reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md), Vercel & Render hosts still require owner dashboard restoration and setting `WEBAPP_ADMIN_PASSWORD_HASH`.
4. **Retained P3 Items:** Non-blocking P3 backlog items (`P3-1` extreme integer bounds, `F-04`..`F-08` minor UI/auth edge cases, `F-11` nightly extended browser matrix, `F-14` standalone `sys.path` in `test_v21_backtest_diagnostics.py`) remain out of scope for this P2 remediation.

---

## 8. Git Status & File Inventory (No Commit / Push Performed)

- **Branch:** `phase2/reconciled-hardening` (`HEAD` = `f7410e1`)
- **Diff summary across 28 tracked modified files:** `1,097 insertions(+), 174 deletions(-)`
  - Modified runtime/deploy/CI/docs: `.github/workflows/ci.yml`, `README.md`, `config.py`, `data_sources/upstox_source.py`, `docs/API.md`, `market_data.py`, `portfolio_analytics.py`, `public/static/ws.js`, `render.yaml`, `reports/PHASE2_PRODUCTION_RECOVERY_PLAN.md`, `trading/trade_executor.py`, `webapp/api_v2.py`, `webapp/app.py`, `webapp/static/ws.js`, `wsgi.py`
  - Modified tests: `tests/conftest.py`, `tests/test_data_sources.py`, `tests/test_f_be_06_malformed_bodies.py`, `tests/test_hardening.py`, `tests/test_integration_pipeline_trade.py`, `tests/test_live_order_safety.py`, `tests/test_paper_concurrency.py`, `tests/test_phase2_ui_contracts.py`, `tests/test_s1_deploy_consistency.py`, `tests/test_trading.py`, `tests/test_v24_fuzz_post.py`, `tests/test_v24_n2_currency.py`, `webapp/test_app.py`
- **Untracked new deliverables (safe to stage explicitly):**
  - `requirements-constraints-py311.txt`
  - `tests/test_v24_p2_remediation.py`
  - `reports/audit/PHASE2_FINAL_REMEDIATION_REPORT.md`
  - *(Note: `reports/audit/PHASE2_P2_CLOSURE_REPORT.md` also remains untracked from the prior closure pass.)*
- **Untracked local data (MUST NEVER BE COMMITTED):**
  - `backups/` (`backups/workstation-backup-2026-11-29.json` — preserved untouched)

---

## 9. Commit Readiness Verdict

**VERDICT: READY FOR EXPLICIT COMMIT AND PUSH TO `phase2/reconciled-hardening` (PENDING USER APPROVAL).**
Stage files explicitly by path (never `git add -A` or `git add .`), keep `backups/` untracked, push to `phase2/reconciled-hardening` once approved to trigger Linux CI across all 3 jobs, and request owner confirmation before applying the proposed `main` branch-protection status check update.
