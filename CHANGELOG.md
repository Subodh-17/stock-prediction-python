# Changelog

All notable changes to Stock Prediction Python are documented in this file. Historical per-version logs remain under `docs/` (`V17_CHANGES.md`–`V22_CHANGELOG.md`) and `reports/` (`V23_*`, `PHASE2_*`, `audit/*`).

## Unreleased

- **Cold start:** the free Render server stops when idle, and opening the site then showed a bare "502". Vercel now shows a starting page that checks `/api/health` every 5 seconds for at most 2.5 minutes and then opens the same address. A page that is already open waits in the same way, with one check for all its reads. Forms and orders are never sent twice.
- **PDF export:** a damaged font file no longer stops the export (`TTFError`); amounts then show INR instead of ₹.
- **Calibrated model files:** loading an unsigned file is refused unless the caller passes `allow_unsigned=True`. An interrupted save leaves no half-written file. A correctly signed file is also refused when its format or the scikit-learn version that wrote it does not match.
- **Starting page:** opened directly at `/wake/index.html` it reloaded itself for ever once the server was awake. Vercel now serves only its script and style there.
- **Tests:** every address the browser code asks for must exist in the API, with the method it uses.

## 2026-12-28

- **Calibrated forecast:** BUY and SELL now need the model to beat the plain base rates on its held-out days. Before, all of 300 random price series got a BUY or SELL; now about 4% do. Of 60 series with a strong real pattern, 80% still get one.
- **Backtest:** buy-and-hold pays entry slippage and is valued at the last close, like a strategy that still holds. A strategy that buys on day 1 and never sells now ties with it, and the chart ends at the number shown.
- **Forecast jobs:** a cached result can no longer push a running forecast off the job list.

## [Unreleased] — Final Closure Hardening (2026-12-24, local on top of PR #7 `2e16842`)

### Security
- Enforced strict `(scheme, hostname, effective_port)` matching for explicit URL entries in `CORS_ALLOWED_ORIGINS` and stopped pairing `Access-Control-Allow-Credentials: true` with bare `*` wildcards (`webapp/app.py`).
- The same exact match now applies to the server's own address, to entries without a scheme (`https` is meant) and to `https://*.` entries: another port or scheme is refused. Answers carry `Vary: Origin` (`webapp/app.py`).
- `X-Forwarded-Prefix` is no longer trusted, and `WEBAPP_PROXY_HOPS` says how many `X-Forwarded-For` entries are (default 1, as before) (`webapp/app.py`, `config.py`).
- Enforced `_strict_bool(body, "walk_forward", False)` on `POST /api/v2/forecast` so string `"false"` is rejected with `400 invalid_input` rather than coerced to `True` (`webapp/api_v2.py`).
- Sanitized unexpected exception messages in `/api/v2/forecast/calibrated` and `/api/v2/backtest/calibrated` so internal exception details/paths are logged server-side only; `/api/v2/ai/research` continues to apply `security.redact(...)` per its existing contract (`webapp/api_v2.py`).
- A browser that has signed in before has its own sign-in limit (signed `known_device` cookie), so a stranger's wrong passwords through the shared Vercel address cannot lock the owner out (`webapp/api_v2.py`, `webapp/app.py`).
- Hardened `scripts/package_release.py`: `verify_archive()` now rejects archive members outside `stock_prediction_python/` or with `..` traversal, absolute or drive paths, backslashes, links and names that differ only in case; the packager skips links and ignores letter case in its exclusions, and leaves out downloaded trade logs; expanded `EXCLUDE_GLOBS` (`trade_log.csv*`, `*.bak`, `*.bak-*`, `*.tmp`, `*.pem`, `*.key`, `*.p12`, `credentials.json`, `secrets.json`, `*.secret`, downloaded `workstation-*backup*.json` files); expanded `SECRET_PATTERNS` (`sk-proj-`, `gho_`, `github_pat_`, `xoxb-`/`xoxp-`, `scrypt:`/`pbkdf2:` hashes, `:` key-value assignments); updated `REQUIRED` with deployment/recovery files; narrowed filename check so legitimate paths containing `"manifest"` are permitted.
- `backups/`, downloaded backups, trade logs and research notes, database files and key files are now git-ignored (`.gitignore`).
- SQLite side files (`-wal`, `-shm` and `-journal` of `*.db`, `*.sqlite` and `*.sqlite3`) can hold recent rows. They are now git-ignored and left out of release packages (`.gitignore`, `scripts/package_release.py`). The ignore rules for databases and side files match any letter case, also on Linux.
- Release packages also leave out downloaded research notes and the `.vercel` folder, which holds account and project IDs (`scripts/package_release.py`).

