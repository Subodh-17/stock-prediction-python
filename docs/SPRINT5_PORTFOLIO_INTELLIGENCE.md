# Sprint 5 — Portfolio Intelligence & Risk Analytics

Read-only analytics of the **paper (simulated) portfolio**: holdings, totals, allocation and concentration, hypothetical
risk of today's portfolio, benchmark comparison, and actual performance when the trade log allows it.

Code: `portfolio_analytics.py`; route `GET /api/v2/portfolio/analytics` in `webapp/api_v2.py`; view
`VIEWS.intelligence` in `webapp/static/ws.js` (mirrored to `public/static/ws.js`). Tests:
`tests/test_portfolio_analytics.py` (35), `tests/test_portfolio_intelligence_e2e.py` (8).

Nothing in this sprint can place, change or cancel an order, alter the paper portfolio or contact a broker. All figures
are descriptive. **They are not investment advice and not forecasts.**

## 1. Architecture

```
GET /api/v2/portfolio/analytics?benchmark=auto|none|^NSEI|^BSESN|^NSEBANK|^GSPC|^IXIC&rf=0..20
  -> parse_params (strict) -> per-IP rate limit -> get_analytics (60 s cache + de-duplication)
     -> read_paper_state()           parses the portfolio file; never creates or rewrites it (no PaperBroker)
     -> holdings_snapshot()          MarketDataService.get_quote per holding (existing quote cache), <= 30 holdings
     -> totals() / allocation()
     -> trade_log.read_all_trades() -> reconcile()          read-only
     -> load_histories()             screener.load_completed_bars: shared 1-year daily cache, download budget,
                                     3 downloads in flight process-wide, still-forming bar excluded
     -> hypothetical_risk() / benchmark_compare() / actual_performance()
```

Existing endpoints were not changed: `/api/v2/portfolio` (Portfolio & Paper page) and `/api/v2/risk` (Risk &
Exposure page) keep their response shapes. The new view links to and from both pages.

### Existing data and its limits (found in the preflight)

| Source | Contains | Limitation |
|---|---|---|
| Paper portfolio file (`PAPER_PORTFOLIO_PATH`) | `cash`, `holdings` {symbol: qty}, `avg_price` (average-cost method) | No currency, no history, no realised P&L |
| Trade log (`TRADE_LOG_PATH`, CSV) | timestamp (local time, no zone), ticker, side, mode (paper/live), status, quantity, price (4 dp) | Shared by paper and live; **resets are not logged**; may be incomplete (failed audit write, other portfolio file) |
| Quotes | price, previous close, currency, freshness | Usually delayed; freshness shown per holding |
| Daily history | split/dividend-adjusted completed closes, 1 year | Adjusted closes differ slightly from traded prices around dividends; splits are not reflected in old quantities |

The pre-existing `/api/v2/risk` computes weights against an equity figure that leaves out holdings without a quote, and
adds holdings in different currencies; Portfolio Intelligence does neither (see §2). `/api/v2/risk` itself is unchanged
for compatibility.

## 2. Metric contract

Quality: **exact** = arithmetic on stored data; **market** = depends on a quote (freshness shown); **estimate** =
statistical estimate from history; **unavailable** = not shown, with the reason. Missing data is never treated as zero.

