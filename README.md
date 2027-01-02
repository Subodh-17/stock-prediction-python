# Stock Prediction Research Workstation (Python)

A research tool that forecasts the next daily close of a stock, shows how that forecast did against the simplest possible
guess ("tomorrow = today"), and can turn it into a BUY / SELL / HOLD decision on a simulated paper account.

**The forecast is an LSTM neural network alone.** In [the recorded comparison](docs/V20_1_MODEL_INVESTIGATION.md) (4 US stocks,
99 days) no model here beat the simple guess, so treat every forecast as an experiment. Two other sources are available but
have weight 0 in the forecast unless you change it:

- **Linear Regression** on lagged prices and simple technical features. Shown in Model Evaluation for comparison.
- **LLM panel** (Claude, ChatGPT, Gemini, Grok, DeepSeek and optional free providers) for research commentary. Each answer is
  validated, malformed ones are dropped, and one provider failing never breaks a run.

Decisions run against a **simulated paper broker**. Real orders through Upstox or Groww are switched off, and are possible only
after deliberate configuration (see [Trading and live-order safety](#trading-and-live-order-safety)).

> **Not financial advice.** Nothing in this project can predict the market. LR and the LSTM are fit to past
> prices; the LLM panel is qualitative opinion. Backtests are simulations over held-out history under stated
> assumptions, not evidence of future profit. Live trading can lose real money, and you are solely
> responsible for anything you enable.

## Status: what is implemented and what is not

| Area | Status |
|---|---|
| Forecasting pipeline (LR, LSTM, LLM panel, fixed/dynamic ensemble, walk-forward validation, confidence summary, backtest) | Implemented; covered by offline tests with synthetic data |
| Market data (yfinance, Upstox and Groww fallbacks for Indian tickers) | Implemented; tested with mocks. **Not verified against live provider endpoints** in this repository's test environment |
| Web app: Quant Workstation (`/`, `/api/v2/*`) and the classic forms (`/predict`, `/results`, `/trade`) | Implemented; Flask test client + optional Playwright browser tests |
| Interactive research chart: candles / OHLC / line, 1m–1W timeframes, zoom, pan, crosshair, SMA, EMA, Bollinger, RSI, volume MA, benchmark comparison | Implemented; offline unit, API and Playwright browser tests. Chart data comes from Yahoo via yfinance only (delayed/historical, never live) |
| Watchlists (server-side, multiple lists, default list) and a technical screener over a bounded universe (price, change, SMA/EMA, RSI, volume / relative volume, Bollinger filters) | Implemented; offline unit, API and Playwright browser tests. Screener values come from completed daily bars (historical), never live |
| Watchlist condition alerts (price, RSI, SMA/EMA crosses, Bollinger breakouts, volume vs average; completed daily bars, evaluated on request), saved screener presets, screener CSV export, workstation backup/restore | Implemented; offline unit, API and Playwright tests. Alerts are read-only and never place orders; there is no background scheduler |
| Portfolio Intelligence (read-only analytics of the paper portfolio: holdings, P&L, allocation, concentration, hypothetical risk of today's weights, benchmark comparison, actual performance when the trade log reconciles) | Implemented; offline numerical, API and Playwright tests. Paper portfolio only; no currency conversion |
| Research Workspace (provider fundamentals with period/basis/source, rule-based technical context, research notes, structured theses with revision history, snapshots, comparison of 2–4 symbols, watchlist research status) | Implemented; offline unit, API and Playwright tests. Yahoo fundamentals (unofficial); no FX conversion; research notes are local files (not durable on the Render free plan) |
| Cosmic Market Insights: optional astrology page for entertainment, with an optional birth profile | Off by default (`COSMIC_ENABLED=true` switches it on). Planet positions checked against NASA JPL Horizons. Not a financial signal, and isolated from every financial calculation. See [docs/COSMIC_INSIGHTS.md](docs/COSMIC_INSIGHTS.md) |
| Paper trading (portfolio file, risk limits, audit log, thread-safe atomic persistence) | Implemented and tested |
| Live trading via Upstox / Groww (CLI and classic web flow only) | Implemented **behind opt-in gates**; tested only against mock brokers. **Never exercised against a real broker account by this project's tests** |
| Live-order idempotency, server-side confirmations, explicit order states, operator reconciliation | Implemented (this release); mock-broker tested |
| Live orders through the v2 JSON API | **Not implemented** (deliberately: `/api/v2/meta` reports `live_orders_via_this_api: false`) |
| Exactly-once broker execution, automatic reconciliation against broker order books, multi-host deployment, user accounts | **Not implemented** (see [Known limitations](#known-limitations)) |

## Architecture

```
data_sources/ (yfinance -> Upstox -> Groww, retries)  ->  data_loader.py (leakage-safe features & split)
        -> models/ (LR, LSTM) + ai_integrations/ (LLM panel)
        -> ensemble.py (+ validation.py walk-forward weights, confidence.py, backtest.py)
        -> trading/signal_generator.py (BUY/SELL/HOLD threshold rule)
        -> trading/risk_manager.py (sizing, daily cap, optional stop-loss / exposure / loss limits)
        -> trading/trade_executor.py -> paper broker (default) | live broker (opt-in, via order_ledger.py)
        -> trading/trade_log.py (append-only CSV audit log)
```

`main.py` (predict only), `trade.py` (predict and act) and `webapp/app.py` all call the same `pipeline.py`.

```
├── main.py / trade.py / pipeline.py / config.py / .env.example
├── data_sources/            yfinance, Upstox, Groww data access
├── models/  ai_integrations/   LR + LSTM models, LLM provider clients and panel
├── ensemble.py validation.py confidence.py backtest.py checkpoints.py evaluation.py
├── market_data.py chart_data.py indicators.py   quotes/history with freshness; chart candles, indicators, benchmark
├── watchlists.py screener.py   persistent watchlists (atomic, locked JSON file); bounded technical screener (+ CSV export)
├── alerts.py screener_presets.py json_store.py workstation_backup.py   alerts, presets, shared JSON store, backup
├── portfolio_analytics.py   read-only portfolio intelligence (metrics contract: docs/SPRINT5_PORTFOLIO_INTELLIGENCE.md)
├── fundamentals.py research_store.py research_workspace.py   research workspace (docs/SPRINT6_RESEARCH_INTELLIGENCE.md)
├── cosmic/                  astrology for entertainment; may not import, or be imported by, any financial module
├── trading/
│   ├── signal_generator.py  risk_manager.py  trade_log.py
│   ├── trade_executor.py    the only code path that can place an order
│   ├── order_ledger.py      live-order idempotency ledger + operator CLI
│   └── brokers/             base_broker.py, paper_broker.py, upstox_broker.py, groww_broker.py
├── webapp/                  app.py (classic routes, CSRF, live gates), api_v2.py, cosmic_api.py, templates/, static/
├── public/                  static mirror of the workstation shell; public/demo/ is the read-only demo Vercel serves
├── wsgi.py  render.yaml  Procfile  vercel.json      deployment (single gunicorn worker, 4 threads)
├── scripts/export_demo.py   records public/demo/ from invented prices
├── scripts/restore_drill.py  proves that a backup can be restored, in a temporary folder
├── scripts/verify_deploy_parity.py   read-only check that Render and Vercel serve a given release commit
├── tests/                   pytest suite + script-style tests
└── docs/                    API.md, METHODOLOGY.md, version change logs
```

## Setup

Python 3.11 (CI and Render deployment runtime). From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate                 # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements-full-local.txt -r webapp/requirements.txt -c requirements-constraints-py311.txt
pip install -r requirements-dev.txt -c requirements-constraints-py311.txt   # to run the tests
cp .env.example .env                      # Windows: Copy-Item .env.example .env
```

`requirements-constraints-py311.txt` pins the verified Python 3.11 runtime/CI constraint set used by both Render (`render.yaml`) and GitHub Actions (`.github/workflows/ci.yml`). `requirements-lock.txt` / `requirements-dev-lock.txt` remain for CPython 3.12 / Linux (`numpy==2.5.4`, which requires Python >=3.12). (The unused legacy V16 Windows snapshot was removed to clear outdated dependency alerts.)

## Configuration

All settings are environment variables read by `config.py`; `.env.example` documents most of them.
No key is required for paper trading on yfinance data with `--skip-llm`.

| Setting | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`, ... | empty | LLM panel providers (each optional) |
| `UPSTOX_*`, `GROWW_*` | empty | Indian-market data fallback, and the live brokers |
| `ENABLE_LIVE_TRADING` | `false` | Master switch for real orders. Never set by any CLI flag or request |
| `WEBAPP_LIVE_TRADING_TOKEN` | empty | Operator secret (32+ chars) required by the web live-trade routes; empty = refused |
| `MAX_POSITION_PCT` / `MAX_ORDER_VALUE` / `MAX_TRADES_PER_DAY` | 0.10 / 10000 / 5 | Always-on risk limits |
| `STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`, `MAX_PORTFOLIO_EXPOSURE_PCT`, `DAILY_LOSS_LIMIT_PCT` | 0 (off) | Optional limits (paper broker only for stop-loss/take-profit/daily loss) |
| `DUPLICATE_ORDER_WINDOW_SECONDS` | 60 | Refuse an identical live order acknowledged within this window |
| `LIVE_ORDER_LEDGER_PATH` | `.live_order_ledger.json` in `WORKSTATION_DATA_DIR` | Live-order ledger (see below) |
| `LIVE_CONFIRMATION_TTL_SECONDS` | 300 | Lifetime of a web live-trade confirmation |
| `LIVE_IDEMPOTENCY_KEY_TTL_SECONDS` / `LIVE_PENDING_STALE_SECONDS` | 86400 / 120 | Key expiry; when an in-flight order is presumed interrupted |
| `PAPER_PORTFOLIO_PATH` / `TRADE_LOG_PATH` / `AI_MONTHLY_SPEND_PATH` | in `WORKSTATION_DATA_DIR`: `.paper_portfolio.json` / `outputs/trade_log.csv` / `.ai_monthly_spend.json` | Per-file override. A value here wins over the folder, so leave these unset on a server with a persistent disk |
| `WORKSTATION_DATA_DIR` | empty (working directory) | Folder for every saved file, including the paper portfolio, trade log, live-order ledger and AI spend. Point it at a persistent disk in production |
| `WORKSTATION_STORAGE_DURABLE` | empty (unknown) | `true` once that folder is on persistent storage; `false` forces the "not persistent" warning |
| `WATCHLIST_PATH` / `SCREENER_PRESETS_PATH` / `ALERTS_PATH` | in `WORKSTATION_DATA_DIR`: `.watchlists.json` / `.screener_presets.json` / `.alerts.json` | Per-file override |
| `WATCHLIST_MAX_LISTS` / `WATCHLIST_MAX_SYMBOLS` / `SCREENER_MAX_PRESETS` | 20 / 50 / 50 | Store limits |
| `RESEARCH_PATH` / `RESEARCH_MAX_BYTES` | `.research.json` in `WORKSTATION_DATA_DIR` / 1000000 | Research notes, theses and snapshots (one JSON document, included in the backup) and its size cap |
| `COSMIC_ENABLED` | false | Shows the astrology page (entertainment only). When off there is no link and `/api/v2/cosmic*` answers 404 |
| `COSMIC_PROFILE_PATH` | `.cosmic_profile.json` in `WORKSTATION_DATA_DIR` | Optional birth profile. Private: written only after consent and never part of a backup |
| `FUNDAMENTALS_TTL_SECONDS` / `FUNDAMENTALS_DEGRADED_TTL_SECONDS` / `FUNDAMENTALS_FAILURE_TTL_SECONDS` / `FUNDAMENTALS_CONCURRENCY` | 43200 / 1800 / 120 / 3 | Fundamentals cache, shorter cache when the provider summary was unavailable, failure back-off, provider calls in flight |
| `RESEARCH_MAX_NOTES` / `_PER_SYMBOL` / `RESEARCH_MAX_THESES` / `_PER_SYMBOL` / `RESEARCH_MAX_REVISIONS` / `RESEARCH_COMPARE_MAX_SYMBOLS` | 1000 / 200 / 200 / 20 / 50 / 4 | Research limits |
| `PORTFOLIO_RISK_FREE_RATE_ANNUAL_PCT` | 0 | Default annual risk-free rate for Portfolio Intelligence Sharpe ratios (a request may pass `rf`) |
| `ALERTS_MAX` / `ALERTS_MAX_PER_SYMBOL` / `ALERTS_MAX_FETCHES` / `ALERTS_HISTORY_MAX` / `ALERTS_MIN_EVAL_INTERVAL_SECONDS` | 100 / 10 / 30 / 500 / 60 | Alert limits (definitions, per symbol, new downloads per evaluation, history kept, minimum gap between full evaluations) |
| `SCREENER_MAX_SYMBOLS` / `SCREENER_MAX_FETCHES` / `SCREENER_CONCURRENCY` / `SCREENER_SCAN_DEADLINE_SECONDS` | 50 / 30 / 3 / 90 | Screener request limits (symbols per scan, new downloads per scan, downloads in flight, time limit) |
| `SCREENER_CUSTOM_UNIVERSE` | empty | Optional operator-defined universe (comma-separated symbols, capped at `SCREENER_MAX_SYMBOLS`) |
| `WEBAPP_SECRET_KEY` | random per process | Required (32+ chars) in production; `wsgi.py` refuses to start otherwise |
| `CORS_ALLOWED_ORIGINS` | empty | Other addresses that may call the API, comma-separated. Scheme, host and port must match exactly; no scheme means `https` |
| `WEBAPP_PROXY_HOPS` | 1 | Proxies of the host itself that add to `X-Forwarded-For` (production only). See `docs/DEPLOYMENT_AND_RECOVERY.md` before changing it |
| `WEBAPP_AUTH_ENABLED` | `false` locally / `true` in production | Enforces session/API-key auth across UI and `/api/*` when active |
| `WEBAPP_ADMIN_PASSWORD_HASH` | empty | Werkzeug `scrypt`/`pbkdf2` password hash (Render `sync: false`); required in production when auth is enabled (`wsgi.py` refuses missing or malformed hashes) |

Local state files (`.env`, `.paper_portfolio.json`, `.live_order_ledger.json`, `.watchlists.json`,
`.screener_presets.json`, `.alerts.json`, `.research.json`, `.cosmic_profile.json`, broker token caches, `outputs/`,
`checkpoints/`) are git-ignored and must never be committed. Neither must a downloaded backup or a password hash.

## Usage

```bash
python main.py --ticker AAPL --period 2y --skip-llm          # forecast only; writes charts + report.json to outputs/
python main.py --ticker AAPL --walk-forward --dynamic-weights --backtest
python trade.py --ticker AAPL --skip-llm                      # forecast, then paper-trade the signal
python webapp/app.py                                          # http://127.0.0.1:5000
```

New to the app? Start with the [user guide](docs/USER_GUIDE.md).

The web app serves the **Quant Workstation** at `/` (market overview, research, watchlists, market screener, forecast
lab, evaluation, backtesting, AI research, paper portfolio, risk, health, settings, alerts) backed by `/api/v2/*`, plus the classic
server-rendered flow (`/predict` → `/results` → CSV/PDF export, Paper Trade, gated Live Trade).

## Market analytics and charting

**Instrument Research** (`#/research`) shows an interactive chart drawn in-house on a canvas (no chart library or
CDN; the app's CSP allows only same-origin scripts):

- **Chart types:** candles (up hollow, down filled), OHLC bars, close line. Volume pane with its own scale; RSI pane
  (0–100, 30/70 guides) when RSI is on.
- **Timeframes:** 1m, 5m, 15m, 30m, 1h, 1D, 1W, each with only the ranges the provider serves (for example 1m: 1d/5d;
  1h: up to 1y). A timeframe for which the provider returns no bars is shown as an empty state and disabled for that
  instrument until Refresh. Times are exchange-local.
- **Indicators:** SMA and EMA (up to 3 each), Bollinger Bands, RSI, volume MA; configurable periods, show/hide,
  remove, duplicates and out-of-range values refused. Default: SMA 20 and SMA 50. Formulas and defaults:
  [docs/METHODOLOGY.md](docs/METHODOLOGY.md#interactive-chart-candles-indicators-and-benchmark-comparison).
- **Interaction:** hover crosshair with axis labels and tooltip, data window with OHLCV and indicator values, wheel or
  `+`/`−` to zoom, drag or Shift+arrows to pan, arrow keys step through bars (announced to screen readers), `0` or
  double-click to fit. Reset restores defaults. Every chart has a data-table equivalent.
- **Price & volume panel:** last bar close, previous close, change, session open/high/low/volume, range high/low,
  20-bar average volume, beside the quote and its live/delayed/cached badge.
- **Benchmark comparison** (optional): NIFTY 50, SENSEX, NIFTY Bank, S&P 500 or NASDAQ Composite, as percentage
  change from the first bar both series share. A benchmark failure never affects the main chart.
- **Data quality:** invalid bars are dropped and counted (never repaired), gaps are reported (never filled), a
  still-forming bar is marked. Intraday bars are labelled *unverified* because Yahoo's delay is not guaranteed.

The Market Overview chart still uses the daily `/api/v2/history` endpoint.

## Watchlists and market screener

**Watchlists** (`#/watchlists`, shortcut `g w`) are saved on the server in one local JSON file (`WATCHLIST_PATH`):
up to 20 lists of up to 50 symbols, one of them the *default* list shown on Market Overview. Create, rename, delete
(with confirmation; the last list cannot be deleted), make default, add and remove symbols. Symbols are validated
(syntax and supported exchange) and stored in canonical form, so `TCS.NS`, `nse:tcs` and `NSE:TCS` are one entry and a
duplicate is refused. Each row shows the quote (last, change, volume, freshness badge, provider) and, from completed
daily bars, RSI 14, trend (close vs SMA 50 vs SMA 200), distance from SMA 50 and the bar those values describe.
Missing values are shown as "—", never as zero. Writes are atomic and locked; a stale edit from another tab is
refused (409) instead of overwriting it; an unreadable file is never overwritten and can be recovered from the UI
(the bad file is kept). A browser-only list from earlier versions can be imported once, on request.

**Market Screener** (`#/screener`, shortcut `g n`) evaluates technical filters over a **small, bounded universe, not
the whole market**: NSE large caps (curated, 25), US large caps (curated, 25), indices & ETFs (10), any watchlist, a
custom list of up to 50 symbols, or an operator-configured list. Filters (combined with AND): price and change
(percent and absolute), close above/below an SMA, SMA and EMA fast/slow position or cross within N bars, RSI range and
oversold/overbought zones, minimum volume, relative volume (bar volume ÷ mean of the previous N bars), Bollinger
position, %B and squeeze. Results are sortable (missing values always last), paged (25 rows), and each row can be added
to a watchlist or opened in Instrument Research. Every value is computed from **completed daily bars** (a bar whose
session is still trading is excluded) and each row states its bar; an optional *as of* date evaluates an earlier bar
using only data up to that date. Definitions: [docs/METHODOLOGY.md](docs/METHODOLOGY.md#watchlists-and-market-screener).

Provider load is bounded: at most 50 symbols per scan, at most 30 new downloads per scan (further uncached symbols are
reported as *skipped*; scanning again continues from the cache), 3 downloads in flight across all scans, one scan at a
time, a 90 s time limit, and no further downloads after a provider rate limit. Downloads share the Research chart's
daily cache, so repeated scans make no provider requests. Scans run as background jobs with progress and cancellation;
a symbol that fails is labelled (no data, provider error, rate limited, insufficient data, skipped) and never hidden.

## Alerts, screener presets, CSV export and backup

**Alerts** (`#/alerts`, shortcut `g l`; also *Alert…* on any watchlist row) watch one symbol for a condition: close
above/below a price, close crossing a price, RSI above/below a level, SMA or EMA crossover, close crossing an SMA or EMA,
Bollinger Band breakout, volume ≥ a multiple of its average. They use **completed daily bars only** and are evaluated
when you press *Evaluate now*, or automatically when the Alerts page opens and the last run is more than 15 minutes old
— there is no background scheduler (an operator may call `POST /api/v2/alerts/evaluate` from an external scheduler).
An alert triggers at most once per daily bar; above/below alerts trigger when the condition becomes true and re-arm only
after it has been false on a later bar; *once* alerts wait to be re-armed. Statuses: active, triggered, paused, expired,
invalid, insufficient data. Each alert shows its last value, the bar it was evaluated on (exchange-local date and time
zone), when it was evaluated and when it last triggered; triggers are kept in a bounded history. **Alerts never place,
change or cancel orders.** Rules: [docs/METHODOLOGY.md](docs/METHODOLOGY.md#watchlist-alerts).

**Screener presets** (Screener → *Saved presets*) store the universe, custom symbols, filters and sort — never results.
Save as new, load, update, rename, duplicate, delete (with confirmation). A preset that no longer validates (for
example its watchlist was deleted) is marked ⚠ with the reason and is not applied.

**CSV export** (Screener → *Export CSV*) downloads the current results with a fixed column order (see
[docs/API.md](docs/API.md#screener-csv-export)), UTF-8 with BOM, empty cells for missing values and spreadsheet-formula
protection. It is generated in memory from the stored scan (kept 15 minutes); no file is written on the server.

**Storage and backup.** Watchlists, presets and alerts are local JSON files in `WORKSTATION_DATA_DIR` (atomic, locked,
`.bak` kept, never overwritten when unreadable, recoverable from the UI). On a host whose disk is reset on deploy,
restart or idle spin-down — such as the current Render **free** web service, which cannot attach a persistent disk — they
are lost with the disk. The app says so (Settings → *Workstation data & backup*, and a warning on Watchlists and Alerts)
and offers **Download backup / Restore backup** of exactly these stores (since Sprint 6 also the research notes, theses and snapshots). To make them durable without code
changes: move the Render service to a paid instance, attach a persistent disk (e.g. mounted at `/var/data`) and set
`WORKSTATION_DATA_DIR=/var/data` and `WORKSTATION_STORAGE_DURABLE=true`; this also moves the paper portfolio, trade log,
live-order ledger and AI spend counter there. Existing files in the working directory are copied on first use. `render.yaml` remains on the free plan (no persistent disk added; updated for `autoDeployTrigger: 'off'`, `WEBAPP_ADMIN_PASSWORD_HASH`, and `-c requirements-constraints-py311.txt`).

## Portfolio Intelligence

**Portfolio Intelligence** (`#/intelligence`, shortcut `g i`) analyses the paper portfolio without changing it: holdings
with exact cost basis and quote-based value, unrealised P&L and day change; allocation, top-3/top-5 weight, HHI and
transparent concentration warnings; the **hypothetical** risk of today's portfolio (today's weights on one year of
completed daily returns: volatility, downside deviation, Sharpe at a risk-free rate you choose, drawdown, correlations,
risk contribution per holding); comparison with a benchmark (NIFTY 50, S&P 500 and the other presets: cumulative
returns, beta, correlation, tracking error); and **actual** performance only when the paper trade log reproduces today's
holdings exactly (resets are not logged, so nothing is assumed across them). Totals are not shown when a holding has no
usable quote or holdings are in more than one currency; sector data is unavailable. Formulas, sources, windows and
limitations: [docs/SPRINT5_PORTFOLIO_INTELLIGENCE.md](docs/SPRINT5_PORTFOLIO_INTELLIGENCE.md). Descriptive only — not
investment advice.

## Research Workspace

The **Research Workspace** (`#/workspace`, shortcut `g t`) researches one instrument at a time. Provider data and your
own research are always labelled apart:

- **Provider data:** fundamentals from Yahoo, each with value, period, basis (trailing / fiscal year / quarter / as of /
  forward estimate), whether it is reported or computed (and the formula), and the source. Also rule-based technical
  context on completed daily bars, using the screener's definitions and showing each rule.
- **Your research:** notes (search, edit history, Markdown export); structured theses (stance, status, evidence with or
  without a source, risks, catalysts, assumptions, invalidation criteria, time horizon, optional confidence label) with
  field-level revision history; snapshots of provider data saved with their retrieval time.

There are also a research **history**, a comparison of 2–4 symbols that flags currency, period and basis mismatches,
and a Research column in Watchlists.

What it will not do:

- **Ratios across currencies:** ratios mixing a market price in one currency with statements in another are withheld
  rather than converted.
- **Scores and verdicts:** nothing is ranked or scored, and no thesis is judged right or wrong.
- **Durable storage on the free plan:** research notes are local files and are not durable on the Render free plan, so
  download a backup in Settings.

Details: [docs/SPRINT6_RESEARCH_INTELLIGENCE.md](docs/SPRINT6_RESEARCH_INTELLIGENCE.md).

## Deployment

**Vercel and Render.** `vercel.json` serves `public/demo/` and `/static` itself and forwards every other page to the Render server.

**Static demo.** `public/demo/` needs no server: Overview, Instrument Research, Forecast Lab, Model
Evaluation and Portfolio answer from recorded data. Every price is invented (Yahoo's may not be published), a banner says so on
every page, and nothing can be saved. After changing the page or an API answer, record it again:
`python scripts/export_demo.py`.

The demo is at <https://stock-prediction-python.vercel.app/demo>. The full app on the same address is behind a sign-in, cannot
make forecasts there (no TensorFlow on the free plan) and does not keep saved data; run it locally to use it.

[docs/DEPLOYMENT_AND_RECOVERY.md](docs/DEPLOYMENT_AND_RECOVERY.md) covers the required settings, the checks before and
after a deploy, rollback and restoring data. On the free Render plan every deploy erases the saved data, so back up and
run the restore drill first:

```bash
python scripts/restore_drill.py path/to/backup.json     # restores into a temporary folder and compares
python scripts/verify_deploy_parity.py --ref <commit>   # after a deploy: do both hosts serve this commit?
```

## API overview

Full request/response schemas and status codes: [`docs/API.md`](docs/API.md).

- Checks: `GET /api/health` (the process is running) and `GET /api/ready` (storage, saved data and sign-in work). Every
  answer carries an `X-Request-ID` that also appears in the server log.
- Legacy JSON API: `POST /api/predict`, `POST /api/signal`, `POST /api/backtest`.
- Workstation API (`/api/v2`): `meta`, `health`, `quote(s)`, `history`, `chart`, `chart/compare`,
  `chart/capabilities` (read-only), `watchlists` (CRUD), `screener/capabilities`, `screener/scan` (background job),
  `screener/result`, `screener/result.csv`, `screener/presets` (CRUD), `alerts` (CRUD, `evaluate` job, history),
  `workstation/storage`, `workstation/backup`, `workstation/restore`, `portfolio/analytics` (read-only), `news`, background `forecast` jobs
  (`/jobs/<id>`), calibrated `forecast/calibrated` and `backtest/calibrated`, `ai/*`, `portfolio`,
  `paper/order`, `paper/reset`, `risk`, `settings`, `auth/*`, `cosmic` (entertainment only, off by default).
- State-changing requests from a browser need the CSRF token (`X-CSRF-Token`); see `tests/test_csrf_contract.py`.
- **Paper orders only.** No HTTP JSON endpoint places live orders.

## Trading and live-order safety

### Execution modes

| Mode | Entry points | Broker | Confirmation |
|---|---|---|---|
| Paper (default) | `trade.py`, classic `/trade`, `/api/v2/paper/order` | `PaperBroker` (local JSON portfolio) | none needed |
| Live, CLI | `trade.py --mode live --broker upstox\|groww` | real Upstox / Groww order API | typed phrase `CONFIRM LIVE TRADE`, or `--auto-confirm` for reviewed automation |
| Live, web | classic `/trade` → `/trade/confirm` → `/trade/execute` | real Upstox / Groww order API | operator secret + single-use server-side confirmation + typed phrase |

A live order is reachable only when **all** of these hold: `ENABLE_LIVE_TRADING=true` in `.env`; live mode
and a live broker explicitly chosen; the daily cap, sizing and validation pass; the order is confirmed;
and (web only) `WEBAPP_LIVE_TRADING_TOKEN` is configured and entered. Debug mode and live trading cannot be
enabled together (the server refuses to start).

### Idempotency

Every live order has an **idempotency key** (16–128 characters of `A-Z a-z 0-9 _ -`):

- **Web:** the server generates the key when it issues the confirmation; the key is bound to that one confirmation.
- **CLI:** pass `--idempotency-key` for automation that may retry; otherwise each run gets a new random key.

The key is bound to a fingerprint of the order intent (mode, broker, ticker, side, quantity).
`trading/order_ledger.py` makes the admission decision and persists a `PENDING` reservation before the broker
is contacted. It decides in one critical section: a process lock plus an OS file lock, so a CLI run and the web
server on the same machine are serialised too.

| Situation | Result (no broker call unless stated) |
|---|---|
| New key, no conflicting order | Admitted; exactly one broker call |
| Same key, same intent, outcome recorded | Recorded outcome replayed (`replayed: true`) |
| Same key while still `PENDING` | Refused as in progress |
| Same key, different intent | Refused |
| Key older than `LIVE_IDEMPOTENCY_KEY_TTL_SECONDS` | Refused as expired |
| Malformed key | Refused before any broker contact |
| Different key, identical intent `PENDING` or `UNKNOWN` | Refused until it finishes or an operator resolves it |
| Different key, identical intent acknowledged within `DUPLICATE_ORDER_WINDOW_SECONDS` | Refused as a duplicate |
| Daily cap reached (counting in-flight and `UNKNOWN` orders) | Refused |

### Confirmation lifecycle (web)

`POST /trade` with the operator secret issues a confirmation that is:
- held **server-side**; the cookie only carries an opaque handle;
- bound to the browser session and to the exact prediction, ticker, side and broker shown on `/trade/confirm`;
- valid for `LIVE_CONFIRMATION_TTL_SECONDS` and for **one** submission.

Submitting claims the confirmation in a single atomic step. After that:
- a replayed or concurrent submission gets `409`, with the recorded outcome of the order;
- a wrong phrase cancels the confirmation;
- an expired, superseded, foreign-session or unknown confirmation gets `403`.

The order executed is always the confirmed one, even if a newer prediction has been run in the meantime.
Confirmations live in process memory, so a restart invalidates them (the user starts again).

### Order states and ambiguous broker responses

| State | Meaning | Reported as | Audit-log status |
|---|---|---|---|
| `ACKNOWLEDGED` | broker accepted it (OPEN/FILLED, usually with an order id) | executed | `OPEN` / `FILLED` |
| `REJECTED` | broker explicitly refused it (e.g. HTTP 4xx, failure body) | not executed | `REJECTED` |
| `NOT_SUBMITTED` | nothing reached the broker (e.g. connect timeout, unresolvable instrument) | not executed | `ERROR` |
| `UNKNOWN` | **may have been executed**: read timeout, connection reset, HTTP 408/5xx, lost or unparseable acknowledgement, unexpected exception | "OUTCOME UNKNOWN": never "not executed" | `UNKNOWN` (counts toward the daily cap) |

An `UNKNOWN` order is never retried automatically and blocks identical orders. A `PENDING` reservation older
than `LIVE_PENDING_STALE_SECONDS` (process interrupted mid-submission) is treated the same way.

### Reconciliation

Check the broker account, then record what it shows:

```bash
python -m trading.order_ledger unresolved
python -m trading.order_ledger show <key>
python -m trading.order_ledger resolve <key> ACKNOWLEDGED --broker-order-id <id> --note "found in order book"
python -m trading.order_ledger resolve <key> REJECTED --note "not in order book"
```

Only `UNKNOWN` orders can be resolved, and every transition is kept in the record's history. If saving an
outcome fails after the broker answered, the API still reports the broker's real answer (`ledger_warning`).
The record stays `PENDING` on disk, so it surfaces as unresolved: the safe direction. A corrupt or
unreadable ledger blocks all live orders and is never overwritten.

### Paper portfolio

`PaperBroker` writes are atomic (temp file + fsync + `os.replace`). Orders run check → fill → audit row
under one process-wide lock. An unreadable portfolio file is refused, never overwritten.

Every buy and sell pays `PAPER_TRANSACTION_COST_PCT` of its value (default 0.1%, the same as the backtest). The average
price leaves the cost out. In the trade log, `order_value` is the cash that moved, cost included. An order placed while the
market is closed still fills at the last price, and its message says so. Details:
`trading/brokers/paper_broker.py` and [docs/METHODOLOGY.md](docs/METHODOLOGY.md).

## Testing

No API keys, broker credentials or internet access are needed. Tests use synthetic data and mocks, keep
every state file in temporary directories, and the safety tests fail on any outbound network attempt
(`tests/offline_market.py`). `tests/conftest.py` additionally points the live-order ledger and the watchlist,
preset and alert files at temp paths for every pytest test.

```bash
python -m pytest tests -q                          # full pytest suite (~25 min; includes TensorFlow training)
python -m pytest tests/test_live_order_safety.py   # live-order idempotency / confirmation / ambiguity (mock brokers)
python -m pytest tests/test_paper_concurrency.py   # paper portfolio + audit log concurrency
python -m pytest tests/test_chart_analytics.py tests/test_chart_e2e.py   # chart data, indicators, API, browser
python -m pytest tests/test_screener_watchlists.py tests/test_screener_e2e.py   # watchlists, screener, API, browser
python -m pytest tests/test_alerts_presets_export.py tests/test_alerts_presets_e2e.py   # alerts, presets, CSV, backup
python -m pytest tests/test_portfolio_analytics.py tests/test_portfolio_intelligence_e2e.py   # portfolio intelligence
python -m pytest tests/test_v25_platform_hardening.py tests/test_v25_cosmic.py tests/test_v25_ui_e2e.py   # readiness, restore drill, astrology, dashboard
python webapp/test_app.py                          # classic web routes and live-trade gates (58 checks)
python tests/test_trading.py                       # script-style trading checks
python tests/test_brokers.py                       # Upstox/Groww request building, mocked
```

Browser tests (`tests/test_ux1_shell_e2e.py`, `tests/test_s3_e2e_workstation.py`, ...) use Playwright with a
locally installed Chrome/Edge and skip when unavailable (`STOCK_E2E=0` disables them).

## Security summary

- Secrets live only in `.env` / environment and are redacted from logs, errors and exports (`security.py`,
  `logging_utils.py`). Upstream error bodies are redacted and truncated before display.
- CSRF tokens on every state-changing browser request; exact-match CORS; `HttpOnly`, `SameSite=Lax` cookies;
  restrictive CSP and `no-store` caching; 256 KB request cap (8.0 MB route override on `/api/v2/workstation/restore`); no file-upload routes.
- Checkpoints are loaded without pickle and with Keras safe mode; names cannot escape the checkpoint directory.
- Live-trading gates as above; the operator secret is compared in constant time and never stored.
  More detail: [docs/METHODOLOGY.md#security](docs/METHODOLOGY.md#security).

## Known limitations

- **No exactly-once execution.** The broker order APIs used here accept no client idempotency key, so this
  program cannot stop a broker from executing an order whose response was lost. It guarantees that it will
  not submit the same intent again until a person has checked the broker.
- **Local state is not the broker's truth.** Orders placed elsewhere (broker app, another machine) are
  invisible to the ledger and the duplicate guard. Reconciliation is manual, and an operator's resolution is
  trusted as entered. Deleting `.live_order_ledger.json` removes that protection.
- **Single machine, single web worker.** Ledger locking covers threads and processes on one host only; paper
  portfolio locking is per process; web confirmations and background jobs are in process memory.
  The deployment runs `--workers 1`.
- The daily cap is shared by paper and live orders, but paper and live admissions are serialised by
  different locks.
- Live stop-loss / take-profit / daily-loss limits are not enforced (the paper broker is the only broker with
  local cost basis).
- The Groww status mapping (`NEW`/`ACKED`/... → `OPEN`, `EXECUTED`/`COMPLETED` → `FILLED`,
  `REJECTED`/`FAILED`/`CANCELLED` → `REJECTED`) and the Upstox HTTP classification are based on the
  documented API shapes and mock tests, not on live responses.
- **Chart data:** one provider (Yahoo via the unofficial yfinance library) for every timeframe. Intraday bars are
  delayed by an unguaranteed amount and are never presented as live; intraday availability per instrument is only
  known after a request; exchange holidays and early closes are not modelled (missing weekdays are reported, not
  explained); the timeframe look-back limits follow Yahoo's documented limits and were not re-verified live.
  Benchmark returns are price-index returns without dividends and without currency conversion.
- **Screener and watchlists:** the screener covers only its bounded universe (the curated lists are fixed in
  `screener.py`, not index replicas, and not rebalanced); daily timeframe only; values are historical daily bars, not
  live prices; no fundamental data. A cold scan of more than 30 uncached symbols is reported as partial until scanned
  again. A cancelled scan stops starting new symbols but downloads already in progress finish. Watchlists are
  single-user and stored on the server's local disk (lost on hosts with an ephemeral filesystem, not shared between
  servers). Symbol existence at the provider is not checked when adding; an unknown ticker shows "no data".
- **Research Workspace:** fundamentals come from Yahoo through yfinance (unofficial; can be stale, incomplete or
  restated; not checked against filings). There is no FX conversion: ratios are withheld when the trading and reporting
  currencies differ. Snapshots are not point-in-time reconstructions. Notes and theses are single-user local files
  (not durable on the Render free plan). See [docs/SPRINT6_RESEARCH_INTELLIGENCE.md](docs/SPRINT6_RESEARCH_INTELLIGENCE.md#12-known-limitations).
- **Portfolio Intelligence:** paper portfolio only; no currency conversion (mixed-currency portfolios get per-holding
  figures only); no sector data; actual performance only when the trade log reconciles with the current state; the risk
  figures are estimates from one year of history under today's weights; up to 30 holdings analysed.
- **Alerts and persistence:** alerts are evaluated only on request (page open or *Evaluate now*, or an external
  caller); nothing notifies you while the app is closed, and there is no e-mail/push delivery. Daily bars only. A run
  checks at most 10 missed bars per alert and at most 30 new downloads (the rest are reported and picked up next run).
  On the Render free plan the workstation files are lost on every deploy, restart or idle spin-down until a persistent
  disk (paid) or a backup restore is used. Storage is single-user and single-host.
- Market-data and AI providers have not been verified against live endpoints by this repository's tests
  (`scripts/verify_providers.py` checks them with your own credentials).
- The web app has one shared administrator login and one operator secret for live orders, not user accounts. Anyone who can
  reach a copy without sign-in can read your portfolio and notes, change them, and spend your AI budget. Sign-in is on
  by default only in production (`FLASK_ENV=production`, `RENDER`, or `VERCEL` set) and **off by default when you run it locally**. Do
  not expose a local copy beyond localhost unless `WEBAPP_AUTH_ENABLED=true` and `WEBAPP_ADMIN_PASSWORD_HASH` are set, or an
  authenticating reverse proxy is in front of it.

## Further documentation

- [`docs/API.md`](docs/API.md): JSON API contract.
- [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md), [`docs/DEPLOYMENT_AND_RECOVERY.md`](docs/DEPLOYMENT_AND_RECOVERY.md),
  [`docs/COSMIC_INSIGHTS.md`](docs/COSMIC_INSIGHTS.md): using the app, hosting it, and the astrology page's privacy notes.
- [`docs/METHODOLOGY.md`](docs/METHODOLOGY.md): validation, LSTM target, ensemble and backtest methodology,
  security details, design notes, and the V17–V20 release notices.
- `docs/V17_CHANGES.md` … `docs/V22_*`: per-version change logs and audits.

## Contributing & License

- **License:** No root `LICENSE` file is currently committed on `main`.
- **Contributing:** Run `pytest tests/test_csrf_contract.py tests/test_p0_security_and_lstm.py tests/test_v18_security.py tests/test_v20_security.py tests/test_v18_jobs.py tests/test_v19_routes.py tests/test_v19_session.py tests/test_hardening.py tests/test_v17_webapp.py` (or the full `pytest` suite) before opening a pull request.