### Honest forecasts and quotes
- A rate limit or an outage at Yahoo no longer turns a bare symbol into its Indian listing (`INFY` in New York into `INFY.NS` in Mumbai), through Yahoo itself or through Upstox and Groww. Only Yahoo's answer that it does not know the symbol does (`data_sources/`).
- A forecast made from another listing than the one entered is never traded, and `/api/predict`, `/api/signal` and `/api/backtest` return the listing used (`resolved_ticker`).
- Paper purchases work again when Yahoo refuses its summary call. The price it then sends has no stated delay; it is accepted under the same age limits as a delayed price and shown as "Delay not stated". Old prices are still refused (`market_data.py`).
- Every forecast now starts with whether it beat the naive guess (tomorrow's close = today's), before any price or signal. The pages already read a `beats_naive` value that was never set, so they always reported a failure; it is now computed (`evaluation.py`).
- The headline is named after the models that have weight. With the default weights that is the LSTM alone, not an ensemble.
- `POST /api/predict` and `POST /api/signal` return the naive comparison (`baseline`) and the model name (`model`).
- Paper buys and sells now pay a trading cost of 0.1% (`PAPER_TRANSACTION_COST_PCT`), as the backtest already did; the portfolio page states it and Portfolio Intelligence shows the total paid. Trades made before this keep a cost of 0, and the file formats are unchanged (`trading/brokers/paper_broker.py`, `portfolio_analytics.py`).
- A paper order says which price it used and when the market was closed (`market_data.fill_basis`).
- Removed "real-time" from the page descriptions and the 12-instrument claim, which has no result file. `docs/V20_FINAL_VERIFICATION_REPORT.md` is marked as superseded.

### Hosting
- `vercel.json` now holds the setup of the live site: Vercel serves the demo and `/static` and forwards the rest to Render. Before, a merge could have replaced the live site with a second copy of the app that ran on Vercel with its own saved data.

### Static read-only demo
- `vercel.json` now serves `public/demo/`, which works with no server. It replays answers this app gave to invented prices, shows a "synthetic prices" banner on every page, and answers every save with "Read-only demo". The full application is unchanged. `/api` is no longer forwarded to the deleted Render address (`scripts/export_demo.py`, `public/demo/`, `vercel.json`).

### Astrology page off by default
- The Cosmic Market Insights page is hidden and `/api/v2/cosmic*` answers `404` unless the server has `COSMIC_ENABLED=true`. The code stays. Saved birth details are not deleted; delete them on the page before switching it off, or delete `.cosmic_profile.json` (`config.py`, `webapp/cosmic_api.py`, `ws.js`).

### Reliability & Data Integrity
- Two requests at the same moment no longer make the Cosmic page answer `500` on its first use after a start: `astronomy-engine` shares a half-built Pluto table between threads, so its calls now take a lock (`cosmic/ephemeris.py`).
- The paper portfolio, trade log, live-order ledger and AI spend counter now follow `WORKSTATION_DATA_DIR`. Before, a server set up with a persistent disk as documented still lost them on every deploy. Existing files are copied at startup and the originals stay (`config.py`).
- Extended `GET /api/ready` to verify trading store readability (`portfolio_backup.trading_readable()`, which does not parse the trade log, so a long log is neither slow nor reported as unreadable) and writability of the folder of every saved file while keeping boolean-only public output (`webapp/app.py`).
- The two calibrated routes answer `500` for an internal failure (was `400`), `422 insufficient_data` for too little history, and `400` for an invalid `period` before any download (`webapp/api_v2.py`).
- Quoted `autoDeployTrigger: 'off'` in `render.yaml` as in Render's reference: YAML can read a bare `off` as false.
- Guarded `os.path.getsize(config.TRADE_LOG_PATH)` against TOCTOU `OSError` in `portfolio_backup.trading_status()`.
- Added `math.isfinite(q.price)` guard to `paper_order` `SELL` validation (`webapp/api_v2.py`).
- Preserved the V24-N2 `/api/v2/portfolio` `incomplete: True` contract while stopping `/api/v2/risk` and `/api/v2/risk/size` from dividing by or sizing against partial equity, and made `/api/v2/risk/size` fail closed with `409 unknown_currency` when any held position currency is unresolved (`webapp/api_v2.py`).
- Passed `split_ratio=config.TRAIN_TEST_SPLIT` to `prepare_log_return_regression_data()` in `backtest_calibrated()` (`webapp/api_v2.py`).
- Fixed `scripts/release_gate.py` `parse_pytest_summary()` to scan backward for the summary line instead of inspecting only the last output line.
- Added `("render", "/static/theme-init.js", "webapp/static/theme-init.js")` to `scripts/verify_deploy_parity.py`.

