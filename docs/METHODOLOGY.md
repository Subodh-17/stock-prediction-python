# Methodology, design notes and release history

Detailed reference material moved verbatim from the README (2026-11-26) so the README can stay a concise
entry point. Nothing here was rewritten except where marked **[superseded]**. Where this file and the code
disagree, the code (and the README) win.

Contents: Data sources · Validation · LSTM target · Confidence · Checkpointing · Ensemble · Date alignment ·
Model failure · Backtest weighting · Backtesting · Logging · Numerical robustness · Security · Reproducibility ·
Scilab · Design notes · Interactive chart (candles, indicators, benchmark) · Watchlists and market screener ·
Watchlist alerts, presets, CSV export and storage · Portfolio Intelligence · Research Workspace · Release notices (V17–V20).

## Data sources -- covering "all types of stocks"

`--source auto` (the default) tries sources in this order:

1. **yfinance** -- no setup needed. Covers:
   - **US exchanges** -- no suffix (`AAPL`, `MSFT`, `TSLA`)
   - **India** -- `.NS` (NSE) or `.BO` (BSE), e.g. `RELIANCE.NS`, `TCS.BO`
   - **Most other major world exchanges**, via their own suffix:

     | Exchange | Suffix | Example |
     |---|---|---|
     | London (LSE) | `.L` | `VOD.L` |
     | Tokyo (TSE) | `.T` | `7203.T` |
     | Hong Kong (HKEX) | `.HK` | `0700.HK` |
     | Shanghai / Shenzhen | `.SS` / `.SZ` | `600519.SS` |
     | Toronto (TSX) | `.TO` | `SHOP.TO` |
     | Australia (ASX) | `.AX` | `BHP.AX` |
     | Germany (Xetra) | `.DE` | `SAP.DE` |
     | Paris (Euronext) | `.PA` | `MC.PA` |
     | Singapore (SGX) | `.SI` | `D05.SI` |
     | South Korea (KRX) | `.KS` / `.KQ` | `005930.KS` |
     | Brazil (B3) | `.SA` | `PETR4.SA` |

     (Not exhaustive -- yfinance/Yahoo Finance's own ticker lookup is the
     authoritative source if a suffix isn't listed here.)

2. **Upstox** -- if yfinance comes up empty or rate-limited for an Indian
   ticker, and you've set `UPSTOX_CLIENT_ID` / `_SECRET` / `_REDIRECT_URI`
   in `.env` (from your app at https://account.upstox.com/developer/apps).
   First run each day, it prints a login URL, you log in in a browser, and
   paste the code back -- that's Upstox's actual security model (tied to a
   real trading account), not something a script can skip. The token is
   cached and reused for the rest of the day.
3. **Groww** -- same purpose as Upstox, if you've set `GROWW_ACCESS_TOKEN`
   (simplest, regenerate daily from https://groww.in/user/profile/trading-apis)
   or `GROWW_API_KEY` / `_SECRET` (more automatable, from
   https://groww.in/trade-api/api-keys) in `.env`.

**Upstox and Groww are only ever tried for plausibly-Indian tickers.** A
ticker with a suffix that clearly targets a different exchange (e.g.
`VOD.L`) will never be sent to them, even if both are fully configured --
neither broker covers those markets, so trying would just waste a request.
A bare symbol with no suffix (`RELIANCE`) is treated as ambiguous. If Yahoo
answers that it does not know the symbol, it is retried with `.NS` then `.BO`
appended before falling through to Upstox/Groww, so most Indian-stock bare
symbols resolve without needing any broker credentials at all. The listing
used is reported as `resolved_ticker`, and a forecast made from another
listing than the one entered is never traded.

**A rate limit or an outage never changes the listing.** `INFY` (New York) and
`INFY.NS` (Mumbai) have different prices and currencies, so if Yahoo cannot be
asked, a bare symbol gives an error instead of an Indian price.

**Reliability.** yfinance requests retry transient failures (rate limits,
timeouts, connection resets) up to `DATA_FETCH_MAX_RETRIES` times (default
3) with exponential backoff, and use an explicit
`DATA_FETCH_TIMEOUT_SECONDS` request timeout (default 15s) so a hung
connection can't block a run indefinitely. A genuinely empty result (bad or
delisted ticker) is *not* retried -- that's a real answer, not a transient
glitch, and retrying it would just waste time before producing the same
correct error.

You can also force one source explicitly:
```bash
python main.py --ticker RELIANCE --source upstox
python main.py --ticker TCS --source groww
python main.py --ticker AAPL --source yfinance
```

Most users never need to touch Upstox or Groww at all -- they exist purely
as fallback coverage for Indian stocks that yfinance handles imperfectly.


## Validation methodology

Every run evaluates both models on a single chronological train/test split
(never shuffled -- shuffling would leak future prices into training). This
is fast, but it's one snapshot of one held-out period, which can be lucky or
unlucky.

`--walk-forward` additionally runs **expanding-window walk-forward
validation** (`validation.py`): the model is retrained across several
sequential folds, each time training on everything up to that point and
validating on the next chronological chunk -- never shuffled, never using
future data to evaluate the past. This gives a distribution of RMSE / MAE /
R² / directional accuracy across folds rather than a single number, which is
a more honest picture of how the model would have performed if you'd
actually been retraining and using it over time. It costs extra runtime
(the LSTM gets retrained several more times, with fewer epochs than the main
model by default to keep this practical -- see `validation.py`'s docstring
for the exact tradeoff).

## LSTM: price vs. return target, and a "next day" prediction bug

Two real issues were found and fixed while reviewing the LSTM:

**1. Predicting price vs. predicting return.** The LSTM originally predicted
the next day's raw (MinMax-scaled) closing price. Because the scaler is
(correctly, to stay leakage-safe) fit only on the training period's price
range, a stock that trended since training leaves test-period prices scaled
outside `[0, 1]` -- and the LSTM's saturating internal gates handle that
extrapolation poorly. An actual empirical comparison (not a guess) across 4
synthetic market regimes (uptrend/low-vol, uptrend/high-vol, downtrend,
choppy) x 3 seeds each (12 runs total) found predicting the next day's
**return** (% change) instead beat predicting raw price on RMSE in **12/12**
runs and on R² in **12/12** runs (mean R² 0.93 vs. -1.21 across the 12
runs), and never produced a negative R² (price-mode did, twice). Returns are
more stationary than a price level, so they don't hit the same
scaled-out-of-range problem. `LSTM_PREDICTION_TARGET=return` is now the
default (`LSTM_PREDICTION_TARGET=price` remains fully supported). Honest
caveat: this did **not** meaningfully change directional accuracy in that
same comparison (~48-50% either way, close to a coin flip either mode) --
it's an improvement in price-error metrics specifically, not a claim that
the model got better at calling direction.

**2. The "next day" prediction was blind to the actual most recent day.**
`predict_next()` used to be called with the last row of the model's own
test set -- but because feature engineering shifts the prediction target by
one day and drops the resulting row with no known target (correctly, since
you can't have a training/test example whose label doesn't exist yet), that
"last row" is actually built from **yesterday's** data, predicting a day
that's already in the dataset and already known. Confirmed directly:
shocking the final row's Close by +500 changed the reported "next day
prediction" not at all, for both LR and LSTM. Fixed with
`data_loader.build_latest_feature_row()` / `build_latest_lstm_window()`,
which build a fresh row/window from the actual most recent day -- verified
the same shock test now correctly changes the prediction.

## Prediction confidence & uncertainty

Every prediction now also reports a `confidence.py`-generated summary:

```
Prediction:        $217.06
Expected change:   -0.34%
Model agreement:   High
Confidence:        Moderate
Approx. price range: $213.81 - $220.31
```

**This is explicitly an approximate heuristic, not a formally valid
statistical confidence interval.** Building one properly would require
modeling the actual residual distribution (quantile regression, conformal
prediction, or a Bayesian model) and validating its coverage -- none of
which this project's models do. What it actually computes:
- **Model agreement**: do LR/LSTM/(LLM panel) point the same direction, and
  how close are their predicted % changes to each other? ("High" = same
  direction and within 1 point of each other; "Low" = fewer than 2/3 agree
  on direction, or the spread exceeds 3 points -- documented heuristic
  thresholds, not derived from a statistical test.)
- **Approximate price range**: the final prediction +/- a blend of each
  model's own historical RMSE (walk-forward mean where available, else the
  single train/test split), weighted the same way the ensemble weighted
  those models for its point prediction.
- **Confidence label**: "Low" whenever model agreement is "Low" (the models
  disagreeing on direction should never be papered over by error-band math),
  or whenever the approximate error band is wider than the predicted move
  itself; otherwise "Moderate" or "Moderate-High".


## Model checkpointing

The LSTM can be trained once and reused instead of retraining on every run:

```bash
python main.py --ticker AAPL --checkpoint aapl_lstm          # trains + saves the first time
python main.py --ticker AAPL --checkpoint aapl_lstm          # loads it, skips training
python main.py --ticker AAPL --checkpoint aapl_lstm --retrain-checkpoint  # forces a fresh retrain
python main.py --list-checkpoints                             # see what's saved
```

A checkpoint (`checkpoints/<name>/`) stores the Keras model, its fitted
scaler, and metadata (ticker, lookback, prediction target, training row
count, timestamp, package versions). **Loading never silently reuses an
incompatible checkpoint**: if the saved ticker, lookback window, or
prediction target (return vs. price) doesn't match the current run, loading
is refused outright with a clear explanation and the model trains fresh
instead (then overwrites the checkpoint) -- a mismatch on any of these
would either crash on a shape mismatch or, worse, silently produce
predictions for the wrong stock. The loaded model is still evaluated
against the CURRENT run's own held-out test split (never against stale
cached numbers), so its reported RMSE/accuracy always reflects genuine
current-data performance.

**Staleness is flagged, not hidden.** A loaded checkpoint older than
`CHECKPOINT_STALE_WARNING_DAYS` (default 7) prints a clear note that market
conditions/data since it was saved aren't reflected in the loaded weights.
This is a warning, not a block -- an old checkpoint is still usable (it's
the user's call whether that's fine for their purpose), but it's never used
silently without saying how old it is.

### Checkpoint compatibility checks

A checkpoint is refused (never silently reused) when its saved metadata
disagrees with the current run on **ticker**, **lookback window**,
**prediction target** (return vs. price), or **train/test split**. The split
check closes a real leakage hole: the pipeline rebuilds test sequences at the
*current* `TRAIN_TEST_SPLIT`, but the checkpoint's weights and scaler came
from whatever split was in force when it was saved. Saved at `0.8` and re-run
at `0.6`, the rebuilt "test" window starts inside rows the model actually
trained on, and `lstm_eval` would report in-sample performance as held-out.
Checkpoints saved before this check existed don't record enough to be
verified, so they are refused too. Every refusal names the specific mismatch
and falls back to training fresh.

## Ensemble methodology

**Fixed weights** (default): `ENSEMBLE_WEIGHTS` in `.env`
(`LR_WEIGHT`=0.0, `LSTM_WEIGHT`=1.0, `LLM_PANEL_WEIGHT`=0.0 in `config.py`;
the earlier 0.35/0.45/0.20 defaults are superseded. See `docs/V20_1_MODEL_INVESTIGATION.md`
for the empirical comparison against the naive persistence baseline).

**Dynamic weights** (`--dynamic-weights` or `ENSEMBLE_WEIGHTING_MODE=dynamic`
in `.env`): runs walk-forward validation internally and re-splits the
LR/LSTM portion of the weight budget by inverse RMSE -- the model that was
more accurate across several out-of-sample folds gets more weight. An
absolute floor (`ENSEMBLE_MIN_WEIGHT_FLOOR`, default 0.15) keeps a small or
noisy validation sample from pushing either model to near-zero weight, and
the floor is applied so it always holds even after normalization (an
earlier version applied it before a final renormalization step, which could
in some cases push the "floored" weight back below the floor -- fixed).
If there isn't enough walk-forward data (fewer than `DYNAMIC_WEIGHTS_MIN_FOLDS`
folds for either model, default 3, or a non-finite RMSE), it transparently
falls back to the fixed weights rather than producing degenerate output.
Console/log output distinguishes the two outcomes explicitly:

```
Weighting mode: dynamic
LR validation RMSE:  1.8234 (5 folds)
LSTM validation RMSE: 4.1102 (3 folds)
LLM contribution (fixed, not derived from validation): 20%
Final weights -> LR: 65%  LSTM: 15%  LLM: 20%
```
or, if there isn't enough evidence:
```
Weighting mode: fixed_fallback
Reason: Insufficient walk-forward validation folds (need >= 3 for both LR
and LSTM) to compute reliable dynamic weights -- using configured fixed weights.
```

**The LLM panel's weight is never increased dynamically** -- it stays at
its configured share regardless of how confident any individual LLM
response sounds, so LLM output can never come to dominate the numerical
models.

**A real bug was found and fixed here**: `pipeline.py` used to request only
2 LSTM walk-forward folds for the "dynamic weights without a full
`--walk-forward` run" path, while the fallback safety check required at
least 3 folds before trusting the result -- an internal contradiction that
made `--dynamic-weights` (used alone) fall back to fixed weights on *every*
run, regardless of how much data was available, always reporting
"insufficient folds" even when that wasn't really true. Both numbers are
now driven by one `DYNAMIC_WEIGHTS_MIN_FOLDS` config constant so they can't
drift apart again; the fallback safety check itself was never weakened --
genuine data insufficiency (verified with a short synthetic series) still
correctly falls back.

**A second real bug, found in a later review**: `weights_used` (returned by
every prediction, and read by the backtest's weighting-mode auto-detection
below) used to always report the *pre-redistribution* weights when no LLM
panel was available -- so a `--skip-llm` run with `LR_WEIGHT`=0.35/
`LSTM_WEIGHT`=0.45/LLM=0.20 configured would still claim `llm_panel: 0.20`
in its output, even though the LLM contributed exactly 0% and that 20% had
actually been redistributed to LR (43.75%) and LSTM (56.25%). Fixed:
`weights_used` now always reflects the weights that were genuinely applied.

## Date alignment between the LR and LSTM series

`add_technical_features()` builds each row's features from data up to and
including day *d*, but its label is `Close.shift(-1)` -- day *d+1*'s close.
The LR test set therefore used to be reported against **feature** dates,
one trading day earlier than the day each target was actually realized,
while the LSTM series was already labeled by realization date.

That offset was invisible inside the LR model itself (features and labels
stayed correctly paired) but mattered everywhere the two series were lined
up against each other:

- the **LR+LSTM ensemble backtest** joins the two models on date, so it was
  blending an LR forecast of `close(d+1)` with an LSTM forecast of
  `close(d)` and scoring the result against `close(d+1)` -- the LSTM
  component was effectively contributing a forecast of a price already known
  at signal time, which damps the blended signal;
- the **CSV/PDF export table** put an `actual` of `close(d+1)` on the same
  row as an `lstm_predicted` for `close(d)`;
- the **actual-vs-predicted chart** drew the LR lines one day to the left;
- **walk-forward fold boundaries** were reported a day early, which made the
  backtest's "only folds that concluded strictly *before* this day" filter
  one day too permissive -- a fold that had in fact already observed day
  *d*'s close was admitted when weighting day *d*. That was a genuine, if
  small, look-ahead.

`data_loader.lr_target_dates()` now maps every feature row to the date its
target was realized, and both `prepare_linear_regression_data()` and
`validation.walk_forward_validate_lr()` label by that. The invariant is
tested directly: on every overlapping date, the LR and LSTM series must
agree on what the actual close was (`tests/test_final_pass.py`).

## When a model fails