| Metric | Formula | Source | Window | Missing data | Quality |
|---|---|---|---|---|---|
| Quantity, average cost | as stored | paper file | now | — | exact |
| Cost basis | qty × avg cost | paper file | now | no avg cost → unavailable | exact |
| Market value | qty × price | quote | now | no usable quote (unavailable/stale/≤0) → unavailable | market |
| Unrealised P&L | market value − cost basis | both | now | either missing → unavailable | market |
| Day change | qty × (price − previous close) | quote | quote's session | no previous close → unavailable | market |
| Totals (equity, invested, cost, unrealised, day change) | sums; equity = cash + invested | above | now | any holding unpriced, holdings in >1 currency, or >30 holdings → **whole total unavailable** (never a partial sum) | market |
| Weight | market value ÷ equity (cash included) | totals | now | totals unavailable → unavailable | market |
| Top 3 / top 5 | sum of the 3/5 largest weights | weights | now | as above | market |
| HHI | Σ wᵢ² over **invested** weights (holdings only) | weights | now | no holdings → n/a | market |
| Effective holdings | 1 ÷ HHI | HHI | now | — | market |
| Sector | — | not supplied reliably by the provider | — | **always unavailable**; nothing inferred | unavailable |
| Market / exchange breakdown | sum of weights by symbol's exchange | instrument resolver | now | — | market |
| Hypothetical daily return | r_p,t = Σ wᵢ rᵢ,t (w = today's weights of equity, cash earns 0, rebalanced daily) | daily closes | ≤ 1 year, dates common to all holdings | any holding without history → unavailable; < 60 aligned returns → unavailable | estimate |
| Annualised volatility | std(r, ddof=1) × √252 | r_p | as above | ≥ 60 obs | estimate |
| Downside deviation | √(mean(min(r, 0)²)) × √252, target 0 | r_p | as above | ≥ 60 obs | estimate |
| Sharpe | (mean(r) − rf/252) ÷ std(r) × √252; rf = requested annual % (default `PORTFOLIO_RISK_FREE_RATE_ANNUAL_PCT` = 0) | r_p | as above | std = 0 → undefined | estimate |
| Annualised return | (Π(1+r))^(252/n) − 1 | r_p | as above | ≥ 60 obs | estimate |
| Max drawdown, duration | W₀ = 1, W_t = Π(1+r); dd = W/max(W) − 1; min dd; longest run below a previous peak; peak, trough, recovery dates | r_p | as above | — | estimate |
| Per-holding volatility, downside deviation, drawdown | as above on rᵢ | closes | as above | — | estimate |
| Correlation | Pearson on aligned rᵢ | closes | as above | zero variance → n/a | estimate |
| Risk contribution | Σ = annualised sample covariance (ddof=1); σ_p = √(wᵀΣw); RCᵢ = wᵢ(Σw)ᵢ/σ_p; shown as RCᵢ/σ_p (sums to 100%) | closes | as above | σ_p = 0 → unavailable | estimate |
| Benchmark cumulative returns | Wp/Wp₀ − 1 and B/B₀ − 1 from the first common date | r_p, index closes | common dates | < 60 common returns → unavailable | estimate |
| Excess | portfolio − benchmark cumulative return (percentage points) | above | common dates | — | estimate |
| Beta, correlation, tracking error | cov(rp, rb)/var(rb); Pearson; std(rp − rb) × √252 | above | common dates | var(rb) = 0 → undefined | estimate |
| Relative drawdown | max drawdown of Wp/Wb | above | common dates | — | estimate |
| Actual equity curve | E_d = cash_d + Σ qty_d × close_d; E_start = implied cash before the first fill | reconciled trade log + closes | from the first fill in the reconciled window | a held symbol without a close on d → date skipped (counted) | estimate (closes) |
| Actual daily / cumulative return | r_d = E_d/E_prev − 1 (time-weighted; no cash flows in the window) | above | as above | — | estimate |
| Monthly returns | Π(1+r_d) − 1 per calendar month | above | as above | — | estimate |
| Realised P&L | Σ (sell price − average cost) × qty (average-cost method, as the paper broker) | reconciled trade log | reconciled window | not reconciled → unavailable | exact |
| Total P&L now | equity now (quotes) − start equity | totals + reconciliation | reconciled window | either missing → unavailable | market |

Assumptions: 252 trading days per year; simple daily returns; annual risk-free rate as entered (0% by default, the same
convention as `BACKTEST_RISK_FREE_RATE_ANNUAL_PCT`); minimum 60 aligned daily observations for every statistic; paper
cash has no currency and is counted in the holdings' currency (totals are not shown when holdings are in more than one
currency — no conversion is done).

### Cash flows, resets and the reconciliation rule

The paper broker has no deposits or withdrawals; the only external change is a **reset**, which is not logged. A return
computed across a reset would use a wrong denominator, so the actual history is used only when it is provably
consistent with today's state:

1. Only `mode = paper`, `status = FILLED`, BUY/SELL rows are used (live, blocked, rejected rows are ignored); at most the
   newest 20,000 rows.
2. The window is the **shortest** suffix of fills that, replayed from no holdings, reproduces today's quantities exactly
   (i.e. it starts after the last moment the portfolio could have been empty, where a reset could have happened).
3. The implied start cash = cash now + buys − sells + trading costs in the window; replaying must never take cash below
   zero. The cost of a fill is the difference between its logged `order_value` and quantity × price; it is 0 for rows
   written before costs existed. Costs lower the realised P&L.
4. The replayed average costs must equal the stored ones.

Anything else → `inconsistent` (with the reason), `flat` (no holdings now), `no_trades`, or `log_unavailable`; the
Performance tab then shows the reason and the Risk tab's hypothetical analysis instead. Trades are assigned to the local
calendar date of their timestamp and applied at that date's close.

### Calendars and look-ahead

Prices are aligned on dates on which **every** series traded (inner join); returns are computed from the aligned prices,
so each return spans the same interval for every asset even when one market had a holiday. Nothing is forward-filled or
interpolated. A bar whose session is still trading is excluded (`chart_data.last_bar_partial`). The hypothetical risk
uses today's weights (known now) on past returns; it is an ex-ante risk estimate, not a backtest of decisions.

### Concentration warnings (transparent thresholds, not a score)

Largest holding > 25% of equity; three largest > 60% (only with more than three holdings); HHI > 0.25 (fewer than about
four equal positions); a single holding; cash > 80% (portfolio-level risk then mostly reflects cash). No composite risk
score is computed.

## 3. API

