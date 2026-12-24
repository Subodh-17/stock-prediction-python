# Production Transformation: Phase 0 Baseline Audit

**Date:** 2026-12-24
**Audited commit:** `69b0d90cf68b68b30d477fb921929dc50445ff97` (`phase2/reconciled-hardening`)
**Method:** code reading, scripted requests against the app on scratch data, live market data, 30 page screenshots in Chrome, read-only GitHub, Render, Vercel and Supabase lookups.

Nothing in this phase changed application code, production, GitHub settings or saved user data.

---

## 1. Summary

The application is in better shape than its hosting. The backend is well tested and fails safely in most places. The main facts that change the plan:

1. **There is no production to repair.** The connected Render workspace and Vercel team contain no service or project for this app. Both public addresses return 404. Hosting must be created again.
2. **There is no database.** The app has no database code. All state is JSON and CSV files on local disk, for one administrator. Neither Render Postgres nor any Supabase project belongs to this app.
3. **One exploitable security defect was found:** an open redirect on the sign-in page.
4. **Several pinned packages have published vulnerabilities**, including Jinja2 and Werkzeug.
5. **The dashboard is the weakest page.** It repeats feed telemetry three times but shows no indices, movers, portfolio summary or alerts.

## 2. Architecture as found

| Layer | What exists |
|---|---|
| Frontend | Vanilla JavaScript single-page app, 15 pages, no build step. `public/` for Vercel, mirrored in `webapp/static` for Flask |
| Backend | Flask, one Gunicorn worker with 4 threads. 18 classic routes and about 80 `/api/v2` routes |
| Jobs | In-memory queue and one worker thread. Jobs and results are lost on restart |
| Storage | JSON files with atomic writes, file locks, `.bak` copies and recovery (`json_store.py`) |
| Market data | Yahoo Finance, with Upstox and Groww as local-only fallbacks |
| Models | Linear regression, LSTM, regularised and calibrated models, naive and drift baselines |
| Users | One administrator. There are no user accounts, so there is no cross-user data to isolate |
| CI | Three GitHub Actions jobs, all green on `69b0d90` |

## 3. Production and infrastructure state

| Item | Evidence | State |
|---|---|---|
| Vercel address | `404 DEPLOYMENT_NOT_FOUND` | No project for this app in the connected team |
| Render address | `404`, `x-render-routing: no-server` | No service for this app in the connected workspace |
| Render Postgres | API returned no instances | Not used |
| Supabase | Three projects, all for other applications | Not used. Not touched |
| Render Auto-Deploy | `autoDeployTrigger: off` in `render.yaml` | Nothing to deploy to today. Must be confirmed again once a service exists |
| Data at risk from a deploy | No live service exists | None on Render. Local files and `backups/` hold the only known copies |
| Branch protection on `main` | GitHub API | Only 1 of 3 CI jobs is required. Force pushes are blocked |
| Open pull requests | #4, #5, #6 | Not part of this work. Left alone |

If the app was hosted under a different account, that account was not visible to this audit.

## 4. Findings

Severity: **High** = fix before any deployment. **Medium** = fix in this programme. **Low** = improvement.

