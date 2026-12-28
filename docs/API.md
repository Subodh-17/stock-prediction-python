# JSON API reference

Base URL when running locally: `http://127.0.0.1:5000`

Legacy `/api/*` `POST` endpoints accept JSON or form-encoded data; `/api/v2/*`
`POST`/`PUT`/`PATCH` endpoints require `Content-Type: application/json` (400
otherwise). Some `/api/v2/*` write endpoints (watchlists, screener presets,
alerts, research, restore, backtest) enforce explicit field allowlists and
reject unknown fields with `400 invalid_input`.

Responses are always JSON. No endpoint ever returns a Python traceback.

---

## Authentication

The prediction and backtest endpoints are unauthenticated in **local development**
(`WEBAPP_AUTH_ENABLED=false`) — they are read-only analysis over public market
data and carry the same trust model as the CLI (bind to `127.0.0.1`, single user).

In **production** (`FLASK_ENV=production`, `RENDER=true`, or `VERCEL=1`), authentication defaults
to **enabled** (`WEBAPP_AUTH_ENABLED=true`):
- Browser sessions authenticate via `POST /login` or `POST /api/v2/auth/login`
  against `WEBAPP_ADMIN_PASSWORD_HASH` (a Werkzeug `scrypt` or `pbkdf2` hash
  supplied via deployment secrets; validated on startup by `wsgi.py` and
  fail-closed with `503 misconfigured` if missing or malformed).
- Scripts/CLI callers can authenticate via `X-API-Key: <WEBAPP_API_KEY>` or
  `Authorization: Bearer <WEBAPP_API_KEY>`.
- All `/api/v2/*` routes except `/api/v2/auth/*`, `/api/health`, and `/api/ready`
  reject unauthenticated callers with `401 unauthorized`.

**No `/api/*` endpoint can place a live trade**, and `/api/v2` places
**paper** orders only (`/api/v2/paper/order`). Live trading is reachable only
through the HTML routes (`/trade`, `/trade/confirm`, `/trade/execute`) and
additionally requires `ENABLE_LIVE_TRADING=true` plus the
`WEBAPP_LIVE_TRADING_TOKEN` operator secret. Each live confirmation is held
server-side, bound to the confirmed order, expires after
`LIVE_CONFIRMATION_TTL_SECONDS`, and can be submitted once (a replay gets
`409` with the recorded outcome). See the README's "Trading and live-order
safety" section.

---

## `GET /api/health`

Liveness check. Takes no input and returns no configuration or secrets.

```json
{ "status": "ok", "service": "stock-prediction-ensemble", "commit": "<40-char lowercase hex git SHA or \"unknown\">" }
```

`200` always, if the process is up.

- `commit`: full 40-character lowercase hexadecimal Git SHA read from `RENDER_GIT_COMMIT` when valid (`[0-9a-f]{40}`); otherwise `"unknown"`.

It says nothing about storage or saved data. Use `/api/ready` for that.

---

## `GET /api/ready`

Readiness check. Public, takes no input, and gives a yes or no per check without paths or reasons.

```json
{ "status": "ready", "checks": { "storage_writable": true, "saved_data_readable": true, "sign_in_configured": true } }
```

`200` when every check is true, otherwise `503` with `"status": "not_ready"`. `saved_data_readable` is false when a saved file is damaged or
cannot be opened. A trade log that is too long for a JSON backup is still readable. Do not use it as the host's restart check:
a restart cannot repair a damaged file. Provider and worker status are in `GET /api/v2/health`.

---

## `POST /api/predict`

Runs the full pipeline and returns the prediction, metrics and signal.

| Field | Type | Required | Default | Validation |
|---|---|---|---|---|
| `ticker` | string | yes | — | non-empty, ≤20 chars, alphanumeric plus `.` and `-` |
| `period` | string | no | `PERIOD` | one of `1mo 3mo 6mo 1y 2y 5y 10y ytd max` |
| `epochs` | int | no | `LSTM_EPOCHS` | 1–500 |
| `source` | string | no | `DATA_SOURCE` | one of `auto yfinance upstox groww` |
| `skip_llm` | bool-ish | no | `false` | `1/true/on/yes` |
| `walk_forward` | bool-ish | no | `false` | as above |
| `dynamic_weights` | bool-ish | no | `false` | as above |
| `for_backtest` | bool-ish | no | `false` | as above |

Response (`200`):

```jsonc
{
  "ticker": "AAPL",
  "resolved_ticker": "AAPL",             // the listing the prices came from; "RELIANCE" gives "RELIANCE.NS". Also in /api/signal and /api/backtest
  "model": "Linear Regression + LSTM",   // the models with weight in final_ensemble
  "baseline": { "beats_naive": false, "verdict": "Does not beat naive: ...", "naive_rmse": 2.98, "model_rmse": 3.02,
                "n_obs": 99, "period": { "start": "...", "end": "..." } },
  "current_price": 227.51,
  "data_quality": { "ticker": "...", "n_rows": 320, "issues": [], "warnings": [], "is_valid": true },
  "linear_regression": {
    "next_day_prediction": 227.18,
    "metrics": { "rmse": 3.024, "mae": 2.4, "r2": 0.97, "mape": 1.02,
                 "accuracy_pct": 39.3, "directional_accuracy_pct": 39.3 }
  },
  "lstm":              { "next_day_prediction": 228.40, "metrics": { /* same shape */ } },
  "llm_panel":         null,        // or the blended panel summary
  "final_ensemble": {
    "final_predicted_price": 227.81,
    "current_price": 227.51,
    "predicted_pct_change": 0.13,
    "component_predictions": { "linear_regression": 227.18, "lstm": 228.40 },
    "weights_used": { "linear_regression": 0.44, "lstm": 0.56, "llm_panel": 0.0, "mode": "dynamic" },
    "excluded_components": []       // any model whose prediction was unusable
  },
  "confidence":   { "confidence_label": "Moderate", /* ... */ },
  "signal":       { "action": "HOLD", "predicted_pct_change": 0.13, /* ... */ },
  "walk_forward": { "linear_regression": null, "lstm": null },
  "run_metadata": { "random_seed": 42, "package_versions": { /* ... */ }, /* ... */ }
}
```