`GET /api/v2/portfolio/analytics` — read-only, GET only, rate limited per IP (`WEBAPP_EXPENSIVE_RPM`), query string ≤ 200
bytes, only `benchmark` (`auto` (default: NIFTY 50 for an all-Indian portfolio, S&P 500 for all-US, none if mixed),
`none`, or a preset) and `rf` (annual %, 0–20). `400 invalid_input` otherwise (no data is fetched).

Response: `available` (+ `reason`), `kind`, `generated_at`, `read_only`, `disclaimer`, `rf_annual_pct`,
`trading_days_per_year`, `min_observations`, `holdings[]` (symbol, exchange, market, currency, timezone, quantity, avg_cost,
cost_basis, price, market_value, unrealized_pnl/pct, day_change/pct, quote{freshness, source_ts, provider, from_cache,
error}), `not_analysed[]`, `totals`, `allocation` (positions, by_market, by_exchange, concentration, warnings,
thresholds, sector), `risk` (window, statistics, drawdown{…, series}, holdings[], correlation, equity_curve), `benchmark`,
`benchmark_choice`, `benchmark_used`, `performance` (status, window, start_equity, realized_pnl, cumulative_return_pct,
equity_curve, monthly_returns, drawdown, total_pnl_now, risk, benchmark), `data` (provider, timeframe, lookback,
bar_basis, latest_bars, history_problems, downloads, cache_hits), `duration_ms`, `from_cache`.

## 4. Frontend

`#/intelligence` (rail: *Portfolio Intelligence*, shortcut `g i`), tabs Overview · Allocation · Risk · Benchmark ·
Performance · Methodology (WAI-ARIA tabs: arrow keys, Home/End; the chosen tab is remembered). Benchmark selector and
risk-free-rate input (validated in the browser and on the server). One request per load; `aria-busy` while loading.
Charts use the existing canvas `lineChart` (hover readout, legend, data table). Every unavailable figure shows "—" or a
note with the reason; missing or unusable quotes are listed. Dark/light themes; no horizontal overflow at 390 px.

## 5. Security and safety

Read-only by construction: the module never constructs a `PaperBroker` (whose constructor can create a missing portfolio
file), never imports order, ledger, executor or AI code, and only reads the trade log (a test scans the source for these).
Tests assert the portfolio file bytes are unchanged, a missing portfolio/trade log is not created, the route is GET-only,
and the page sends no state-changing request. Inputs are whitelisted and bounded; provider error text is sanitised
(secrets, key-value tokens, file paths); rendering uses `textContent` only; CSP unchanged; no new dependency, paid API or
AI call.

## 6. Performance (offline probe, 200 ms simulated provider latency)

| Case | Downloads | Time |
|---|---|---|
| 30 holdings + benchmark, cold | 31 (≤ 3 in flight) | ~2.7 s |
| Identical request within 60 s | 0 | ~1 ms (cache) |
| 5 identical concurrent requests | computed once | — |
| 40 holdings (over the limit; totals unavailable) | 0 (nothing usable to download) | ~30 ms |

Payload ~15 KB (no risk section) to ~70 KB (30 holdings with a 30×30 correlation matrix and 1-year series).

## 7. Testing

`tests/test_portfolio_analytics.py`: volatility, downside deviation, Sharpe, annualised and cumulative return against
explicit loops; drawdown peak/trough/recovery/duration by hand; beta against `np.polyfit`, correlation against
`np.corrcoef`, tracking error; risk contributions against an explicit sample covariance (sum = σ_p, single asset = 100%,
zero variance); calendar alignment; exact cost basis, P&L and day change; concentration (HHI, effective N, top 3/5) and
every warning; mixed currencies, missing and invalid quotes (no partial totals); empty portfolio, zero equity, no
portfolio file (not created); short and missing history; different trading calendars; still-forming bar excluded;
benchmark choice and statistics; reconciliation success (equity curve, realised/total P&L, monthly compounding,
drawdown) and every failure mode (no trades, flat, incomplete log, average-cost mismatch, negative cash, unreadable
row); dates without a close skipped, not filled; API caching and invalidation, parameter validation, rate limiting,
GET-only, read-only source scan, bounded downloads beyond the holding limit.
`tests/test_portfolio_intelligence_e2e.py`: empty state, overview totals, keyboard tab navigation, every tab, benchmark
and risk-free controls (invalid input sends nothing), mixed currencies and missing quotes, reconciled performance,
error state, phone layout in dark and light, no console errors and no non-GET requests.

## 8. Known limitations

- Paper portfolio only; real broker holdings are not analysed.
- No currency conversion: portfolios holding more than one currency get per-holding figures only.
- Sector allocation is unavailable (no reliable source).
- Actual performance exists only for the window since the last point the portfolio could have been empty and only when
  the trade log reconciles; most paper portfolios that were reset or traded outside the web app will show the reason
  instead. Trade dates use the server's local date; closes are adjusted for dividends/splits.
- Hypothetical risk assumes today's weights and daily rebalancing; it is an estimate from one year of history and says
  nothing certain about the future. Index benchmarks exclude dividends.
- Up to 30 holdings are analysed; up to 31 history downloads per uncached request.