A component whose prediction is missing, `NaN`, infinite, or non-positive is
**excluded** from the blend and its weight redistributed proportionally
across the survivors -- previously a single `NaN` from either model made the
entire ensemble `NaN`, so one misbehaving model took down a prediction the
other could still support. Exclusions are never hidden: each one is listed
in the result's `excluded_components`, and the excluded model's reported
weight is `0.0`. If *no* component is usable, `ensemble.AllModelsFailedError`
is raised rather than emitting a meaningless number that would flow onward
into the signal generator, the web UI and `report.json` looking real.

## Backtest weighting: consistency between prediction and backtest

A live prediction can use fixed or dynamic ensemble weights; a real
inconsistency existed here until this review -- the "ensemble" backtest
always used `config.ENSEMBLE_WEIGHTS` (fixed) regardless of what the live
prediction actually used, so `--dynamic-weights --backtest` would silently
show a fixed-weight backtest right next to a dynamic-weight prediction.

**Fixed, with genuine (not faked) historical dynamic weighting where
possible.** `backtest_from_pipeline_result(..., weighting_mode="auto")`
(the default) now matches whatever the live prediction actually used:

- **Live run was fixed** (or fell back to fixed): the backtest applies that
  same fixed split uniformly across the whole period. This is *not* a
  leakage risk -- a static config constant isn't derived from any data, so
  applying it uniformly to history doesn't use anything a strategy
  "couldn't have known" at any point in time.
- **Live run was dynamic**: the backtest recomputes a genuinely
  historically-valid weight split for *each backtest day*, using ONLY
  walk-forward folds whose test period concluded **strictly before** that
  day (`backtest._compute_historical_dynamic_weights`). This deliberately
  does **not** take today's final dynamic weights and apply them across the
  whole backtest -- that would let an early backtest day be influenced by
  validation folds that hadn't happened yet as of that day, exactly the
  future-information leak a backtest exists to avoid. Days without enough
  *prior* fold history yet (typically the earliest part of the backtest
  period) fall back to the fixed split for that day specifically,
  transparently -- reported as e.g. "Dynamic (84/98 days)" in the CLI/UI.

A related fix was needed to make this actually useful: the LSTM
walk-forward fold count for `--dynamic-weights` (without `--walk-forward`)
used to request *exactly* the safety-floor number of folds, which meant the
last fold's own test period always extended to near the end of the
dataset -- leaving **zero** folds old enough to precede a later backtest's
test window (confirmed empirically: 0 dynamic-weighted days out of ~100
before this fix). `--backtest` now signals this intent (`for_backtest=True`
internally) so a few extra folds are requested, giving real "runway" for
day-by-day dynamic weighting to actually engage.

`weighting_mode` can also be forced explicitly (`"fixed"` or `"dynamic"`)
via the API's `/api/backtest` `weighting_mode` field; forcing `"dynamic"`
without walk-forward fold data available raises a clear error rather than
silently faking it. The methodology actually used is always stated
explicitly -- CLI output, the webapp's backtest table ("Weighting" column),
`BacktestResult.summary_text()`, and `BacktestResult.to_dict()`
(`weighting_mode` / `weighting_detail` fields) all report it, never leaving
it implicit.

## Backtesting methodology

`--backtest` runs `backtest.py` -- a simple, transparent simulation of the
exact same BUY/SELL/HOLD threshold rule used live, applied to each model's
**held-out test-period predictions** (never anything the model was trained
on), for LR, LSTM, and an LR+LSTM blend, each compared against a Buy & Hold
baseline over the identical period.

Reports are split into two clearly distinct categories, never conflated:

**MODEL PREDICTION PERFORMANCE** (how close the forecast price was) --
RMSE, MAE, MAPE, R², directional accuracy -- reported separately per model,
*before* any backtest even runs (see the CLI output / dashboard).

**TRADING STRATEGY PERFORMANCE** (what a simulated trader following that
forecast would have made) -- total return, annualized return, max drawdown,
Sharpe ratio, **Sortino ratio** (like Sharpe but only penalizes downside
volatility -- undefined/`None` rather than fabricated when there are no
losing days to measure), **Calmar ratio** (annualized return / max
drawdown -- undefined when there's no drawdown to divide by), number of
trades, win rate, **profit factor** (total winning $ / total losing $ --
undefined, not infinity, when there are no losing trades), **average trade
return** (% return per closed round trip, position-size-independent), and
total transaction costs.

**Explicit timing assumptions** (also documented in `backtest.py`'s module
docstring -- read it before trusting the numbers):
- Day *i*'s signal compares a prediction for day *i*'s close (built using
  only data through day *i-1*) against day *i-1*'s actual close -- the same
  rule and thresholds as `trading/signal_generator.py`.
- A triggered trade is assumed to fill at day *i*'s own close price (a
  standard simplifying assumption for daily backtests -- no intraday or
  next-day-open modeling).
- Long-only, matching the live trading model (no shorting).
- Transaction costs (`BACKTEST_TRANSACTION_COST_PCT`, default 0.1%) are
  applied each way; no additional slippage model.

This is a fresh addition -- there was no backtesting engine in this project
before. **It is a simulation over historical held-out data, not a
prediction or guarantee about future performance.**


## Logging

Server-side diagnostics go through `logging_utils.py` (levels, timestamps,
module attribution, `LOG_LEVEL` in `.env`). Every record passes through a
redaction **filter** attached to the logger itself, not to one handler, so a
secret cannot be written to a log even by a future call site that forgets --
including to a file or aggregator handler a deployment adds later.

The CLI's own `print()` output in `main.py` / `trade.py` / `pipeline.py` is
deliberately left as-is: that is the program's *output*, not diagnostics.

## Numerical robustness

Verified behaviour on degenerate inputs, each covered by a test:

| Input | Behaviour |
|---|---|
| A zero actual price | MAPE excludes it rather than returning `+inf`. Previously one zero made the metric infinite, and that `inf` reached `report.json`, the exports and the API as if it were a measurement. |
| All actual prices zero | MAPE is `NaN` — honestly "not measurable". |
| Constant (flat) price series | All metrics finite. |
| Series shorter than 2 points | Directional accuracy is `NaN`, not a division by zero. |
| Empty dataframe / missing OHLCV columns | Reported as a data-quality **issue**; never silently filled. |
| Too little history | `InsufficientDataError` with an actionable message. |
| Duplicate / unsorted timestamps | Detected and reported; the dataframe is never mutated. |
| Timezone-aware index | Handled. |
| Malformed or empty upstream response | `DataSourceError`. **No fabricated market data, ever.** |

A caveat worth stating: on a perfectly flat series, directional accuracy
reports 100% because `sign(0) == sign(0)`. That is degenerate rather than
meaningful — real price data does not do this, but do not read that number as
skill if you ever construct such a series.

## Security

- **API keys and broker credentials** live only in `.env` (never committed
  -- see `.gitignore`) and `config.py`; they're read server-side and are
  never sent to the browser or embedded in any frontend code.
- **The Gemini key is no longer put in a URL at all.** Google's REST API
  accepts its key either as a `?key=` query parameter or as an
  `x-goog-api-key` request header. The query form meant a failed request's
  exception message contained the full URL -- key included -- verbatim, and
  that message is what gets stored as that provider's "error" field, which
  the webapp displays and which report.json/CSV/PDF exports include. The
  client now sends the key as a **header** by default, removing the exposure
  at its source rather than only scrubbing it downstream. Set
  `GEMINI_AUTH_MODE=query` to restore the old behaviour if you need to.
  **Caveat, stated honestly:** header auth could not be verified against the
  live Google API from the environment this pass was done in (no outbound
  access to it, and no key), so if Gemini starts failing, that escape hatch
  is the first thing to try.
- **LLM provider errors are still redacted before storage or display**, as
  defence in depth. Every provider's error message is redacted
  (`ai_integrations/base_client.py`) against every configured API key before
  it's ever stored, closing this class of leak regardless of which provider
  or URL scheme triggered it -- including any future code path that
  reintroduces a key into a URL.