**Metric naming.** `directional_accuracy_pct` is the percentage of held-out
days whose predicted *direction* was correct. `accuracy_pct` is the same
number under its legacy key, kept for backward compatibility — new consumers
should read `directional_accuracy_pct`. It is **not** classification accuracy
and says nothing about price-forecast error (that is `rmse`/`mae`/`mape`).
All model metrics are computed on the **held-out test split**, never on
training data.

---

## `POST /api/signal`

Fast path: skips the LLM panel and walk-forward validation.

Accepts `ticker` (required), `period`, `epochs` — same validation as above.
Returns `ticker`, `baseline`, `model`, `signal`, `final_ensemble`, `confidence` (`baseline` and `model` as in `/api/predict`).

---

## `POST /api/backtest`

Runs the pipeline, then a **simulated** backtest over the held-out period.

| Field | Type | Required | Default | Validation |
|---|---|---|---|---|
| `ticker` | string | yes | — | as above |
| `period`, `epochs` | | no | | as above |
| `model` | string | no | `ensemble` | one of `lr lstm ensemble` |
| `weighting_mode` | string | no | `auto` | one of `auto fixed dynamic` |
| `dynamic_weights` | bool-ish | no | `false` | |

Returns the serialized `BacktestResult`: `total_return_pct`,
`buy_hold_return_pct`, `max_drawdown_pct`, `sharpe_ratio`, `sortino_ratio`,
`calmar_ratio`, `num_trades`, `win_rate_pct`, `profit_factor`,
`avg_trade_return_pct`, `total_transaction_costs`, `trades`, `equity_curve`,
`assumptions`, `weighting_mode`, and the exact thresholds/costs used.

Ratio fields are `null` rather than infinity when undefined (no losing
trades, no drawdown, no downside deviation).

**These are simulated results over a historical period under the assumptions
stated in `assumptions`. They are not evidence of profitability and not a
forecast.**

---

## Error schema

Every error under `/api/`, including 404, 405 and 413, has the same shape and an appropriate status code:

```json
{ "error": "invalid_period", "message": "'period' must be one of [...]." }
```

| Status | `error` | Meaning |
|---|---|---|
| `400` | `invalid_ticker`, `invalid_period`, `invalid_epochs`, `invalid_source`, `invalid_model`, `invalid_weighting_mode` | Input failed validation. Malformed JSON also returns `400`. |
| `413` | — | Request body exceeded `WEBAPP_MAX_CONTENT_LENGTH_BYTES`. |
| `422` | `insufficient_data` | Not enough history for a usable train/test split. |
| `422` | `all_models_failed` | No component model produced a usable prediction. |
| `422` | `backtest_error` | Not enough overlapping data, or `weighting_mode=dynamic` without walk-forward fold data. |
| `502` | `data_source_error` | Upstream market-data failure. Bodies are redacted and truncated. |
| `500` | `forecast_error`, `backtest_error` | The calibrated forecast or backtest failed inside the server. Before 2026-12-24 this was a `400`. |
| `500` | `internal_error` | Deliberately generic. Details go to the server log, never the response. |

Every response carries `X-Request-ID`. The server log has the same value, so send it with a bug report. A client may choose
the value: 1 to 64 letters, digits, `-` or `_`.

No error response contains an API key, a broker credential, an environment
variable, a filesystem path, or a stack trace.

---

## Determinism

With the same input data, configuration and `RANDOM_SEED`, `/api/predict` is
reproducible — measured bit-identical for LR, LSTM and the ensemble on CPU in
the tested environment. This is not a formal guarantee; see the README's
"Reproducibility" section for the exact limits.


---

# V17 workstation API (`/api/v2`)

JSON, same-origin. `GET` routes are read-only and never return secrets. Every `POST`, `PUT` and `DELETE` requires the header
`X-CSRF-Token` (fetch it from `GET /api/v2/meta`) and, if an `Origin` header is sent, it must match the host.
A `csrf_token` field in a JSON body is accepted as a fallback only when the body is at most 16 KB; a larger body without
the header gets `403 {"error":"csrf"}` and is not parsed.
Expensive routes are rate limited per IP (`WEBAPP_EXPENSIVE_RPM`, default 12/min) and return `429` + `Retry-After`.
Sign-in has the same limit, but a browser that has signed in before (signed `known_device` cookie, 180 days) is counted on its own.
Errors: `{"error": "<code>", "message": "<redacted, bounded text>"}`. No route can place a live order.