### Frontend UX (`public/static/ws.js` & mirrored `webapp/static/ws.js`)
- A failed forecast cancel says so, stays on screen and can be repeated. Before, the next progress update erased it.
- Disabled the simulated paper-order submit button while `POST /api/v2/paper/order` is in flight, until the page has been redrawn. The confirmation now stays, even when the refresh after it fails; the redraw used to remove it at once.
- A theme change redraws only the charts, in the new colours. The page is no longer rebuilt, so forms keep their text and focus.

### Code Quality & Documentation
- Resolved all `pyflakes` issues on edited runtime modules (`market_data.py`, `webapp/app.py`, `trading/trade_executor.py`, `scripts/release_gate.py`).
- Fixed all 25 broken relative links across `docs/METHODOLOGY.md` (5) and `reports/audit/PHASE2_P2_CLOSURE_REPORT.md` (20).
- Updated outdated documentation in `docs/METHODOLOGY.md` (default ensemble weights), `docs/API.md` (JSON requirement on `/api/v2/*`, `/api/ready` auth exemption, `LEGACY_PREDICT_WAIT_SECONDS=120.0`, async `/api/signal` and `/api/backtest`), `README.md` (`58` webapp checks, 8.0 MB restore cap, auth default, `render.yaml` note), `reports/audit/PHASE2_P2_CLOSURE_REPORT.md`, and `reports/audit/PRODUCTION_DEPLOYMENT_VERIFICATION.md` (PR #6 closed).
- Added regression suite `tests/test_v25_closure_regressions.py`.
- `tests/test_antigravity_fixes.py` no longer leaves saved results dated in the future, which made a live-trade test fail when it ran within a minute after it.

## [PR #7] — `feat/production-transformation` (`2e16842`, 2026-12-24)
- Rebuilt Market Overview dashboard (indices, movers, portfolio summary, alerts) with freshness badges and panel error isolation.
- Added isolated Cosmic Market Insights entertainment page (`cosmic/`, `webapp/cosmic_api.py`, `public/static/cosmic.{js,css}`, `webapp/static/cosmic.{js,css}`).
- Closed login open-redirect, JSON API error formatting, `/api/ready`, request IDs (`X-Request-ID`), HSTS in production, and full route auth audit.
- Added `scripts/restore_drill.py` and guides (`docs/DEPLOYMENT_AND_RECOVERY.md`, `docs/USER_GUIDE.md`, `docs/COSMIC_INSIGHTS.md`).
- Updated `requirements-constraints-py311.txt` and `requirements-lock.txt` (`certifi==2026.10.18`, `pillow==13.0.0`, `soupsieve==4.1.6`, `Jinja2==3.1.6`, `Werkzeug==3.1.9`, `astronomy-engine==2.1.19`, `tzdata==2026.4`).
- Included all 4 commits from closed PR #6 (`v24/slice1-safety-net`: V24-N1 render race, SHA-256 static mirror test, `/api/health` commit reporting, Vercel shell parity & dead root `index.html` removal).
- Linux CI run `51631504375` passed all 3 jobs (`Security, CSRF and route tests`: `374 passed, 1 skipped` + `58` webapp checks; `Deterministic browser smoke`: `34 passed`; `Full pytest suite`: `1773 passed, 14 skipped`).

## [Phase 2 Hardening] — `phase2/reconciled-hardening` (`69b0d90`, 2026-12-24)
- Unified stale/unverified/future-timestamp quote rejection (`market_data.validate_quote_for_buy`) and verified quote currency enforcement (`portfolio_analytics.paper_buy_currency_conflict`) across API, classic `/trade`, and CLI paper `BUY` paths.
- Added atomic Upstox NSE instrument cache writes and test isolation (`tests/conftest.py`, `tests/test_data_sources.py`).
- Guarded forecast job recovery by job ID ownership, polled status before timeout with transient retry, and separated `_forecastRunSeq` from `_forecastRestoreSeq`.
- Added `config.is_valid_password_hash()`, `wsgi.check_production_auth()`, fail-closed `503 misconfigured` auth handling, and `WEBAPP_ADMIN_PASSWORD_HASH` (`sync: false`) in `render.yaml`.
- Added `requirements-constraints-py311.txt` wired into `render.yaml` and all 3 CI jobs in `.github/workflows/ci.yml`.