| ID | Severity | Finding and evidence | Files | Recommended fix | How to verify |
|---|---|---|---|---|---|
| B-01 | High | **Open redirect.** Signed in, `GET /login?next=https://evil.example` redirects there. After sign-in, `next=/<tab>/evil.example` redirects to `//evil.example`. Useful for phishing | `webapp/app.py` `login()` | One shared check that allows only local paths | Tests for both forms and normal paths |
| B-02 | High | **Vulnerable pinned packages.** `pip-audit` on 92 packages: Pillow (43 entries), Jinja2 (8), soupsieve (4), certifi (2), Werkzeug (1), pytest (2, CI only) | `requirements-constraints-py311.txt` | Move to fixed versions and run the full suite against them | `pip-audit` clean or each remainder explained |
| B-03 | High | **No hosting.** See section 3 | None | Owner creates the services | Live checks after an approved deploy |
| B-04 | Medium | API 404, 405 and 413 errors return HTML, not JSON | `webapp/app.py` | JSON errors for every `/api/` path | Contract tests |
| B-05 | Medium | A very large number returns 500 on `/api/v2/backtest/calibrated` (`OverflowError`) | `webapp/api_v2.py` | Treat as invalid input: 400 | Test with a 400-digit number |
| B-06 | Medium | No readiness check. `/api/health` returns 200 even if storage is unusable | `webapp/app.py` | Keep it as liveness and add `/api/ready` | Tests for ready and not ready |
| B-07 | Medium | No request ID or access log, so an error seen by a user cannot be matched to a log line | `webapp/app.py`, `logging_utils.py` | `X-Request-ID` and one log line per request, without query strings | Tests, including that private values are never logged |
| B-08 | Medium | Dashboard lacks indices, movers, portfolio summary and alerts, and repeats telemetry | `ws.js` `VIEWS.overview` | Rebuild the page from existing APIs | Browser tests and screenshots |
| B-09 | Medium | A finished forecast is lost from the page if its result request fails once | `ws.js` `trackJob` | Clear the job record after the result loads | Browser test |
| B-10 | Medium | A leftover job record stops the last saved forecast from being restored | `ws.js` `restoreSavedForecast` | Restore it once the job is known to be lost | Browser test |
| B-11 | Medium | Single-process design: jobs, forecast results and rate limits are in memory | `forecast_service.py`, `api_v2.py` | Acceptable for one administrator. Keep one worker and document it | Documentation |
| B-12 | Medium | Free Render storage is erased on deploy, restart and idle spin-down | `render.yaml` | Known and accepted by the owner. Use backup and restore | Restore drill |
| B-13 | Low | A gain of exactly zero shows as "▼ 0.0000" | `ws.js` portfolio table | Neutral marker, two decimals | Browser test |
| B-14 | Low | No HSTS header in production | `webapp/app.py` | Add in production only | Test |
| B-15 | Low | No test covers the startup password check in `wsgi.py` | `wsgi.py` | Add a test that imports it in production mode | The test fails if the call is removed |
| B-16 | Low | `test_v21_backtest_diagnostics.py` fails when run alone | `tests/` | Set the import path | Run the file alone |
| B-17 | Low | No forecast history over time and no forecast-change alerts | Not implemented | Needs a stored forecast log. See section 6 | Separate feature |
| B-18 | Low | `ws.js` is 3,572 lines (348 KB) in one file | `ws.js` | Put new pages in their own files. Do not rewrite it | Review |

## 5. Areas that need no major change

- **Models:** train and test data are split by time, never shuffled. Models are compared with naive and drift baselines on the same days, with bootstrap intervals and a significance test. The app states that models have not beaten the naive baseline. Forecasting is off in production.
- **Market data:** quotes carry source, timestamps, currency and freshness. Missing currency is no longer guessed. Paper buys refuse stale or unverified quotes.
- **CSRF, sessions and secrets:** tokens are required on every state-changing route tested. Secrets are redacted from logs.
- **XSS:** the interface never uses `innerHTML`, and the content security policy allows only local scripts.
- **Live trading:** off by default, behind several independent switches.
- **Layout:** no horizontal overflow, page errors or missing headings on 15 pages at 1440 and 390 pixels.

## 6. Requested features that do not fit the current design

| Request | Position |
|---|---|
| PostgreSQL, migrations, pooling, row-level security | Not applicable: there is no database. Adding one is an owner decision with hosting cost |
| Isolation between users | Not applicable: one administrator. It becomes essential if accounts are ever added |
| Forecast history and forecast-change alerts | Possible later, but forecasting is off in production and results are not validated |
| Push or email notifications | Needs an external service and credentials. Alerts are checked when the app is open |

## 7. Performance baseline

Local Flask server, warm cache, median of 5 requests.

| Request | Time | Size |
|---|---|---|
| Home page | 8 ms | 13 KB |
| `ws.js` | 14 ms | 348 KB, uncompressed |
| `/api/v2/meta` | 8 ms | 0.5 KB |
| `/api/v2/quote` (cached) | 8 ms | 0.8 KB |
| `/api/v2/portfolio` | 10 ms | 1.1 KB |
| `/api/v2/portfolio/analytics` | 13 ms | 41 KB |
| `/api/v2/chart` | 41 ms | 37 KB |
| Page ready in Chrome | 0.65 s warm, 1.5 s first load | |

No server-side bottleneck was found. These figures say nothing about hosted performance.

## 8. Plan

1. Fix B-01, B-02, B-04 to B-07, B-09, B-10 and B-13 to B-16.
2. Build Cosmic Market Insights as an isolated package.
3. Rebuild the dashboard (B-08).
4. Run the full test, browser, accessibility and security checks.
5. Stop at the deployment gate and ask the owner.