| Method | Path | Purpose |
|---|---|---|
| GET | `/meta` | API version, CSRF token, limits, and server `trading` capability flags (never routes live orders here) |
| GET | `/quote?symbol=&force=1` | One quote with provenance + freshness (see below) |
| GET | `/quotes?symbols=A,B` | Up to 12 quotes (cached, de-duplicated) |
| GET | `/history?symbol=&period=` | Adjusted daily OHLCV, data-quality report, indicators |
| GET | `/chart?symbol=&timeframe=&range=&sma=&ema=&bb=&rsi=&vma=` | Interactive-chart candles (1m–1W), indicators, price/volume summary, data quality (see [Interactive chart API](#interactive-chart-api-apiv2chart)) |
| GET | `/chart/compare?symbol=&benchmark=&timeframe=&range=` | Instrument vs benchmark, % change from the first common bar |
| GET | `/chart/capabilities` | Timeframes, allowed ranges, indicator limits, benchmark presets |
| GET, POST | `/watchlists` | List watchlists; create one `{name}` -> `201` (see [Watchlists and screener API](#watchlists-and-screener-api)) |
| GET, PUT, DELETE | `/watchlists/<id>` | One watchlist; rename `{name, revision}`; delete `?revision=` |
| POST | `/watchlists/<id>/default` | Make it the default list (shown on Market Overview) |
| POST, DELETE | `/watchlists/<id>/symbols`, `/watchlists/<id>/symbols/<symbol>` | Add `{symbol, revision?}` -> `201`; remove |
| POST | `/watchlists/recover` | Only when the stored file is unreadable: set it aside, restore backup or start fresh |
| GET | `/screener/capabilities` | Universes, filter bounds, defaults, request limits |
| POST | `/screener/scan` | `{universe, watchlist_id?, symbols?, filters, as_of?}` -> `202` + job (progress in `/jobs/<id>`) |
| GET | `/screener/result?key=` | Scan rows (the job's `result_key`; kept 15 minutes) |
| GET | `/screener/result.csv?key=` | The same rows as a CSV download (see [CSV export](#screener-csv-export)) |
| GET, POST | `/screener/presets` | List presets; create `{name, config}` -> `201` |
| GET, PUT, DELETE | `/screener/presets/<id>` | One preset; update `{name?, config?, revision?}`; delete `?revision=` |
| POST | `/screener/presets/<id>/duplicate`, `/screener/presets/recover` | Copy a preset `{name?}` -> `201`; recover an unreadable file |
| GET, POST | `/alerts` | List alerts + history + catalog (`?history=0-500`); create -> `201` (see [Alerts API](#alerts-api)) |
| GET, PUT, DELETE | `/alerts/<id>` | One alert; edit `{condition?, frequency?, note?, enabled?, expires_at?, revision?}`; delete |
| POST | `/alerts/<id>/rearm`, `/alerts/evaluate`, `/alerts/recover` | Re-arm a triggered once-alert; evaluate (`202` + job); recover |
| DELETE | `/alerts/history` | Clear the trigger history |
| GET | `/workstation/storage`, `/workstation/backup` | Storage durability and file states (plus `trading` status); download full v2 backup (`?scope=full\|v1\|trading`) |
| POST | `/workstation/restore` | `{backup, replace: true, delete_absent?: false}` -- restore v1 (`stores`) or v2 (`stores`, `paper_portfolio`, `trade_log`); returns `200` complete or `207` partial (`stores` restored while unsafe trading section is refused & unchanged); compact JSON bodies up to 8.0 MB |
| GET | `/research/capabilities` | Research limits, technical rules, storage durability |
| GET | `/research/fundamentals?symbol=&refresh=1`, `/research/technical?symbol=` | Read-only provider data (metric contract with period, basis, kind, formula, status) and rule-based technical context; rate limited when uncached |
| GET | `/research/summary?symbols=`, `/research/compare?symbols=` | Watchlist research status (store and cache only, no downloads); comparison of 2-4 symbols with mismatch flags, no ranking |
| GET, POST | `/research/notes`, `/research/theses` | List/search; create (`201`) |
| GET, PUT, DELETE | `/research/notes/<id>`, `/research/theses/<id>` | Read; edit `{…, revision}` (`409` if stale, `400` if missing); delete `?revision=` |
| GET | `/research/history?symbol=`, `/research/export.md?symbol=` | Research activity, thesis revisions and snapshots; Markdown download |
| POST, GET, DELETE | `/research/snapshots`, `/research/snapshots/<id>` | Server-built snapshot of current provider data; read; delete |
| POST | `/research/recover` | Recover an unreadable research file. Full reference: [SPRINT6_RESEARCH_INTELLIGENCE.md](SPRINT6_RESEARCH_INTELLIGENCE.md#7-api-apiv2) |
| GET | `/news?symbol=` | Headlines from `NEWS_FEEDS`, or `status: not_configured` |
| POST | `/forecast` | `{symbol, period, epochs, walk_forward}` -> `202` + job (background) |
| POST | `/forecast/calibrated` | `{symbol, period, target_type, conviction_threshold}` -> calibrated ensemble point/probabilistic forecast (`200`). `signal_label` is BUY or SELL only when the model beat the class base rates on its held-out days; `gate_reason` says why not (`no_held_out_skill`, `low_conviction`) |
| GET | `/jobs/<id>`, POST `/jobs/<id>/cancel` | Job status; cooperative cancel |
| GET | `/forecast/result?key=` | Forecast + evaluation payload |
| POST | `/backtest` | `{key, model, initial_capital, transaction_cost_pct, slippage_bps, buy/sell_threshold_pct, position_size_pct, execution, start, end}` |
| POST | `/backtest/calibrated` | `{symbol, period, target_type, conviction_threshold, initial_capital, cost_bps}` -> friction-aware calibrated backtest (`200`) |
| GET | `/ai/status` | Per-provider state (`verified` only after a real request succeeded) |
| POST | `/ai/test` | `{provider}` -- real connection test; lists models the key can use |
| POST | `/ai/research` | `{key, force}` -- validated, fact-grounded commentary |
| GET | `/portfolio`, `/risk`, `/risk/size` | Paper portfolio, exposure, position-size calculator |
| GET | `/portfolio/analytics?benchmark=&rf=` | Read-only Portfolio Intelligence (holdings, totals, allocation, hypothetical risk, benchmark, reconciled performance); see [docs/SPRINT5_PORTFOLIO_INTELLIGENCE.md](SPRINT5_PORTFOLIO_INTELLIGENCE.md#3-api) |
| GET | `/portfolio/backup`, `/portfolio/trade-log.csv` | Download paper portfolio + trade log v2 JSON backup, or export-only streaming CSV (`?raw=1` for byte-exact raw archival CSV; not auto-restorable) |
| POST | `/paper/order`, `/paper/reset` | Simulated order (needs `confirm:true` + usable quote); reset balance |
| GET | `/health`, `/settings` | Measured provider/cache/job health; non-secret settings |

## Quote object
`provider, symbol, exchange, currency, price, open, high, low, prev_close, volume, source_ts, retrieved_ts, timezone,
session, data_type, delay_seconds, freshness, age_seconds, is_stale, realtime_eligible, from_cache, cache_age_seconds,
quality_flags, selection_trail, downgraded_from, latency_ms, error`.

`freshness` is one of `live | delayed | end_of_day | stale | unverified | unavailable` (`historical` for bar series).
`live` requires a provider with a real-time entitlement **and** a source timestamp within `LIVE_MAX_AGE_SECONDS`.
`retrieved_ts` never implies freshness. `selection_trail` lists every provider tried; `downgraded_from` is set whenever a
lower-freshness fallback answered.


---

# V18 API changes

## Classic `/predict` and `/api/predict` are now background jobs (bounded wait)
The pipeline no longer runs inside the web request. The route submits a job and waits at most
`LEGACY_PREDICT_WAIT_SECONDS` (default 120.0 s in `config.py`):
* finished in time -> exactly the old behaviour (`/predict`: redirect to `/results`; `/api/predict`: `200` + JSON);
* otherwise -> **`202`**. `/predict` returns a page that polls `GET /api/v2/jobs/<id>` with a bounded schedule and then
  loads `GET /predict/claim/<id>`; `/api/predict` returns `{status:"running", job_id, status_url, result_url}`.
  Poll `GET /api/predict/result/<job_id>` (`202` while running, `200` + the usual JSON when done, or the original error
  status/code if it failed).
* Identical in-flight requests share one job. A failed or cancelled job never sets `result_id`, and it clears any previous
  one, so an older forecast is never shown as the result of a newer request.
* `GET /api/v2/jobs/<id>` -> `{id, kind, status: queued|running|done|failed|cancelled|timeout, stage, elapsed_seconds,
  timed_out?, error?, result_key?}`; a running job older than `JOB_TIMEOUT_SECONDS` is reported as `timeout`.
`/api/signal` and `/api/backtest` also dispatch through the background job runner (`_api_dispatch`, rate limited, read-only compute; they cannot place orders).

CSRF on the legacy compute API (`/api/predict`, `/api/signal`, `/api/backtest`): a caller with **no session cookie**
(curl, scripts) needs no token. A caller that holds a session (it fetched `/api/v2/meta`, logged in, or used the HTML
pages) must send `X-CSRF-Token` like any other `POST`, or it gets `403 {"error":"csrf"}`. A valid `X-API-Key` /
`Authorization: Bearer` key bypasses the token. A disallowed `Origin` is always refused.

## Prediction interval object (`forecast.interval`)
```
status: "ok" | "insufficient_evaluation_data"
level / nominal_coverage          the requested coverage (NOT an observed value)
low, high, q_return               the interval for the next, unobserved day
calibration {n, start, end}       the latest residuals used; all dated before the forecast target
evaluation  {observed_coverage, n_evaluated, n_covered, evaluation_period, mean_relative_width, assessment, window, ...}
                                  historical coverage of THE SAME PROCEDURE; evidence about the method, not a guarantee
```
`evaluation.interval_evaluation.series[]` lists every historical interval that was scored `{date, low, high, point, actual,
covered, q_return, n_calibration}` -- the interval shown for a past day *is* the interval that was evaluated.

## Other additions
* `GET /api/v2/health` -> `verification.records[]` (written only by `scripts/verify_providers.py`; empty = nothing verified).
* `GET /api/v2/ai/status` -> each provider has `state` in `missing_key | untested | verified | mock_verified | <error class>`
  and `transport` (`real` | `test double`). `verified` is impossible for a test double.
* Every `/api/v2` response is `Cache-Control: no-store`.


---

# V19 API changes
* `POST /api/signal` and `POST /api/backtest` are background jobs like `/api/predict`: same `async` opt-in (`"async": true` -> immediate
  `202`), bounded synchronous wait otherwise. Poll `GET /api/jobs/<job_id>/result` (`202` while running; `200` + the usual JSON when done;
  the original error status/code if it failed). `GET /api/predict/result/<id>` still works. Job ids are now 24 hex characters.
* `GET /api/v2/health` adds `performance` (measured latencies by operation; empty until something has run) and
  `market_data.history_failure_cache_hits`.
* `GET /api/v2/history` / the history layer: a failed fetch is remembered for `HISTORY_FAILURE_TTL_SECONDS` and re-raised without
  contacting the provider (the error says so).
* Symbols: Yahoo index symbols with a leading `^` are accepted (`^GSPC`, `^NSEI`, `^BSESN`, ...) with an explicit exchange for common ones.
* Evaluation payload adds `n_dropped_gap` and `max_gap_days`: targets whose base bar is more than 5 calendar days earlier are excluded.
* Classic results payload adds `dropped_open_session_bar` (a bar for a session still in progress is removed before modelling).
* `GET /api/v2/settings` adds `models.llm_weight_note` (why a requested LLM weight was ignored).


---

# V20 API changes
* **Evaluation payload** (`forecast.evaluation`): every non-naive model row adds `mase`, `rmse_improvement_ci95`, `rmse_improvement_ci99`
  (moving-block bootstrap, percent) and `directional_accuracy_ci95`; the payload adds `horizon` (`days: 1` and its definition),
  `mase_note` and `ci_note`. `conclusion` says *beats* only when the **99%** interval's lower bound is above 0; otherwise it says *does NOT
  beat* and whether the model is *WORSE* or merely *not distinguishable*. Metrics that cannot be computed are `null` with a reason in `unavailable`.
* **Backtest result** adds `exposure_pct` (share of simulated days holding a position at the close) and `turnover_x` (total traded value / initial
  capital). **Behaviour change:** each trade's `cost_basis` and `pnl` now include the entry fee, so `sum(pnl)` of closed trades equals the change in
  equity; `win_rate_pct`, `profit_factor` and `avg_trade_return_pct` are computed from those corrected values.
* **Tickers:** the classic `POST /predict` form now applies the same rule as the JSON API: 1-20 characters, ASCII letters/digits and `. - & =`,
  optionally starting with `^`. Anything else is `400`. (`&`, `=` and a leading `^` are newly accepted on the JSON API too.)
* **Data quality** (`history.data_quality`): new warnings for >= 5 consecutive days of identical OHLC (possible frozen feed), >= 5 consecutive
  zero-volume days on instruments that otherwise report volume, and a timezone-aware index; infinite values are now reported by name. Timezone-aware
  provider indexes are normalised to exchange-local dates.

---

# Calibrated Ensemble, Workstation Shell & Paper Persistence Updates
* `POST /api/v2/forecast/calibrated` and `POST /api/v2/backtest/calibrated`: evaluate and backtest `CalibratedEnsemblePipeline` across `target_type` in `{open_to_open, open_to_close, next_close_to_close, close_to_close}` (paired causally with `execution_mode`: `next_close` for `next_close_to_close`, `next_open` otherwise). Validates `conviction_threshold` (`[0, 1]`, finite), `initial_capital` (`> 0`, finite), and `cost_bps` (`>= 0`, finite); returns `equity_curve` as `[{date, equity}, ...]`, summary metrics, and `risk_warning`.
* `GET /api/v2/meta`: returns `trading` (`default_mode`, `live_orders_via_this_api`, `live_trading_enabled_in_env`) so the workstation UI reflects actual server capability flags rather than static text.
* `POST /api/v2/paper/order`, `POST /api/v2/paper/reset`, and `GET /api/v2/portfolio`: serialized within a single process via `paper_broker._STATE_LOCK` and atomic `os.replace` JSON persistence (`flush` + `fsync`). A malformed existing portfolio file raises `PaperStateError` and returns `500 {"error": "internal_error"}` without overwriting disk state (`POST /api/v2/paper/reset` atomically replaces it). Failed portfolio writes return `result.status == "ERROR"` without changing cash/holdings; if a fill commits to `.paper_portfolio.json` and the subsequent CSV audit write fails, HTTP `200` returns the true `FILLED` outcome with an `audit_log_warning` field. Cross-process locking (CLI + web server, or multiple Gunicorn workers) is not provided.

---

# Interactive chart API (`/api/v2/chart*`)

Read-only `GET` routes used by **Instrument Research**. They never trade, write state or return secrets; provider
error text is redacted, stripped of `key=value` credentials and local paths, and truncated. `/history` is unchanged
and still serves the Overview chart and the forecast pages.

## `GET /api/v2/chart/capabilities`

`provider` (`yahoo`), `provider_note`, `timeframes[]` (`id, label, intraday, seconds, ranges, default_range`),
`default_timeframe` (`1d`), `indicators` (parameter limits, see below), `benchmarks[]` (`symbol, label`), `max_bars`.

| `timeframe` | Provider interval | Allowed `range` values | Default | Server cache |
|---|---|---|---|---|
| `1m` | `1m` | `1d`, `5d` | `1d` | 60 s |
| `5m` | `5m` | `1d`, `5d`, `1mo` | `5d` | 60 s |
| `15m` | `15m` | `5d`, `1mo` | `5d` | 120 s |
| `30m` | `30m` | `5d`, `1mo` | `1mo` | 120 s |
| `1h` | `60m` | `1mo`, `3mo`, `6mo`, `1y` | `3mo` | 300 s |
| `1d` | `1d` | `1mo` … `10y` | `1y` | `HISTORY_TTL_SECONDS` (900 s) |
| `1w` | `1wk` | `1y`, `2y`, `5y`, `10y`, `max` | `5y` | `HISTORY_TTL_SECONDS` |

The ranges stay inside Yahoo's documented intraday look-back limits (1-minute ≈ 7 days per request; 5–30 minutes ≈ 60
days; hourly ≈ 730 days). These limits were not re-verified against the live provider by the test suite. Whether a
given instrument has intraday data is only known once the provider answers; a timeframe that returns nothing is
reported as `status: "no_data"` and the UI disables it for that instrument until Refresh.

## `GET /api/v2/chart`

| Parameter | Format | Limits |
|---|---|---|
| `symbol` | as for `/quote` (`AAPL`, `NSE:TCS`, `VOD.L`, `^NSEI`) | required |
| `timeframe` | see table above | default `1d` |
| `range` | must be allowed for the timeframe | default per timeframe |
| `sma`, `ema` | comma-separated periods, e.g. `20,50` | 2–400, at most 3 each, no duplicates |
| `bb` | `period,multiplier`, e.g. `20,2` | period 5–200, multiplier 0.5–4 |
| `rsi` | period | 2–100 |
| `vma` | period (volume moving average) | 2–200 |

More than 12 query parameters or a query string longer than 600 characters is refused. Invalid input → `400
invalid_input` **before** any provider call; provider failure or timeout → `502 data_unavailable`; provider rate limit →
`429 rate_limited`. Recent failures are negatively cached for `HISTORY_FAILURE_TTL_SECONDS`; concurrent identical
requests share one upstream call.

Response (`status: "ok"`):

* `instrument`, `provider`, `timeframe`, `timeframe_label`, `range`, `interval_seconds`, `intraday`, `timezone`, `adjusted`,
  `adjustment_note`, `retrieved_ts`, `from_cache`, `cache_age_seconds`, `session`, `max_bars`, `truncated`.
* `freshness`: `historical` for daily/weekly bars; `unverified` for intraday bars (Yahoo's intraday delay is not
  guaranteed, so it is never called live). `freshness_note`; `last_bar_age_seconds` (intraday only).
* `last_bar_partial`: the newest bar's period has not ended (its values will change).
* `bars[]`: `{t, ts, o, h, l, c, v}`. `t` is exchange-local (`YYYY-MM-DD`, or `YYYY-MM-DDTHH:MM` intraday); `ts` is the
  bar start in Unix seconds (UTC); `v` is `null` when the provider gave no usable volume. Ascending, unique by time.
  At most `max_bars` (5000) newest bars; indicators are computed on the full series before slicing.
* `indicators[]`: `{id, type, params, pane (price|volume|rsi), status (ok|insufficient_data), bars_needed,
  bars_available, first_valid_index, lines}`. `lines` is `{value: [...]}` or, for Bollinger,
  `{upper, middle, lower}`, aligned with `bars`; warm-up points are `null`.
* `summary`: `last_close`, `last_bar_time`, `last_bar_partial`, `prev_close` + `prev_close_label`, `change`,
  `change_pct`, `session_label`, `session_open/high/low/volume`, `range_high/low` (+ `_time`), `range_return_pct`,
  `avg_volume_20` (only with 20 bars of reported volume), `volume_reported`, `bars`, `first_bar_time`.
* `quality`: `input_rows`, `output_rows`, `unsorted_input`, `volume_missing`, `dropped` (`missing_columns`,
  `non_finite`, `non_positive`, `ohlc_inconsistent`, `duplicate_timestamp`, `invalid_time`) and `gaps` (counts only).

`status: "no_data"` (HTTP 200) means the provider returned no bars, or none survived the checks; `bars` is empty and
nothing is substituted.

## `GET /api/v2/chart/compare`

Same `symbol`/`timeframe`/`range` rules plus `benchmark` (required; any valid symbol, presets: `^NSEI` NIFTY 50,
`^BSESN` SENSEX, `^NSEBANK` NIFTY Bank, `^GSPC` S&P 500, `^IXIC` NASDAQ Composite; must differ from the instrument).
Response: `instrument`, `benchmark` (+`label`), `status` (`ok | insufficient_overlap | no_data`), `method`,
`base_time`, `end_time`, `common_points`, `excluded` (`instrument_only`, `benchmark_only`), `instrument_return_pct`,
`benchmark_return_pct`, `relative_pct_points`, `points[]` (`t, instrument_pct, benchmark_pct`), `warnings[]`.
A benchmark failure returns its own error and never affects `/chart`.

# Watchlists and screener API

Sprint 3. Code: `watchlists.py`, `screener.py`, routes in `webapp/api_v2.py`. Tests: `tests/test_screener_watchlists.py`,
`tests/test_screener_e2e.py`. Neither area can place, modify or read orders, portfolios or broker state.

## Watchlists (`/api/v2/watchlists*`)

Stored on the server in one local JSON file (`WATCHLIST_PATH`, default `.watchlists.json`); single-user. Writes need the
CSRF header, are rate limited separately (120 per minute per IP, `429` + `Retry-After`), enforce body ≤ 16 KB with
strict JSON/unknown-field validation (`400 invalid_input`), and are atomic. Reads never create the file.

Watchlist object: `id` (`wl_…`), `name`, `symbols[]` (canonical: `NSE:TCS`, `BSE:TCS`, otherwise the Yahoo symbol such
as `AAPL`, `VOD.L`, `^GSPC`), `count`, `revision`, `is_default`, `created_at`, `updated_at`.
`GET /watchlists` returns `{watchlists[], default_id, revision, limits{max_watchlists, max_symbols, name_max_length,
symbol_max_length}, storage}`. A fresh install has one list, `Default` (`wl_default`).

| Request | Success | Errors |
|---|---|---|
| `POST /watchlists {name}` | `201` watchlist | `400 invalid_name` (empty, > 40 chars, control or unusual characters), `400 limit_reached` (20 lists), `409 duplicate_name` (case-insensitive) |
| `PUT /watchlists/<id> {name, revision?}` | `200` watchlist | `404 not_found`, `409 duplicate_name`, `409 stale_revision` |
| `DELETE /watchlists/<id>?revision=` | `200 {deleted, default_id}` | `404`, `409 stale_revision`, `409 last_watchlist` (the last list cannot be deleted). Deleting the default makes the oldest remaining list the default |
| `POST /watchlists/<id>/default` | `200` watchlist | `404` |
| `POST /watchlists/<id>/symbols {symbol, revision?}` | `201` watchlist + `added` | `400 invalid_symbol` (syntax, unsupported exchange prefix, > 24 chars), `400 limit_reached` (50 symbols), `404`, `409 duplicate_symbol`, `409 stale_revision` |
| `DELETE /watchlists/<id>/symbols/<symbol>?revision=` | `200` watchlist + `removed` | `404 symbol_not_found`, `409 stale_revision` |
| `POST /watchlists/recover` | `200` listing + `recovered_from` (`backup` or `fresh`) + `preserved_as` (file name only) | `409 nothing_to_recover` when the file is readable |

`revision` is optional; when sent and not current, the change is refused (`409 stale_revision`) rather than
overwriting an edit made elsewhere. Any request while the stored file is unreadable returns `503 state_unreadable`; the
file is left untouched until `recover`. A failed write returns `500 storage_error` and changes nothing. Messages never
include file paths.

## Screener (`/api/v2/screener*`)

`GET /screener/capabilities`: `provider`, `timeframe` (`1d`), `lookback` (`1y`), `bar_basis`, `freshness`
(`historical`), `universes[]` (`id`, `label`, `description`, `size`, `symbols` for fixed universes), `bounds`,
`cross_conditions`, `bollinger_positions`, `defaults`, `limits` (`max_symbols`, `max_fetches_per_scan`, `concurrency`,
`deadline_seconds`).

`POST /screener/scan` (CSRF; rate limited per IP with `WEBAPP_EXPENSIVE_RPM`; body ≤ 16 KB; unknown fields rejected):

```json
{"universe": "us_large_caps | nse_large_caps | indices_etfs | configured | watchlist | custom",
 "watchlist_id": "wl_…",                       // universe = watchlist
 "symbols": ["AAPL", "NSE:TCS"],               // universe = custom, at most SCREENER_MAX_SYMBOLS (50)
 "as_of": "2026-05-29",                        // optional; within the last year, not in the future
 "filters": {
   "price_min": 10, "price_max": 500, "change_pct_min": -2, "change_pct_max": 5, "change_min": -3, "change_max": 3,
   "volume_min": 100000,
   "price_vs_sma": {"period": 50, "side": "above | below"},
   "sma_cross": {"fast": 50, "slow": 200, "condition": "above | below | crossed_up | crossed_down", "within": 5},
   "ema_cross": {"fast": 12, "slow": 26, "condition": "...", "within": 5},
   "rsi": {"period": 14, "min": 30, "max": 70, "zone": "oversold | overbought", "oversold": 30, "overbought": 70},
   "rvol": {"period": 20, "min": 2, "max": 10},
   "bollinger": {"period": 20, "k": 2, "position": "above_upper | below_lower | inside", "pctb_min": 0, "pctb_max": 1,
                 "squeeze": true, "squeeze_lookback": 120}}}
```

Bounds: periods 2–200 (RSI 2–100, relative-volume 5–100, Bollinger 5–100), `within` 1–20, `k` 0.5–4, RSI values
0–100, `%B` −10–10, squeeze look-back 20–200, price 0–10⁷, change % −100–1000. Fast must be shorter than slow; a
minimum above its maximum is rejected; booleans are not accepted as numbers. Errors: `400 invalid_input` (no provider
request is made), `404 not_found` (unknown watchlist), `403 csrf`, `429 rate_limited`.

Success: `202` with the job (`id`, `kind: "screener"`, `status`, `progress {total, done, provider_requests,
cache_hits}`, `universe_size`). Identical scans submitted while one is running share that job. Poll
`GET /jobs/<id>` (status `queued | running | done | cancelled | failed`); `POST /jobs/<id>/cancel` stops new symbols
from starting (downloads already in flight finish) and keeps the rows evaluated so far. When finished,
`GET /screener/result?key=<result_key>` returns:

`status` (`complete | partial | cancelled`), `scan_ts`, `timeframe`, `lookback`, `bar_basis`, `as_of`,
`universe {id, label, size}`, `filters` (normalised), `counts` (`match, no_match, insufficient_data, no_data,
provider_error, rate_limited, invalid_symbol, skipped, evaluated, total`), `evaluated_bars[]`, `provider_requests`,
`cache_hits`, `duration_ms`, `freshness` (`historical`), `provider`, `notes[]`, `limits`, and `rows[]` in universe
order: `symbol`, `exchange`, `currency`, `timezone`, `status`, `reason` (sanitised), `evaluated_bar`,
`partial_bar_excluded`, `from_cache`, `cache_age_seconds`, `bars_available`, `dropped_bars`, `retrieved_ts` (when the daily bars were fetched from the provider, UTC), `metrics` (`close,
prev_close, change, change_pct, volume, avg_volume, rvol, rvol_period, rsi, rsi_period, sma_50, sma_200, trend,
volatility_20d, bb_upper, bb_middle, bb_lower, pctb, bandwidth`, plus the SMA/EMA values a filter used; `null` when
not computable) and `checks[]` (`id, label, pass: true | false | null`). Unknown or expired key: `404`.

# Sprint 4: presets, CSV export, alerts, storage

Code: `screener_presets.py`, `screener.py` (`to_csv`), `alerts.py`, `json_store.py`, `workstation_backup.py`; routes in
`webapp/api_v2.py`. Tests: `tests/test_alerts_presets_export.py`, `tests/test_alerts_presets_e2e.py`. All store errors use
the watchlist error schema and codes (`invalid_input`, `invalid_name`, `invalid_config`, `invalid_condition`,
`limit_reached`, `duplicate_name`, `duplicate_alert`, `stale_revision`, `not_found`, `state_unreadable` 503,
`storage_error` 500, `nothing_to_recover` 409). Writes need the CSRF header and are rate limited per store (120/min/IP).
None of these routes can place, change or read orders, portfolios or broker state.

## Screener presets

Preset: `id` (`ps_…`), `name` (1–60 chars, unique case-insensitively), `revision`, `created_at`, `updated_at`, `config`,
`valid`, `problem`. `config` = `{universe, watchlist_id?, symbols?, filters, sort?}` with the same rules as
`POST /screener/scan` (`as_of` is not stored) plus `sort: {key, desc}`, `key` one of `symbol, status, close, chg, vol, rvol,
rsi, sma, trend, vola, bar`. At most 4096 bytes of config and 50 presets. Saved configs are normalised; on every read each
preset is re-validated and an invalid one is returned with `valid: false` and `problem`.

## Screener CSV export

`GET /screener/result.csv?key=<result_key>` -> `200 text/csv; charset=utf-8`, `Content-Disposition: attachment;
filename="screener_<universe>_<YYYY-MM-DD>.csv"`, UTF-8 with BOM, CRLF line ends, one header row then one row per symbol
in universe order (at most 50). `404` for an unknown or expired key (results are kept 15 minutes). Columns, in order:

`symbol, exchange, currency, status, evaluated_bar, close, prev_close, change, change_pct, volume, avg_volume, rvol,
rvol_period, rsi, rsi_period, sma_50, sma_200, other_moving_averages, trend, volatility_20d, bb_lower, bb_middle, bb_upper,
bb_period, bb_k, pctb, bandwidth, checks_passed, checks_total, filter_results, reason, partial_bar_excluded, from_cache,
data_retrieved_utc, freshness, timeframe, as_of, scan_ts_utc, universe`

Missing values are empty cells. `other_moving_averages` lists any extra SMA/EMA values a filter used (`ema_12=…; ema_26=…`);
`filter_results` lists `label: pass|fail|unknown`. Text cells that start with `= + - @ | %`, a tab or CR are prefixed with
`'` so spreadsheets do not run them as formulas; line breaks inside text become spaces. There is no company-name column
(the provider does not supply names reliably). Nothing is written to disk.

## Alerts API

Alert object: `id` (`al_…`), `symbol` (canonical), `condition`, `description`, `kind` (`level` | `event`), `frequency`
(`once` | `repeat`), `note` (≤ 200 chars), `enabled`, `expires_at` (date or null), `status` (`active | triggered | paused |
expired | invalid | insufficient_data`), `problem`, `created_at`, `updated_at`, `revision`, `fired`, `last_evaluated_at`
(UTC), `last_data_bar` (exchange-local date of the completed bar last checked), `last_result` (`ok | insufficient_data |
no_data | provider_error | rate_limited | invalid_symbol`), `last_reason`, `last_values`, `last_triggered_at`,
`last_triggered_bar`, `trigger_count`, `exchange`, `timezone`.

Conditions (`condition.type` and parameters; bounds as for the screener):

| type | parameters |
|---|---|
| `price_above`, `price_below`, `price_cross_above`, `price_cross_below` | `threshold` (> 0) |
| `rsi_above`, `rsi_below` | `period` 2–100, `threshold` 0–100 |
| `sma_cross`, `ema_cross` | `fast` < `slow` (2–200), `direction` `up` \| `down` |
| `price_cross_sma`, `price_cross_ema` | `period` 2–200, `direction` `up` \| `down` |
| `bb_breakout` | `period` 5–100, `k` 0.5–4, `side` `upper` \| `lower` |
| `volume_vs_avg` | `period` 5–100, `multiple` 0.1–100 |

`POST /alerts {symbol, condition, frequency?, note?, expires_at?, enabled?}` -> `201`; `409 duplicate_alert` for the same
symbol and condition; at most 100 alerts and 10 per symbol; `expires_at` today … one year ahead. `PUT` changes any of
`condition, frequency, note, enabled, expires_at` (the symbol cannot change); a new condition resets the evaluation state.
`DELETE /alerts/<id>` keeps the alert's past triggers in the history.

`POST /alerts/evaluate {ids?}` -> `202` + job (`kind: "alerts"`, progress `{total, done, provider_requests, cache_hits,
alerts}`), on the screener worker. Identical in-flight requests share one job. A full run requested less than
`ALERTS_MIN_EVAL_INTERVAL_SECONDS` (60) after the previous full run finished -> `409 evaluated_recently`. Also rate
limited with `WEBAPP_EXPENSIVE_RPM`. Cancel with `POST /jobs/<id>/cancel`. The summary is stored as `last_run` (`at,
status, scope, alerts, symbols, provider_requests, cache_hits, duration_ms, triggered, evaluated, insufficient_data,
skipped, errors, changed_meanwhile`). History entries: `alert_id, symbol, description, bar, triggered_at, values,
timezone` (latest `ALERTS_HISTORY_MAX` = 500 kept).

## Storage and backup

`GET /workstation/storage` -> `{durability: {durable: true|false|null, kind, note}, stores: {watchlists,
screener_presets, alerts, research: {exists, readable, bytes?, error?}}, trading: {paper_portfolio, trade_log:
{exists, readable, bytes?, positions?|rows?, has_quarantined_data?, error?}}}` (no paths).
`GET /workstation/backup` (default `?scope=full`, optional `?scope=v1` or `?scope=trading` / `GET /portfolio/backup`) ->
JSON attachment `{format: "quant-workstation-backup", version: 2, exported_at, contents, stores, paper_portfolio, trade_log}`.
Export & large-log contract:
- **JSON backup / automated restore:** supports workstation stores, paper portfolio, and validated trade logs up to
  `10,000` rows / `3.0 MB` raw CSV / `2.0 MB` `quarantine_raw_b64` (`quarantine_sha256`, written to isolated `.quarantine-<UTC>.csv`
  without entering the canonical log) / `8.0 MB` compact restore body (UI reads indented files up to `16.0 MB`). Trading files
  exceeding JSON limits degrade to `{exists: true, readable: false, error}` with `warnings` + `X-Backup-Warning` so workstation
  stores remain downloadable.
- **Streaming CSV export (export-only):** `GET /portfolio/trade-log.csv` streams up to `50.0 MB` with **no row cap** (formula-safe
  reporting CSV by default, or `?raw=1` for byte-exact raw forensic CSV). **Automated raw CSV re-import/restore is NOT supported:**
  `POST /workstation/restore` accepts JSON backups only, and restoring logs exceeding JSON limits (`> 10,000` rows or `> 3.0 MB` CSV)
  requires a separately validated manual administrative process.
- **Restore boundaries & partial recovery (`POST /workstation/restore`):** v1 (`stores` only) and v2 (`stores`, `paper_portfolio`,
  `trade_log`) validate schemas strictly (`400 invalid_backup`, `replace: true` required). Workstation stores and the trading section
  commit in separate phase-locked transactions: if existing disk logs are unreadable (`state_unreadable`), exceed the `10.0 MB`
  bounded streaming merge limit (`too_large` ? sized for Render's 512 MB container budget to avoid OOM restarts), introduce a
  reconciliation conflict (`reconciliation_conflict`), or fail required `.bak`/archive recovery-copy verification before replacement
  (`storage_error`), the trading section fails closed leaving existing trading files byte-identical while valid workstation stores
  still restore (`207` `status: "partial", partial: true, preserved_unchanged: true`, explicit `succeeded`/`failed`/`warnings`; or
  `status: "partial_rollback_failed", preserved_unchanged: false` if main-file rollback also fails ? in which case verified
  `.bak` and archive recovery copies remain retained and un-reverted ? or `409`/`413`/`503`/`500` on trading-only backups).
  Portfolio-only restores (missing/`readable: false`/`exists: false` `trade_log`) also reconcile against the retained disk log's
  paper fills (`<= 10.0 MB`, else `not_assessed`). Inherited source/pre-existing mismatches restore with explicit `warnings`;
  introduced conflicts fail closed. Retains deduplicated
  `.bak-<UTC>` archives (earliest origin copy + newest 4; post-commit pruning only), atomically promotes `cp1252` logs to UTF-8 BOM on
  Windows Unicode append/restore, and rolls back on errors or `BaseException`.
Excluded from backups: quotes/market data, broker credentials/tokens, AI keys, `.live_order_ledger.json`, server `.env`, and file paths.


# Cosmic Market Insights API (`/api/v2/cosmic*`)

Off by default: every route here answers `404 not_found` unless the server has `COSMIC_ENABLED=true`.
`GET /meta` reports the setting as `features.cosmic_enabled`.

Entertainment only: see [COSMIC_INSIGHTS.md](COSMIC_INSIGHTS.md). Nothing here affects a forecast, risk figure or order.
Every answer includes `disclaimer` and `generated_at`. Sign-in and CSRF rules are the same as for the rest of `/api/v2`, with
a limit of 120 requests a minute.

| Route | Answer |
|---|---|
| `GET /cosmic` | Today's `positions`, `moon_phase`, `aspects`, `mood`, `signs` and `week`, plus `methodology` |
| `GET /cosmic/watchlist` | A symbolic theme for up to 12 symbols of the default watchlist. Uses cached sector names only |
| `GET /cosmic/profile` | `profile` and `personal`, both `null` when nothing is saved |
| `PUT /cosmic/profile` | Body `{"profile": {...}, "consent": true}`. Without consent: `400 consent_required` |
| `DELETE /cosmic/profile` | Deletes the profile. Works even if the file is damaged. Answers `deleted: true` or `false` |

Profile fields: `birth_date` (`YYYY-MM-DD`, required), `birth_time` (`HH:MM`), `timezone` (such as `Asia/Kolkata`),
`birthplace`, and `latitude` with `longitude`. Validation errors name the field and never repeat the value.