- **Live trading through the web UI requires a separate operator secret**
  (`WEBAPP_LIVE_TRADING_TOKEN`, minimum 32 characters), fail-closed by
  default. See "Safety model" above for what that protection is and is not.
- **Broker and data-source errors no longer echo upstream response bodies.**
  A second verified leak, of the same class as the Gemini one and found the
  same way: `data_sources/groww_source.py` raised `"Groww token response
  missing 'token': {resp.text}"` — a body from the *authentication* endpoint.
  A token returned under an unexpected key was echoed verbatim into that
  exception (confirmed directly). Upstox's OAuth token exchange did the same,
  and every non-200 path in `trading/brokers/*.py` put `resp.text` straight
  into a message that is written to `outputs/trade_log.csv` and rendered in
  the browser — an upstream body echoing an `Authorization` header reached
  both. Token-endpoint bodies are now never quoted at all; every other
  upstream body goes through `security.safe_upstream_detail()`, which
  redacts and truncates it.
- **Redaction now covers every secret the project holds**, not just the five
  LLM keys (`security.py`): broker credentials, the web-app secret key and
  the operator token, plus pattern-based scrubbing of bearer tokens, `?key=`
  query params and provider key prefixes — so a credential belonging to an
  *upstream* service, echoed back in its own error body, is caught too.
- **Web hardening**: a 256 KB request-body cap (a clean `413`, not a crash),
  `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`, a
  `Content-Security-Policy` that permits no external scripts and no framing,
  and `Cache-Control: no-store`. The app **starts with `SystemExit`** if
  `WEBAPP_DEBUG=true` and `ENABLE_LIVE_TRADING=true` are set together —
  Werkzeug's debugger is arbitrary code execution, and a server that can
  place real orders must not run it. **This app has no file-upload routes at
  all**; a test asserts that, so adding one later forces the extension,
  size and traversal handling to be written.
- **Duplicate-order protection** (`DUPLICATE_ORDER_WINDOW_SECONDS`, default
  60s): an identical *live* order — same ticker, side and quantity — is
  refused if one already executed inside the window. It reads the
  append-only audit log rather than in-memory state, so it survives a
  restart and works across separate CLI invocations, which is exactly when
  accidental double-submits happen. Paper orders are never blocked.
- **Checkpoint loading verifies the model itself, not just its metadata.**
  Input shape must be `(None, lookback, 1)` and output shape `(None, 1)`, and
  the scaler must be fitted on exactly one feature. A swapped `model.keras`
  with untouched metadata is refused.
- **No pickle deserialization anywhere in checkpoint loading.** A checkpoint's
  fitted scaler is written and read as plain JSON numbers (`scaler.json`, via
  `_scaler_to_dict()` / `_scaler_from_dict()` in `checkpoints.py`) -- a fitted
  `MinMaxScaler`'s entire state is a handful of numbers (min/scale/data_min/
  data_max/data_range plus a couple of scalar settings), so reconstructing it
  needs no arbitrary-object deserialization at all, and there is no
  code-execution gadget on disk even if a checkpoint directory were ever
  swapped out from under the app. `model.keras` is loaded with
  `tf.keras.models.load_model`, which Keras 3 runs in `safe_mode=True` by
  default (blocking arbitrary Lambda-layer code execution) -- not overridden
  anywhere in this project -- and, as above, both its metadata and its actual
  input/output shapes are validated before reuse. A checkpoint written by an
  older, pickle-based version of this project (`scaler.pkl`) is no longer
  accepted and must be retrained. Checkpoints are still only ever files this
  project wrote, in a directory it owns, under a name that rejects path
  separators and `..` -- **never load a checkpoint obtained from someone
  else.**
- **Unexpected internal errors never echo raw exception text to the
  browser or the JSON API.** Fixed a second, related issue: `/predict`'s
  and `/export/pdf`'s generic exception handlers used to render `str(e)`
  directly into the HTML response; any unexpected internal exception
  (which could in principle contain a file path or other internal detail)
  would have been shown verbatim. Both now show a fixed, generic message
  while the real exception is still printed server-side for debugging. The
  JSON API (`/api/*`) was built with this same principle from the start.
- **Flask config**: session cookies are `HttpOnly` and `SameSite=Lax`
  explicitly (not just relying on framework defaults); `WEBAPP_SECRET_KEY`
  falls back to a random per-process token if unset (never a hardcoded
  value) for local development only. In production (`FLASK_ENV=production`
  or Render) `wsgi.py` refuses to start unless it is set to a stable value
  of at least 32 characters, because a per-process key breaks sessions and
  CSRF tokens across restarts and processes. The production server runs a
  single gunicorn worker with threads (`--workers 1 --threads 4`) because
  background jobs live in process memory. `debug` mode is off.
- **CORS**: `CORS_ALLOWED_ORIGINS` is matched exactly by scheme, host and
  port, and an entry without a scheme means `https`; subdomain wildcards
  must be written explicitly (`https://*.example.com`). The Vercel frontend
  reaches the API same-origin through its `/api` rewrite.
- **Live trading requires an explicit, multi-step opt-in** -- see
  "Trading" above; paper trading (no real money, ever) is the default.
- `.gitignore` was added (none existed before) covering `.env`, local
  trading state files (`.paper_portfolio.json`, broker token caches), and
  generated output -- so a real `.env` never ends up in version control by
  accident.

## Reproducibility

**Measured, not assumed.** Running the same prediction twice with identical
input data, configuration and `RANDOM_SEED=1234` produced **bit-identical**
Linear Regression, LSTM and ensemble outputs -- delta exactly `0.0` on all
three. Changing the seed changed the LSTM output, confirming the seed is
genuinely in effect rather than the result being seed-independent. This
specific measurement was taken under an earlier environment (Python 3.12.3, Linux, CPU) and was **not re-measured for V18**:
it predates the V18 dependency re-resolution (numpy 2.5.4, pandas 3.0.6, scikit-learn 1.9.1). Treat bit-identical reproducibility
as unverified for the current lock until you re-measure it.

This is a measurement on one platform, **not a formal guarantee**. See
`reproducibility.py` for the honest limits: GPU cuDNN kernels, multi-threaded
BLAS reduction order, and any unseeded external source (notably live LLM
responses and market data that the provider may revise after the fact) can
all still introduce variation.


`reproducibility.py` seeds Python's `random`, NumPy, and TensorFlow at the
start of every pipeline run (`RANDOM_SEED` in `.env`, default 42), so
repeated runs on the same data and config produce the same (or
near-identical) results. This is a **best-effort** guarantee, not a formal
one:
- On GPU, some cuDNN/CUDA kernels (certain LSTM/RNN ops, reductions) are
  non-deterministic by default for performance reasons; `TF_DETERMINISTIC_OPS`
  is set to ask TensorFlow to prefer deterministic kernels where available,
  but not every op has one for every TensorFlow/CUDA/cuDNN version.
- On CPU (this project's default, via `tensorflow-cpu`), multi-threaded BLAS
  reduction order can still cause tiny floating-point differences.
- Linear Regression is deterministic by nature regardless of seeding.

See `reproducibility.py`'s module docstring for the full, honest accounting.

Every pipeline run also captures **run metadata** (`reproducibility.capture_run_metadata`),
included in `report.json` (`run_metadata`) and the `/api/predict` response:
ticker, data source, period, random seed, LSTM config (prediction target,
epochs, units, lookback, train/test split), ensemble weighting mode, row
counts (total/train/test), a timestamp, and installed package versions
(numpy/pandas/scikit-learn/tensorflow/yfinance/python). This describes how a
result was produced well enough to reason about reproducing it -- it does
NOT include API keys or credentials, and it can't fully guarantee an
identical re-run given the nondeterminism limits above and the fact that
market data itself can be revised by the provider after the fact.

## The Scilab version

The Scilab implementation (Linear Regression + an AR time-series model, plus
a BUY/SELL/HOLD signal printout) is a **separate, standalone project**:
`stock_prediction_scilab/`. It doesn't depend on anything in this project --
it has its own data fetcher (also covering yfinance/Upstox/Groww) and its
own README. It does not place real orders (see that README for why).


## Design notes / honesty about limitations

- **TensorFlow retracing warnings during walk-forward validation are
  expected, not a bug, and don't affect correctness.** An explicit
  `batch_size=len(X)` on every `.predict()` call (rather than Keras's
  default `batch_size=32`) eliminated the *avoidable* kind -- a test set
  whose length isn't a multiple of 32 getting a differently-shaped final
  partial batch, which used to trigger an extra retrace on every model
  (confirmed: predictions are bit-identical regardless of batching, so this
  was purely a trace-count fix, never a value-changing one). What remains
  is TensorFlow's one-time initial trace for each of the *several distinct
  new Keras models* walk-forward validation legitimately creates (one per
  fold, by design, so each fold is evaluated by a model that only ever
  trained on that fold's own data) -- TensorFlow's own warning message
  names "creating @tf.function repeatedly in a loop" as an expected cause
  for exactly this pattern. Removing this last bit would require reusing a
  single persistent model object across folds instead, which risks subtle
  state leaking between folds if not done with real care -- not a change
  made here, since correctness was prioritized over silencing a cosmetic
  warning (and blindly suppressing it, rather than understanding it, was
  explicitly out of scope for this review).
- **LLMs are not price oracles.** The panel prompt deliberately asks for
  *direction + rough magnitude + reasoning* over a plain-text trend summary,
  not a precise number pulled from nowhere. Treat the panel as a sentiment
  check, not a forecast engine -- it gets the smallest ensemble weight
  (20%, split across however many providers respond) for that reason.
  **[superseded: `LLM_PANEL_WEIGHT` now defaults to 0 -- see the V17 notice below]**
- **Past performance ≠ future results.** Both LR and LSTM are fit purely on
  historical price patterns; neither knows about news, earnings, or macro
  events unless an LLM happens to mention them from its own training data
  (and even then, not reliably or currently).
- **Chronological splits only.** Both models use a strict time-ordered
  train/test split -- shuffling would leak future data into training and
  produce misleadingly good metrics.
- **The BUY/SELL/HOLD rule is intentionally simple and transparent.** It's a
  threshold on the ensemble's predicted % change, not a black box -- you can
  read the entire rule in `trading/signal_generator.py` in about 10 lines.
- **The daily trade limit only counts actually-executed trades**, not
  blocked or rejected attempts -- a misconfigured order shouldn't lock you
  out of trading for the rest of the day.
- **BUY and SELL orders are sized differently, on purpose.** A BUY is sized
  against available capital (how much can I afford). A SELL is sized against
  your actual held position (how much do I own) and defaults to closing the
  full position on a SELL signal -- it can never be sized against cash,
  since selling doesn't cost you capital, and a SELL signal with zero shares
  held is correctly blocked rather than attempting a phantom short-sale.
- **Walk-forward validation and the backtest are both additions in this
  pass, not audits of prior features** -- there was no backtesting engine in
  this project before `backtest.py`, and no expanding-window validation
  before `validation.py`. Both are opt-in (`--walk-forward` / `--backtest`)
  because they cost meaningful extra runtime (the LSTM gets retrained
  several more times).
- **Stop-loss/take-profit and the daily loss limit only work with the paper
  broker today.** A live broker would need its own cost-basis/position
  lookup to support the same checks -- see "Risk controls" above.
- **Dynamic ensemble weighting never increases the LLM panel's influence.**
  It only reallocates the LR/LSTM split based on walk-forward performance;
  the LLM panel's weight is fixed at whatever `.env` configures, by design.
- **The backtest's "trade fills at that day's own close" assumption is a
  simplification**, common in lightweight daily backtests but not a claim of
  intraday realism -- see `backtest.py`'s module docstring for the full
  reasoning.
- **The "next day" prediction bug (see "LSTM: price vs. return target"
  above) was likely the most consequential finding of this review.** It
  affected both LR and LSTM, predates the LSTM/ensemble work entirely, and
  was silent -- nothing crashed, the reported prediction just quietly never
  reflected the actual most recent trading day's data. It was found by a
  deliberate, direct test (shock the last row's Close by a large amount and
  check whether the reported prediction changes at all), not by inspection
  alone -- worth keeping that kind of test around for any future change to
  either model's data-preparation path.
- **Model checkpointing (`checkpoints.py`) only covers the LSTM.** Linear
  Regression trains fast enough (well under a second on typical data sizes)
  that checkpointing it wouldn't meaningfully help; the LSTM is the
  expensive one. A checkpoint is refused (not silently reused) on any
  ticker/lookback/prediction-target mismatch -- see "Model checkpointing"
  above -- but a `units` mismatch alone is currently still refused too
  (rather than, say, allowed with a warning), which is the conservative,
  safe default at the cost of occasionally retraining when it technically
  could have reused a compatible-enough checkpoint.
- **[superseded: the Gemini key is now sent as an `x-goog-api-key` header by default -- see Security above]**
  **Gemini's API key is still sent as a URL query parameter** (Google's
  documented REST auth scheme for this endpoint), not switched to
  header-based auth, because verifying that alternative actually works
  would require live network access to Google's API that wasn't available
  while reviewing this. The actual leak this created (the key appearing in
  error messages shown in the webapp and written into exported reports) is
  fixed via a verified, provider-agnostic redaction layer in
  `ai_integrations/base_client.py` regardless -- but moving this specific
  call to header-based auth (if confirmed still supported) would remove the
  leak at its source rather than only redacting it after the fact, and
  would be a good follow-up.
- **This was developed and tested in a sandboxed environment with
  restricted outbound network access.** All automated tests use synthetic
  data or mocked network calls and don't depend on live internet access.
  Live, network-connected CLI runs were attempted at multiple points during
  development; the exact failure mode has varied by session -- at one point
  an installed `yfinance`/`curl_cffi` combination hit a
  `ImpersonateError('Impersonating chrome150 is not supported')` (a
  browser-TLS-fingerprint impersonation compatibility issue), and in the
  most recent pass Yahoo Finance instead returned "no price data found" for
  well-known, highly liquid tickers (AAPL, MSFT) that unquestionably have
  data -- consistent with this sandbox's outbound network path being
  rate-limited or blocked by Yahoo's anti-bot measures, not a code defect
  (the retry/fallback logic itself ran correctly both times, trying every
  configured source/suffix and producing a clear, accurate final error
  rather than crashing or silently returning wrong data). If you see either
  of these locally, try upgrading `curl_cffi` and `yfinance` together,
  wait and retry (transient rate-limiting), or use `--source upstox` /
  `--source groww` instead. Every feature added or changed in this and
  prior review passes (dynamic weighting, the LSTM return-mode, the
  next-day-prediction fix, confidence/uncertainty, the backtest metrics and
  weighting-consistency fix, the JSON API, and checkpointing) was instead
  verified against synthetic data run through the real, unmodified
  pipeline/webapp code paths -- the same approach this project's own test
  suite already used before this review, not a weaker/different one
  introduced for it.

## Interactive chart: candles, indicators and benchmark comparison

Code: `chart_data.py` (data layer), `indicators.py` (`sma_strict`, `ema_seeded`, `bollinger`, `rsi`), `webapp/static/ws.js`
(`proChart`, Instrument Research view). Tests: `tests/test_chart_analytics.py`, `tests/test_chart_e2e.py`.

### Candle normalisation (never repairs, never fills)

1. Rows whose open/high/low/close is NaN, infinite, zero or negative are dropped.
2. Rows with an impossible range (high below open/close/low, or low above open/close/high) are dropped.
3. Duplicate timestamps keep the last row; rows are sorted ascending.
4. A missing, non-finite or negative volume becomes `null`; the bar is kept.
5. Intraday times: a tz-aware index is converted to the exchange zone; a naive index is read as exchange-local time.
   Local times that do not exist or are ambiguous because of a DST change are dropped. Daily/weekly bars keep their
   calendar date as delivered, so a zone conversion can never move a bar to another trading day.
6. Every removal is counted in `quality.dropped`. Gaps (missing weekdays for daily bars, missing slots inside an
   intraday session, missing weeks) are counted in `quality.gaps` and are **not** filled: no candle is interpolated or
   carried forward. Exchange holidays are not modelled, so a missing weekday is reported as "holiday or missing data".
7. The newest bar is flagged `last_bar_partial` while its period is still running: intraday, until bar start + bar
   length; daily, while the bar is dated today and the exchange session (per `market_session`) has not ended;
   weekly, until that week's Friday session ends. It is drawn dashed and labelled "forming". It is **not** removed
   from the chart (unlike the forecasting pipeline, which drops it before modelling).

The x axis is bar-indexed, so nights, weekends and holidays take no horizontal space; intraday session boundaries
are marked with a dotted line.

### Indicator formulas (all trailing windows: value *i* uses bars 0..*i* only)

| Indicator | Formula | Default in the UI | Allowed | First value |
|---|---|---|---|---|
| SMA(*n*) | mean of the last *n* closes | 20 and 50 shown | 2–400, ≤ 3 lines | bar *n*−1 |
| EMA(*n*) | α = 2/(*n*+1); seed = SMA(*n*) of the first *n* closes; EMAᵢ = α·Cᵢ + (1−α)·EMAᵢ₋₁ | off (suggested 20) | 2–400, ≤ 3 lines | bar *n*−1 |
| Bollinger(*n*, *k*) | middle = SMA(*n*); upper/lower = middle ± *k*·σ, σ = **population** standard deviation of the last *n* closes | off (suggested 20, 2) | *n* 5–200, *k* 0.5–4 | bar *n*−1 |
| RSI(*n*) | Wilder: first average gain/loss = simple mean of the first *n* close-to-close changes; then avg = (avg·(*n*−1) + current)/*n*; RSI = 100 − 100/(1 + avg gain/avg loss); 100 when the average loss is 0 | off (suggested 14) | 2–100 | bar *n* (needs *n*+1 closes) |
| Volume MA(*n*) | mean of the last *n* volumes; a window containing a missing volume has no value | off (suggested 20) | 2–200 | bar *n*−1 |

Before the first valid bar the value is `null` and nothing is drawn; the legend says how many bars are needed.
If the loaded range is shorter than the window, the indicator is returned with `status: insufficient_data` and the
chip reads "needs *n* bars, have *m*". When more than `MAX_BARS` (5000) bars are available, indicators are computed
on the full series and then sliced, so the first visible values are not warm-up artefacts. Values on a still-forming
bar change until it closes.

Validation (`tests/test_chart_analytics.py`): SMA against `pandas.rolling().mean()`; EMA against an independent
recursive implementation and pandas `ewm(adjust=False)` restarted from the seed; Bollinger against pandas
`rolling().std(ddof=0)`; RSI against the exact arithmetic of a worked example (first value 70.46) and an
independent loop implementation of Wilder smoothing; hand-computed SMA/EMA values; and a no-look-ahead check
(appending bars never changes earlier values).

### Price and volume statistics

All derived from the returned bars: last close and time; previous close (previous bar for daily/weekly; last bar of
the previous trading day for intraday); change and % change; open/high/low/volume of the latest bar (daily/weekly) or
the latest session (intraday); range high/low with their times; change over the loaded range; average volume per bar
over the last 20 bars (only when all 20 report volume). Volume figures are omitted when the provider reports no
volume (common for indices). The **quote** shown beside them comes from the separate quote service with its own
live/delayed/cached badge; the chart bars are labelled `historical` (daily/weekly) or `unverified` (intraday).

### Benchmark comparison

`pct_i = (close_i / close_base − 1) × 100` for both series, where *base* is the first bar both series share. Bars are
matched on exchange-local date (daily/weekly) or exact bar start (intraday). Bars present in only one series are
excluded and counted, never interpolated; fewer than two common bars → `insufficient_overlap`. Reported limitations:
stock prices are split/dividend-adjusted while index levels are price indices (the comparison favours the stock by
its dividend yield); different exchanges trade different hours (and intraday overlap across time zones is usually
empty); no currency conversion is applied.

## Watchlists and market screener

Code: `watchlists.py`, `screener.py` (reusing `market_data.get_candles`, `chart_data.normalize_candles` /
`last_bar_partial` and `indicators.py`), `webapp/static/ws.js` (`VIEWS.watchlists`, `VIEWS.screener`). Tests:
`tests/test_screener_watchlists.py`, `tests/test_screener_e2e.py`.

### Universe (bounded, documented, not the whole market)

| Universe | Members |
|---|---|
| `nse_large_caps` | 25 curated NSE listings: RELIANCE, TCS, HDFCBANK, INFY, ICICIBANK, HINDUNILVR, ITC, SBIN, BHARTIARTL, KOTAKBANK, LT, AXISBANK, BAJFINANCE, ASIANPAINT, MARUTI, HCLTECH, SUNPHARMA, TITAN, ULTRACEMCO, WIPRO, NESTLEIND, POWERGRID, NTPC, ONGC, TECHM |
| `us_large_caps` | 25 curated US listings: AAPL, MSFT, NVDA, AMZN, GOOGL, META, TSLA, BRK-B, JPM, V, UNH, XOM, JNJ, WMT, PG, MA, HD, AVGO, LLY, COST, KO, PEP, ORCL, NFLX, AMD |
| `indices_etfs` | ^NSEI, ^BSESN, ^NSEBANK, ^GSPC, ^IXIC, ^DJI, SPY, QQQ, IWM, NSE:NIFTYBEES |
| `watchlist` | the symbols of one watchlist (≤ 50) |
| `custom` | up to 50 symbols typed by the user (validated, de-duplicated) |
| `configured` | `SCREENER_CUSTOM_UNIVERSE` (operator-set; invalid entries ignored; capped at 50) |

The curated lists are a fixed selection of large, liquid listings for this workstation. They are **not** index
replicas, are not rebalanced, and membership changes (listings, renames, delistings) are not tracked. Many indices
report zero or no traded volume (when volume is absent or zero across all bars, volume-based filters are *unknown*;
when Yahoo supplies non-zero index volume such as for `^NSEI` or `^GSPC`, those reported figures are shown).

### Data and timing

* Timeframe: **daily**, one year of bars (the same request and cache entry as the Research chart's Daily / 1y view).
  Bars are normalised exactly as for the chart (invalid bars dropped and counted, never repaired; gaps never filled).
* **Evaluated bar:** the newest *completed* daily bar. A bar whose exchange session is still trading
  (`chart_data.last_bar_partial`) is removed first. Each row reports `evaluated_bar`; the scan reports `scan_ts`.
* **No look-ahead:** with `as_of`, every bar dated after it is removed *before* any calculation, and every indicator
  is a trailing window over the remaining bars. `evaluate()` only ever sees bars up to the evaluated bar. Tests check
  that appending or altering later bars cannot change an evaluation.
* Freshness: screener values are **historical** daily bars. The watchlist table shows the quote (with its own
  live/delayed/cached badge) separately from the daily technicals.

### Metrics and filter definitions (value at the evaluated bar *i*)

| Metric / filter | Definition |
|---|---|
| Change, change % | Cᵢ − Cᵢ₋₁ and (Cᵢ / Cᵢ₋₁ − 1) × 100 (previous completed daily close) |
| Price vs SMA(*p*) | Cᵢ above / below `sma_strict(C, p)`ᵢ |
| SMA / EMA position | fast(*f*) above / below slow(*s*) at *i*, *f* < *s*; SMA = `sma_strict`, EMA = `ema_seeded` (α = 2/(n+1), SMA seed) |
| Crossed up / down within *w* | some *j* in (*i*−*w*, *i*] with fastⱼ₋₁ ≤ slowⱼ₋₁ and fastⱼ > slowⱼ (mirror for down), **and** fast is still above (below) slow at *i*. Needs valid values for bars *i*−*w* … *i* |
| RSI(*n*) | Wilder RSI (`indicators.rsi`); range filter `min ≤ RSI ≤ max`; oversold `RSI ≤ oversold` (default 30); overbought `RSI ≥ overbought` (default 70) |
| Volume | the evaluated bar's volume; `volume_min` |
| Relative volume (*n*, default 20) | Vᵢ / mean(Vᵢ₋ₙ … Vᵢ₋₁): the evaluated bar's volume over the mean of the *n* **previous** bars (the bar itself is excluded). Unknown if any of those volumes is missing or the mean is 0. A *volume spike* is `rvol ≥ threshold` (e.g. 2×) |
| Bollinger (*n*, *k*) | `indicators.bollinger` (population σ); position: above upper (Cᵢ > U), below lower (Cᵢ < L), inside (L ≤ Cᵢ ≤ U); %B = (Cᵢ − L)/(U − L); band width = (U − L)/M |
| Squeeze (look-back *L*, default 120) | band width at *i* is the lowest of the last *L* bars including *i*; needs *L* valid widths (*n* + *L* − 1 bars) |
| Trend (display) | up: Cᵢ > SMA50 > SMA200; down: Cᵢ < SMA50 < SMA200; otherwise mixed; unknown with fewer than 200 bars |
| Volatility 20d (display) | sample standard deviation of the last 20 daily log returns × √252 × 100 |

Combination: all active filters must pass (AND). Each filter yields pass / fail / unknown; any fail → `no_match`;
otherwise any unknown → `insufficient_data` (never a match, never a miss); otherwise `match`. Missing metrics are
`null`, never zero. Reported values are rounded to 6 decimals; decisions use unrounded values.

Validation (`tests/test_screener_watchlists.py`): every filter against hand-built series and independent
implementations (mean, seeded EMA, Wilder RSI, population σ, log-return volatility), boundary values, AND semantics,
no-look-ahead, partial-bar exclusion.

### Request control, caching and failures

* At most `SCREENER_MAX_SYMBOLS` (50) per scan; larger requests are rejected before any download.
* At most `SCREENER_MAX_FETCHES` (30) **uncached** downloads per scan. Further uncached symbols are `skipped` with the
  reason; cached ones are still evaluated; scanning again continues from the cache.
* At most `SCREENER_CONCURRENCY` (3) downloads in flight process-wide; scans run one at a time on their own worker
  (they never queue behind a model fit); identical in-flight scans share one job; the scan route is rate limited per IP.
* After a provider rate limit, no further downloads start in that scan (`rate_limited`, then `skipped`). A provider
  error affects only its symbol (`provider_error` / `no_data`). No new symbol starts after
  `SCREENER_SCAN_DEADLINE_SECONDS` (90).
* Per-symbol data goes through `MarketDataService.get_candles` (TTL cache ≥ 15 min for daily bars, negative cache for
  recent failures, single-flight, one bounded retry). Error text is sanitised (secrets, `key=`-style values and file
  paths removed). Measured offline with a simulated 200 ms provider latency: a cold 25-symbol scan made 25 downloads
  with at most 3 in flight (~2.5 s); repeating it made 0 downloads (~0.15 s).
* Cancellation is cooperative: symbols not yet started are `skipped`; downloads already running finish. Abandoned
  scans (the user leaves the page) finish in the background within the same limits.

### Watchlist persistence

One JSON document (`version`, `revision`, `default_id`, `watchlists[]` with `id`, `name`, `symbols`, `revision`,
timestamps). Every change is read-modify-write under a process lock plus an OS file lock (`<file>.lock`), written to
a temp file, fsync'd and atomically replaced; the previous document is kept as `<file>.bak`. Per-list revisions give
optimistic concurrency between tabs. A document that fails validation is never overwritten: reads and writes return
`state_unreadable` until *recover*, which renames the bad file to `<file>.corrupt-<UTC timestamp>` (never deleted),
restores the backup if it is valid, or starts a fresh default list. Only symbols and names are stored; no market data.

## Watchlist alerts

Code: `alerts.py` (conditions, trigger policy, store, evaluation job). Data path: `screener.load_completed_bars` — the
screener's daily cache, download budget, process-wide download limit, rate-limit stop and still-forming-bar exclusion.

### Completed-bar policy and evaluation

* Only **completed daily bars** are used. A bar whose exchange session is still trading is removed before anything is
  computed; `last_data_bar` is the exchange-local date of the last completed bar checked, shown with the exchange time zone.
* Evaluation runs only on request: *Evaluate now*, the Alerts page opening when the last run is over 15 minutes old, or an
  external call to `POST /api/v2/alerts/evaluate`. There is no in-process scheduler or loop (a web process on a free
  host sleeps when idle, so a scheduler there would be unreliable anyway). Runs are jobs on the screener's single worker
  (never two runs or a run and a scan at once), deduplicated, rate limited, and a full run is refused within 60 s of the
  previous one (daily bars cannot have changed).
* Per run: one download per **symbol** (shared by all its alerts), at most `ALERTS_MAX_FETCHES` (30) new downloads, at
  most 3 in flight, none after a provider rate limit, none after the 90 s deadline. Symbols beyond a limit are reported
  (`last_reason`) and keep their previous result; the next run continues from the cache.
* For each alert, every completed bar newer than its `last_data_bar` is checked in order (at most `CATCH_UP_BARS` = 10),
  so a cross that happened between two runs is still seen. A new alert checks only the newest completed bar (no replay of
  older history). If there is no new bar, nothing changes.
* Results are written only for alerts whose revision did not change during the run; an alert edited or deleted meanwhile
  keeps its new definition and the stale result is discarded (`changed_meanwhile`).

### Conditions (bar *i*, all inputs from bars ≤ *i*)

| Condition | Kind | True on bar *i* when |
|---|---|---|
| Close above / below T | level | Cᵢ > T / Cᵢ < T |
| Close crosses above / below T | event | Cᵢ₋₁ ≤ T < Cᵢ / Cᵢ₋₁ ≥ T > Cᵢ |
| RSI(n) above / below L | level | Wilder RSI(n)ᵢ > L / < L (`indicators.rsi`) |
| SMA / EMA crossover (fast f < slow s) | event | up: fᵢ₋₁ ≤ sᵢ₋₁ and fᵢ > sᵢ; down mirrored (`sma_strict`, `ema_seeded`) |
| Close crosses SMA / EMA(n) | event | up: Cᵢ₋₁ ≤ MAᵢ₋₁ and Cᵢ > MAᵢ; down mirrored |
| Bollinger breakout (n, k) | event | upper: Cᵢ₋₁ ≤ Uᵢ₋₁ and Cᵢ > Uᵢ; lower: Cᵢ₋₁ ≥ Lᵢ₋₁ and Cᵢ < Lᵢ (population σ) |
| Volume vs average (n, m) | level | Vᵢ ≥ m × mean(Vᵢ₋ₙ … Vᵢ₋₁) — the bar itself is excluded from its average |

A condition whose inputs are not available (short history, missing or all-zero volume) is *not computable*: it never
triggers and the alert shows `insufficient_data` with the reason. Thresholds compare unrounded values.

### Trigger, deduplication and cooldown policy

1. **At most one trigger per alert per completed bar** (`last_triggered_bar`): re-running on the same data never
   re-triggers. This is the cooldown — one daily bar.
2. **Level conditions are edge-triggered:** after a trigger they are disarmed and re-arm only when the condition is false
   on a later completed bar. A price that stays above its threshold for a week triggers once, not five times.
3. **Event conditions** (crosses, breakouts) trigger on the bar where the event happens; each new event is a new trigger.
4. **frequency `once`** (default): the first trigger sets status `triggered` and the alert is not evaluated again until
   re-armed (button or `POST /alerts/<id>/rearm`). **frequency `repeat`**: rules 1–3 only.
5. A new or edited condition starts fresh (armed, no last bar); pausing, notes and expiry do not reset state.

Status precedence: paused > expired (past `expires_at`, compared with today's UTC date) > invalid (stored definition no
longer validates, or the provider rejects the symbol) > triggered (once-alert fired, or repeat-alert triggered on its
latest checked bar) > insufficient data > active. Timestamps (`created_at`, `last_evaluated_at`, `triggered_at`) are UTC
with offset; bar dates are exchange-local.

Validation (`tests/test_alerts_presets_export.py`): each condition on constructed series and against `indicators.py`;
same-bar deduplication; edge re-arming; event repetition; once-mode; bounded catch-up; first-run newest-bar rule;
insufficient data; still-forming bar excluded (New York session); cache reuse with chart and screener; budget, rate
limit and provider errors isolated; edited-during-run discard; concurrent creation; corruption never overwritten.

## Screener presets and CSV export

Presets store the universe, custom symbols, filters and sort — never results or an evaluation date. They are validated
with the scan rules when saved and re-validated on every read; one that no longer validates is flagged, never applied
silently. CSV export is generated in memory from a stored scan result with a fixed column order, empty cells for missing
values and an apostrophe in front of text that a spreadsheet could execute as a formula (`= + - @ | %`, tab, CR).

## Workstation storage (Sprint 4 assessment)

| Option | Fit for this single-user workstation | Cost / complexity | Decision |
|---|---|---|---|
| Local JSON files (existing) | Correct and safe on one host (atomic, locked, recoverable) | none | **Kept**, shared by all three stores (`json_store.py`) |
| Render persistent disk | Makes the local files durable with no code change (`WORKSTATION_DATA_DIR`) | requires a **paid** instance plus disk; one instance only; no zero-downtime deploys | Documented, configurable; **not enabled** (would change cost) |
| SQLite | Same durability as the disk it sits on; adds nothing on an ephemeral disk | low code, but a migration | Not adopted: no benefit over the JSON store here |
| PostgreSQL (managed) | Durable across hosts | external service, credentials, driver, schema; free tiers expire or sleep | Not adopted for a single user; revisit if multi-user is needed |
| Backup / restore of the three documents | Lets the user carry state across resets at zero cost | small | **Implemented** |

The server reports durability honestly: `durable: false` on Render unless `WORKSTATION_STORAGE_DURABLE=true`, `null`
(unknown) on other hosts. Migration to a new `WORKSTATION_DATA_DIR` copies each valid file from the old working-directory
location on first use and leaves the original in place (reversible); an unreadable old file is not copied and not touched.
The paper portfolio, trade log, live-order ledger and AI spend counter follow the same folder and are copied at startup.

## Portfolio Intelligence

The metric contract (formula, source, window, missing-data rule and exact/market/estimate/unavailable status for every
figure), the trade-log reconciliation rule, calendar alignment and the concentration thresholds are documented in
[SPRINT5_PORTFOLIO_INTELLIGENCE.md](SPRINT5_PORTFOLIO_INTELLIGENCE.md). Key choices: totals only when every holding is
priced in one currency; hypothetical risk = today's weights on aligned completed daily returns (≥ 60 observations,
252-day annualisation, risk-free rate stated); actual performance only from a trade-log window that reproduces the
current holdings, average costs and a non-negative cash path, so resets (which are not logged) are never crossed.

## Research Workspace

The fundamentals metric contract, the data-availability matrix, the technical description rules, and the storage and
backup rules are documented in [SPRINT6_RESEARCH_INTELLIGENCE.md](SPRINT6_RESEARCH_INTELLIGENCE.md). Key choices:

- **Valuation:** ratios are computed from market cap and statement figures only when the trading and reporting
  currencies match. The provider's own ratios were found to mix currencies, so they are not used.
- **Growth and margins:** growth compares consecutive periods of the same frequency only, and margins use one statement
  and period.
- **Missing rows:** a missing row is "unavailable", never zero, and a ratio on a denominator ≤ 0 is "not meaningful".
- **Technical descriptions:** these are fixed rules on completed daily bars, shown with each rule. They are never
  combined into a signal.
- **Snapshots and theses:** snapshots record provider data with its retrieval time and are not point-in-time
  reconstructions. Theses are user records and are never scored.

## Release notices (V17–V20, historical)

> ## V20 notice -- read this first
> V20 audited V19 against its own code and fixed 5 confirmed defects, most importantly: **backtest trade-level P&L left out the entry
> fee** (win rate, profit factor and average trade return were overstated), **the classic `/predict` form accepted any text as a ticker**,
> and the data-quality checks missed frozen feeds, zero-volume stretches and timezone-aware indexes. Model comparisons now carry
> **confidence intervals and MASE**, and "beats naive" requires the 99% interval to exclude zero (the 95% interval proved anti-conservative
> in a calibration experiment). See [`docs/V20_ENGINEERING_AUDIT.md`](V20_ENGINEERING_AUDIT.md) and
> [`docs/V20_RELEASE_NOTES.md`](V20_RELEASE_NOTES.md). **Unchanged and still true: no market-data or AI provider has been verified
> against a live endpoint, and no real-market model-evaluation results exist.**
>
> ## V19 notice (still applies)
> V19 re-audited V18 against its own code and fixed 12 defects (full list with tests in [`docs/V19_FINAL_AUDIT.md`](V19_FINAL_AUDIT.md)),
> most importantly: a stale quote could be re-labelled `unverified` after caching (and then traded in paper mode), checkpoints did not check
> library versions, unfinished sessions were still used by the classic flow, `/api/signal` and `/api/backtest` were synchronous, and the UI
> printed `[object HTMLSpanElement]` for cached quotes. **Still true: no market-data or AI provider has been verified against a live
> endpoint** (no network/credentials in the build environment), and no real-market model-evaluation results exist -- use
> `scripts/verify_providers.py` and `scripts/evaluate_universe.py` with your own access.
>
> ## V18 notice (still applies)
> V18 corrects methodological and compatibility problems found in V17 (prediction-interval calibration, checkpoint provenance,
> a Yahoo/TensorFlow import-order failure, the dependency lock, legacy exchange routing, background jobs, accessibility).
> **See [`docs/V18_CHANGES.md`](V18_CHANGES.md)** for the verification matrix. In short: tests and a real-browser audit
> were run; **no market-data or AI provider was verified against a live endpoint** (the build environment had no network access
> to them and no credentials) -- run `python scripts/verify_providers.py` with your own keys to verify them.
>
> ## V17 notice (still applies)
> This version adds a quote/freshness layer, a background forecast service, a baseline-aware evaluation,
> a free-tier-first AI provider layer, and a new workstation UI at `/`. **See [`docs/V17_CHANGES.md`](V17_CHANGES.md)**
> for what changed, what was verified (and what could not be), the methodology, and known limitations.
>
> Corrections to earlier statements in this README:
> * The "12 runs across 4 synthetic regimes" comparison of price vs. return targets (LSTM section) used **synthetic
>   data**. It is an engineering heuristic, not evidence about real markets.
> * `sample_outputs/` (charts from a synthetic-data run) was removed: it was not real market output.
> * The default Gemini model `gemini-2.0-flash` was shut down by Google on 2026-06-01 -- the cause of the old 404s.
> * LLMs no longer carry a fixed 20% weight in the numerical price (`LLM_PANEL_WEIGHT` now defaults to 0).
> * Test count history: 380 (V18), 442 (V19), 545 (V20); see "Running the tests".
> * Nothing in this build was verified against live Yahoo/Upstox/Groww/AI-provider endpoints (the development
>   sandbox could not reach them). Provider behaviour is covered by mocked tests plus opt-in live checks you run yourself.


