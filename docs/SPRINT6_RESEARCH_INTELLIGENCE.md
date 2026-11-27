# Sprint 6 — Research Intelligence & Decision Support

A research workspace for one instrument at a time (`#/workspace`, shortcut `g t`). It holds two kinds of content:

- **Provider data (read-only):** fundamentals and technical context. Every figure states its period, basis, source and
  retrieval time.
- **Your research (user-entered):** notes, structured theses and snapshots, saved on this server.

The workspace records your reasoning and the evidence for it. It does **not** rank or score instruments, recommend
anything, forecast, or place, change or cancel an order. It never declares a thesis correct or incorrect.

## 1. Architecture

| Piece | Role |
|---|---|
| `fundamentals.py` | Fetches fundamentals from the existing Yahoo provider (yfinance; no key, no new dependency). Normalises them to the metric contract (§4). Caches them, uses single-flight per instrument, and limits how many provider calls run at once. |
| `research_store.py` | Stores notes, theses with field-level revision history, snapshots and the activity log as one JSON document. Uses the shared `json_store`: atomic writes, locks, `.bak`, recover. |
| `research_workspace.py` | Technical context from the screener's shared completed-daily-bar path. Also builds snapshots, the watchlist research summary and the comparison. |
| `webapp/api_v2.py` | `/api/v2/research/*` routes (§7). |
| `webapp/static/ws.js` / `ws.css` (mirrored byte-for-byte to `public/static/`) | `VIEWS.workspace` (tabs: Summary, Fundamentals, Technical, Notes, Thesis, History, Compare); a Research column in Watchlists; a link from Instrument Research. |

Reuse, not duplication:

- **Daily bars:** the same path as the screener and alerts (`screener.load_completed_bars`). That path provides the
  shared chart cache, a per-request download budget, at most 3 downloads in flight, and completed bars only.
- **Indicator values:** come from `screener.evaluate`, so a symbol shows the same SMA, RSI and Bollinger values
  everywhere.
- **Chart:** the price chart is the existing `lineChart`, and the full interactive chart stays in Instrument Research.
- **UI patterns:** the tabs follow the Portfolio Intelligence WAI-ARIA pattern.
- **Storage:** the store uses `json_store` like watchlists, presets and alerts, and is included in the workstation
  backup.

Separation from trading: none of the new modules imports a broker, the paper broker, the order ledger, the trade executor or
the AI providers (enforced by a source-scan test). No route reads or writes the paper portfolio or trade log (tested:
those files are never created by research requests).

## 2. Providers and data availability

All data comes from **Yahoo Finance through yfinance 1.7** (unofficial, free, no key), the provider the app already uses.
No paid API and no new key were added.

**Basis of this matrix:**

- a live read-only probe of 8 symbols on 2026-11-27: AAPL, RELIANCE.NS, HDFCBANK.NS, RIVN, SPY, ^NSEI, VOD.L and an
  unknown ticker;
- a second live check of the normaliser on AAPL, VOD.L, HDFCBANK.NS, RIVN, SPY, ^NSEI and the unknown ticker;
- raw probe output: `_PORTFOLIO_QUALITY_PROGRAM/evidence/research_fundamentals_probe_2026-11-27.json`.

**Shared properties of every row below:**

- **Reliability:** unofficial and best-effort. Yahoo can rate-limit, change fields, or restate figures.
- **Cache strategy:** 12 h, except daily bars, which use the existing history cache (§9).
- **Missing data:** shown as unavailable, with the reason. Nothing is estimated, and missing values are never treated
  as zero.

| Field group | Source call | Coverage seen | Update frequency | Historical or current | Known limitations |
|---|---|---|---|---|---|
| Company profile (name, exchange, sector, industry, country, currencies, summary) | `Ticker.info` | Equities: complete. ETFs: no sector or industry. Indices: name and currency only. Unknown ticker: empty. | Rarely changes | Current | Sector and industry are Yahoo's own classification. |
| Market capitalisation, shares outstanding | `Ticker.info` | Equities. Absent for ETFs and indices. | Moves with price | Current | Reported in the major currency (GBP for a GBp listing; checked against shares × price for VOD.L). Multi-class companies may be inconsistent. |
| Revenue, gross profit, operating income, net income, diluted EPS, EBITDA | `get_income_stmt(freq=trailing/yearly/quarterly)` | Most equities. Banks have no gross-profit or operating-income line. Quarterly frames can be stale (HDFCBANK.NS ended 2025-06-30) or have gaps (RELIANCE.NS). Some trailing frames lack EPS. | Quarterly (provider lag varies) | Historical periods, current values (restated) | Banks are shown as unavailable, never 0. A missing trailing EPS falls back to the provider's own trailing EPS, labelled. |
| Total assets, liabilities, cash, debt, equity | `get_balance_sheet(freq=quarterly/yearly)` | Most equities. Quarterly is sometimes semi-annual (India, UK). | Quarterly or semi-annual | Point in time | The newest of the quarterly and annual frames is used and its date shown. |
| Operating cash flow, capital expenditure, free cash flow | `get_cashflow(freq=trailing/yearly)` | Most equities. Quarterly cash flow was empty for every non-US sample, so it is not used. | Quarterly | Historical periods | Free cash flow is computed (operating cash flow + capex) when no provider row exists, and labelled. |
| Valuation (P/E, P/B, P/S, EV, EV/EBITDA) | **Computed here** from market cap and statements | Equities with matching currencies | With price and statements | Current price over a stated period | Withheld when trading and reporting currencies differ (§4). Not meaningful on a zero or negative denominator. |
| Forward P/E | `Ticker.info.forwardPE` | Most large equities | Daily | Forward (analyst estimate) | Provider and analyst estimate; withheld on a currency mismatch. |
| Dividends and trailing yield | `history(period=5y, interval=1d, actions=True, auto_adjust=False)`: one call | Equities and ETFs | Daily | Historical events | Computed from one series, so dividends and price share units. The provider's own summary fields use mixed units (see below). |
| Indicated dividend yield, payout ratio | `Ticker.info` | Payers | Daily | Forward / TTM | Provider-computed and labelled as such. Indicated yield is withheld on a currency mismatch. |
| Splits and corporate actions | Same 5-year series; `info.lastSplitDate` / `lastSplitFactor` | Equities | On event | Historical events | Price history in the app is split- and dividend-adjusted (`auto_adjust=True`); splits are listed for transparency. |
| Reporting dates (period ends, last and next earnings) | Statement columns; `info.earningsTimestamp*` | Equities | Quarterly | Historical and forward | The next earnings date is a provider schedule or estimate. |
| Historical prices | Existing chart and screener history path | Equities, ETFs, indices | Daily | Historical (completed bars) | Indices report no volume. |

Two provider fields are not used because they conflict:

- **Dividend summary fields mix units:** in yfinance 1.7, `dividendYield` is already a percentage while
  `trailingAnnualDividendYield` is a fraction, and RELIANCE.NS reported 0.0 for the latter despite paying a dividend.
- **The provider's ratios mix currencies:** for VOD.L, Yahoo's P/S and P/B divide a GBP market cap by EUR statement
  figures with no conversion.

### 2a. When the company-summary service is unavailable (remediation, 2026-11-28)

`Ticker.info` reads Yahoo's `quoteSummary` and `v7/quote` services. Both require a cookie-and-crumb handshake; without
a valid crumb they answer **HTTP 401** ("Invalid Crumb" / "Unauthorized").

- **What yfinance does:** with its default `hide_exceptions=True`, yfinance only *logs* that error and returns `{}`.
- **What is unaffected:** the chart service (prices, dividends, splits, instrument metadata) and the
  fundamentals-timeseries service (statements, valuation measures) need no crumb.
- **Verified locally (2026-11-28):** with no cookie or crumb, the two summary services return 401 while chart and
  timeseries return 200.

This is the production failure seen on Render: every symbol showed "no company data" while technical data worked.
Before the fix, the app read an empty summary as an unknown ticker.

**Now:**

| Step | Behaviour |
|---|---|
| Classification | The HTTP status yfinance logged is captured for the current thread only. Only the status and Yahoo's error code/description are kept; never URLs, cookies or crumbs. The summary is classified as `ok`, `not_found` (404), `unauthorized` (401/403), `rate_limited` (429), `server_error` (5xx), `http_error`, `network_error`, `parse_error` or `empty`. |
| Unknown ticker | Decided by the chart service, not by an empty summary. **No data** is reported only when the chart service also has no price history and returned no error. If the chart service fails too, the response is a **502 `data_unavailable`** that says which service failed. |
| Fallback (equities) | Statements as usual. Market capitalisation comes from the provider's valuation-measures series with **its date**; cross-checked live as close × shares on that date, exact for 5 of 6 equities and within 0.36% for SHEL.L. The reporting currency comes from one bounded request for the currency code on the most recent statement values; when it is missing or mixed, ratios are withheld. Name, exchange, type and trading currency come from chart metadata. |
| Not substituted | Sector, industry, country, business summary, shares outstanding, forward P/E, payout ratio, indicated dividend yield, earnings dates and fund facts are shown as unavailable, with the summary failure as the reason. Forward P/E is not taken from valuation measures because the two disagreed in a live check (RELIANCE.NS: 24.6 vs 18.7). |
| Caching | A fallback result is cached for `FUNDAMENTALS_DEGRADED_TTL_SECONDS` (30 min) instead of 12 h, so the full summary is retried sooner. |
| Visibility | A warning on the page states the failure and what is missing. The response carries `diagnostics` (`summary_service`, `http_status`, `fallback`, the requested parts). The server logs one sanitised line per fetch. |

**Live validation of the 8 audit symbols** (AAPL, MSFT, RELIANCE.NS, TCS.NS, SHEL.L, AZN.L, SPY, QQQ), both normally
and with yfinance's crumb step disabled (the Render condition): all 8 return data in both modes. Statement figures and
trailing dividend yields are identical between modes. Evidence:
`_PORTFOLIO_QUALITY_PROGRAM/evidence/remediation_8symbol_validation.json` and `remediation_mcap_crosscheck.json`.

### 2b. Fund facts

| Field | Source and units | Coverage |
|---|---|---|
| **Expense ratio (net)** | `info.netExpenseRatio`, already a percentage: SPY 0.0945, VOO 0.03, GLD 0.4 (checked against the funds' published ratios in the 2026-11-28 probe of 10 funds). Values outside 0–5% are not shown. | US and European ETFs, mutual funds |
| **Total assets (fund)** | `info.totalAssets`, in the fund's currency | US-listed funds only; not shown for minor-unit listings (unit unverified) |

Neither field carries an as-of date, and the page says so. NIFTYBEES.NS is classified by Yahoo as an equity, so it has
no fund facts. Both fields need the summary service, so they are unavailable in fallback mode.

## 3. Units, currencies and periods

**Units:**

| Unit | Meaning |
|---|---|
| `money` | Value in the stated currency (statement currency, or market currency for market cap and EV) |
| `per_share` | Value per share in a currency |
| `percent` | Already × 100 |
| `ratio` | Shown with a `×` |
| `shares`, `date`, `text` | As named |

**Currencies:** minor-unit listings are normalised for market values: GBp/GBX → GBP, ZAc → ZAR, ILA → ILS. Only GBp
was verified live. No FX conversion is applied anywhere.

**Bases:**

| Basis | Meaning |
|---|---|
| `ttm` | Trailing 12 months, the provider's trailing statement |
| `annual` | Fiscal year |
| `quarterly` | Quarter |
| `point_in_time` | Balance-sheet date |
| `current` | Market value now |
| `forward` | Analyst estimate or provider schedule |
| `profile` | Descriptive information |

Every figure carries its `period_end`.

**Income figures:**

- TTM is used when available; otherwise the latest fiscal year is used, with a warning.
- Margins use numerator and denominator from the **same statement and period**.

**Growth:**

- Fiscal-year growth needs two annual periods 330–400 days apart.
- Quarterly YoY growth needs a quarter 350–380 days earlier.
- Missing or non-consecutive periods are **never bridged**.

**Staleness warnings:**

| Statement | Warned when the latest period ends more than |
|---|---|
| Trailing or quarterly | 200 days ago |
| Annual | 550 days ago |
| Balance sheet | 200 days ago if quarterly, 550 days ago if annual |

A warning is also shown when the quarterly frame ends earlier than the TTM frame.

## 4. Metric contract

Each metric is `{id, label, value, unit, currency, basis, period_end, source, kind, formula, status, reason, note}`.

**`kind`** says where the number comes from:

| Value | Meaning |
|---|---|
| `reported` | A statement or summary value |
| `computed` | Calculated here from the formula shown |
| `provider_computed` | The provider's own calculation |
| `provider_estimate` | An analyst estimate |

**`status`:**

| Value | Meaning |
|---|---|
| `ok` | A value is shown (a reported zero stays zero) |
| `unavailable` | Not returned (with the reason, e.g. "no gross-profit line (common for banks …)") |
| `not_meaningful` | Denominator ≤ 0 (negative earnings, negative equity, zero revenue, a negative prior period for growth) |
| `withheld` | The trading and reporting currencies differ, or the reporting currency is not stated |

Value is `null` for every status except `ok`.

**Computed metrics:**

| Metric | Formula | Not meaningful when |
|---|---|---|
| Gross / operating / net margin | line ÷ revenue (same statement, same period) | revenue ≤ 0 |
| P/E (trailing) | market cap ÷ net income to common (TTM) | net income ≤ 0 |
| P/B | market cap ÷ shareholders' equity (latest balance sheet) | equity ≤ 0 |
| P/S (trailing) | market cap ÷ revenue (TTM) | revenue ≤ 0 |
| Enterprise value | market cap + total debt − cash and short-term investments | — (withheld on currency mismatch) |
| EV/EBITDA (trailing) | EV ÷ EBITDA (TTM) | EBITDA ≤ 0 |
| Revenue / EPS growth | value(period) ÷ value(year-earlier period) − 1 | earlier value ≤ 0 |
| Trailing dividends | sum of dividends with ex-date in the 365 days before the last bar of the series | — (0 with "no dividend events" note) |
| Trailing dividend yield | trailing dividends ÷ close on the last bar (same series, same currency) | — |
| Free cash flow (fallback) | operating cash flow + capital expenditure (capex is negative) | — |

No composite score exists, and no metric is described as making a stock under- or overvalued. Funds show only the
profile and trailing distributions; indices show only the profile.

## 5. Technical context (rule-based)

The window is about one year of **completed** daily bars (`screener.LOOKBACK`). A still-forming bar is excluded, and the
page says so. Prices are adjusted.

**Values shown:**

- close and change;
- SMA 20, 50 and 200; EMA 20 and 50;
- RSI 14 (Wilder);
- Bollinger Bands (20, 2 population standard deviations) and %B;
- volatility: 20-day annualised, and over the whole window;
- relative volume over 20 bars;
- price change over 1, 3 and 6 months and the whole window;
- window high and low with their dates.

**Descriptions** are generated by fixed rules (`research_workspace.RULES`). The UI shows each rule next to its sentence:

| Rule | States |
|---|---|
| Trend | close > SMA 50 > SMA 200 → uptrend; reverse order → downtrend; else mixed (the screener's definition) |
| RSI 14 | ≥ 70 "conventionally called overbought", ≤ 30 "oversold", else neutral |
| Bollinger | close above upper / below lower / inside (with %B) |
| Range | distance of the close from the window high and low |
| Volatility | 20-day vs whole window: > 1.25× elevated, < 0.8× subdued, else typical |
| Volume | last bar vs the prior 20 bars: ≥ 1.5× above average, ≤ 0.5× below, else typical |

The descriptions are not combined into a signal, and the page states that they are not signals, forecasts or advice.

## 6. Notes, theses, history and snapshots (storage)

**Notes:**

- **Fields:** symbol (canonical, as in watchlists: `NSE:TCS`, `AAPL`, `VOD.L`); optional title (≤ 120 characters);
  body (1–5000 characters, multi-line); up to 8 tags.
- **Timestamps:** created, updated, edit count.
- **Edits:** the last 3 earlier versions are kept, so an accidental edit can be read back.
- **Search:** case-insensitive substring match over title, body, tags and symbol, for one symbol or all symbols.
- **Export:** Markdown download.

**Theses:**

- **Core fields:** title, stance (bullish / bearish / neutral) and status (open / under review / invalidated / closed).
- **Text fields:** summary (≤ 4000 characters) and time horizon (free text).
- **Confidence:** optional, 1–5, the user's own label. The UI says it is "not a probability".
- **Lists:** supporting evidence, risks, catalysts, assumptions, invalidation criteria and research sources, each up to
  20 items of ≤ 500 characters.
- **Evidence items:** `{text, source}`. An item without a source is shown as "Your view, unsourced"; one with a source
  shows "Source: …". This keeps opinions apart from cited facts.
- **Multiple theses per symbol** are kept (e.g. a bull case and a bear case), up to 20 per symbol and 200 in total.
- **Revisions:** every change records a revision with field-level `{from, to}`. The last 50 are kept; older ones are
  pruned and counted.
- **Status** changes only when the user changes it.

**History and snapshots:**

- **History** is an append-only activity log per symbol: notes added, edited or deleted (a deletion keeps only the
  title); thesis created, revised, status changed or deleted; snapshot saved or deleted. Up to 2000 entries are kept
  (oldest pruned and counted), plus the thesis revisions.
- **Snapshots** are built **on the server** from what the provider returns at that moment; a client cannot submit
  snapshot data. Each snapshot stores a fixed set of fundamentals and technical values with their retrieval time, and
  is labelled: "not a reconstruction of what was known on any earlier date, and the provider may have restated figures
  since". Provider failures are recorded inside the snapshot instead of being filled in.
- **Kept apart:**
  - current provider data (Fundamentals and Technical tabs);
  - actual historical market data (the daily bars);
  - your historical notes and thesis revisions (History);
  - snapshots: what the provider returned on a date.

**Storage:**

- **Location:** `config.RESEARCH_PATH` (default `.research.json` in `WORKSTATION_DATA_DIR`; gitignored). It is copied
  from the old location on first use, as for the other stores.
- **Write safety:**
  - every edit or delete must send the item revision (missing → 400, stale → 409);
  - nothing is overwritten silently;
  - an unsaved note draft is kept in the browser until it is saved;
  - on a 409 the typed text stays in the form.
- **Bounds:**
  - per field and per item count;
  - the whole document is capped at `RESEARCH_MAX_BYTES` (1 MB). A write past the cap is refused with 413
    `storage_full`, and the file is unchanged.
- **Concurrency:** process lock plus OS lock; parallel writes are tested.
- **Corruption:** an unreadable file is never overwritten (503 `state_unreadable`). Recover moves it aside, restores
  `.bak` if valid, otherwise starts fresh.
- **Backup:** the research document is part of **Settings → Download backup** and Restore. The restore route alone
  accepts bodies up to 2.2 MB; every other route keeps the 256 KB cap. The research document is validated, including
  its size, before anything is replaced.
- **Durability:** on the Render free plan the disk is reset on every deploy, restart or idle spin-down, so
  **research notes are not durable in production**. The workspace and Settings show the server's durability notice.
  Download a backup before a deploy and restore it afterwards. A paid instance with a persistent disk
  (`WORKSTATION_DATA_DIR=/var/data`, `WORKSTATION_STORAGE_DURABLE=true`) needs no code change.
- **Unchanged:** existing portfolio, broker and other workstation data is not migrated, read or modified.

## 7. API (`/api/v2`)

| Method | Path | Notes |
|---|---|---|
| GET | `/research/capabilities` | Limits, technical rules, cache period, storage durability (no paths) |
| GET | `/research/fundamentals?symbol=&refresh=1` | Metric contract (§4). Cached answers are not rate limited; uncached ones use the per-IP expensive limit. Errors: 400 invalid symbol, 429 rate limited (per IP or provider), 502 provider error. Unknown ticker: 200 with `status: no_data`. |
| GET | `/research/technical?symbol=` | Technical context (§5); rate limited only when the daily bars are not cached |
| GET | `/research/summary?symbols=a,b,…` | ≤ 50 symbols. Research status from the store and fundamentals **only if cached**; never contacts the provider |
| GET | `/research/compare?symbols=a,b[,c,d]` | 2–4 distinct symbols; separate per-IP limit (half the expensive limit); 40 s deadline |
| GET / POST | `/research/notes?symbol=&q=&limit=` / `{symbol, title?, body, tags?}` | List/search; create (201). Body ≤ 64 KB |
| GET / PUT / DELETE | `/research/notes/<id>[?versions=1]` / `{title?, body?, tags?, revision}` / `?revision=` | Read, edit, delete |
| GET / POST | `/research/theses?symbol=` / `{symbol, title, stance?, status?, summary?, time_horizon?, confidence?, evidence?, risks?, catalysts?, assumptions?, invalidation?, sources?}` | List (active first); create (201). Body ≤ 240 KB |
| GET / PUT / DELETE | `/research/theses/<id>` / `{…fields, revision}` / `?revision=` | Read with revision history; edit; delete |
| GET | `/research/history?symbol=&limit=` | Activity, thesis revisions, snapshot list |
| POST / GET / DELETE | `/research/snapshots` `{symbol, label?}` / `/research/snapshots/<id>` | Server-built snapshot (rate limited); read; delete |
| GET | `/research/export.md?symbol=` | Markdown download (`attachment`, `nosniff`) |
| POST | `/research/recover` | Recover an unreadable research file |

**Shared behaviour:**

- **Writes:** CSRF token and same-origin check (`state_changing`), plus a per-IP write limit (120 per minute).
- **Unknown JSON fields:** 400.
- **Store errors:** mapped to their status: 400, 404, 409, 413, 500 or 503.
- **Responses:** `Cache-Control: no-store`.
- **Provider error text:** redacted of secrets and paths, and truncated.
- **Query strings:** ≤ 300 bytes on provider routes.

## 8. UI

`#/workspace` **Research Workspace** (rail: Market Data group; shortcut `g t`).

**Overall:**

- **Symbol:** a symbol box and the global symbol search both select the symbol.
- **Tabs:** follow the WAI-ARIA tabs pattern (arrow keys, Home, End). The last tab is remembered.
- **Panel states:** each panel has loading (`aria-busy`), empty and error states.
- **Labels:** every section is labelled **Provider data** or **Your research**.

**Tabs:**

| Tab | Contents |
|---|---|
| Summary | Key figures with basis and period, research status, technical descriptions |
| Fundamentals | Every metric with value, basis, period, kind, formula, source and reason; warnings; corporate actions; refresh |
| Technical | Price chart with SMA 50/200 and Bollinger Bands (existing canvas chart with its data table); described states with each rule; indicator values; link to the full interactive chart |
| Notes | Editor with draft preservation and character count; search; all-symbols toggle; edit (with conflict handling); earlier versions; delete; Markdown export |
| Thesis | List and detail; structured editor (evidence as "statement \| source"); status buttons; revision history |
| History | Explanation of the four record types; activity timeline; snapshots (save, view, delete); thesis revisions |
| Compare | 2–4 symbols in entry order; grouped rows; per-cell basis and period; row flags for currency, period, basis and bar mismatches; "your research" row; no ranking or colouring by "better" |

**Elsewhere in the app:**

- **Watchlists:** a new **Research** column shows the active thesis (stance, status, title) or the note count, the date
  of the last research, and the sector and market cap only when already cached. It links into the workspace.
- **Instrument Research:** a link to the workspace.

**Rendering and layout:**

- All rendering uses `textContent` (no `innerHTML`). The CSP is unchanged.
- No horizontal page overflow at 390, 768 or 1440 px in light or dark theme (tested). The comparison table scrolls
  inside its own keyboard-focusable region.

## 9. Performance

Offline probe, 200 ms simulated latency on every provider call; results in
`_PORTFOLIO_QUALITY_PROGRAM/evidence/research_perf_probe.json`.

**How provider calls are bounded:**

- **Calls per equity:** up to 9 (the summary first, then 8 in parallel). An ETF needs 2; an index or unknown ticker
  needs 1.
- **Concurrency:** at most `FUNDAMENTALS_CONCURRENCY` (3) provider calls in flight process-wide.
- **Caching:** results are cached for 12 h. Failures are not retried for 2 minutes.
- **Duplicates:** concurrent identical requests share one fetch.
- **Daily bars:** technical context uses the existing history cache (shared with the chart, screener, alerts and
  Portfolio Intelligence), with at most one download per request.
- **Comparison:** reuses both caches. The watchlist research column reads only the local store and cache.

## 10. Security review

| Area | Handling |
|---|---|
| XSS | `textContent` only, so stored `<script>` / `onerror` payloads render as text. This is tested in the browser, for provider summaries too. Markdown export is an attachment with `nosniff`. |
| CSRF | Every non-GET research route requires the token; tested for each write route. |
| Input validation | Strict field sets, types, lengths and choices; control and format characters are rejected; symbols are validated without network access. |
| Path traversal | Ids must match `^[nts]_[a-z0-9]{6,24}$`. Paths come from configuration only; filenames in downloads are sanitised. |
| Data leakage | Errors carry no file paths (tested); provider errors are redacted. Capabilities show durability only. The backup has no portfolio, broker or secret data. |
| Request abuse | Per-IP limits on provider routes, snapshots, comparison and writes; body caps; 2–4 symbols to compare; ≤ 50 for the summary. |
| Unbounded storage | Per-field, per-item and per-document caps; pruning of revisions and activity is counted and disclosed. |
| Unbounded computation | Single-flight, caches, concurrency limits, comparison deadline. |
| Mutation | Provider-data routes are GET and never write the store. A thesis or note changes only through explicit user writes. |
| Trading isolation | No broker, order, ledger, paper-portfolio, trade-log or AI imports or calls (source-scan test); research requests create no portfolio or trade files (tested). |

## 11. Testing

| Suite | Tests | Coverage |
|---|---|---|
| `tests/test_research_workspace.py` | 85 (offline; fake tickers) | **Data:** missing statements, stale periods, invalid and unknown symbols, provider errors per part, rate limit with negative cache, currency mismatch and minor units, unknown reporting currency, period mismatch, negative earnings and equity, zero revenue and dividends, missing rows (bank), corporate actions, EPS fallback, funds and indices, cache and single-flight. **Notes:** CRUD, versions, conflicts, missing revision, parallel creates, validation, search, size and count limits, XSS-as-data, corruption and recovery, backup and restore. **Theses:** create, edit, status, history and pruning, multiple per symbol, invalid inputs, concurrency. **Other:** history, snapshots, technical rules and screener parity, comparison flags and limits, watchlist summary, every API route, CSRF, rate limits, body caps, export, trading isolation. |
| `tests/test_research_workspace_e2e.py` | 13 (Playwright) | Empty state and `g t`; tabs and keyboard; fundamentals; currency mismatch and ETF; technical chart and rules; notes create, XSS, edit conflict, search and delete; thesis create, status, history and snapshot; comparison flags without ranking; watchlist research column; error state; no overflow at 390 dark/light, 768 light and 1440 light. |

Changed existing tests (expected values only, with reasons in the commit):

- **Nav count:** 14 → 15 in two files (new view).
- **Backup expectations:** now include the `research` store, and the oversized-restore case was raised above the new
  2.2 MB restore cap so it still tests the size limit.

## 12a. Release procedure (frontend and backend)

| Host | How it deploys | Verification |
|---|---|---|
| **Render** (API and `webapp/`) | Automatically on every push to `main` (`render.yaml` `autoDeploy: true`; a GitHub deployment record per commit). On the free plan this resets the local disk, so back up first. | `scripts/verify_deploy_parity.py` compares `/static/ws.js` and `/static/ws.css` with the release commit's Git blobs. |
| **Vercel** (`public/`, `vercel.json`) | **Not connected to the repository.** No Vercel check or deployment record exists on any commit, so a push does not update it. It changes only when someone deploys. | Same script: `/`, `/static/ws.js`, `/static/ws.css` and `/static/theme-init.js`, plus `/api/v2/meta` through the `/api` rewrite. |

**Reliable options for Vercel** (the owner chooses one):

- **A — connect the repository once (recommended).** In the Vercel dashboard: project `stockpredictionpython` →
  Settings → Git → Connect `Subodh-17/stock_prediction_python`, production branch `main`, root directory `.`
  (`vercel.json` sets `outputDirectory: public`). Every push to `main` then deploys both hosts from the same commit.
- **B — deploy manually per release**, from an LF export of the release commit (not this CRLF Windows checkout, which
  would not match the Git bytes):

  ```bash
  git archive <sha> public vercel.json | tar -x -C <empty-dir>
  npx vercel deploy --prod --cwd <empty-dir>
  ```

Either way, a release is **live only when `python scripts/verify_deploy_parity.py --ref <sha>` prints "both hosts serve
this release"**. A Git push is not proof of deployment.

## 12. Known limitations

- **Provider:** Yahoo fundamentals are unofficial, can be stale, incomplete or restated, and are not verified against
  filings. Quarterly coverage outside the US is patchy.
- **Currencies:** no FX conversion. Ratios and indicated yield are withheld when the trading and reporting currencies
  differ, and comparison flags absolute amounts in different currencies. Of the minor-unit currencies, only GBp was
  verified.
- **Market cap:** taken from the provider. Multi-class share structures may be inconsistent.
- **Comparison periods:** fiscal-year growth compares different calendar periods across companies (flagged when the
  period ends differ by more than 100 days).
- **No point-in-time history:** snapshots record only what the provider returned when saved.
- **Single user, local file:** not durable on the Render free plan (download a backup), not shared between servers.
- **No full-text index:** search is a substring scan, which is fine at the 1 MB document cap.
- **Summary service on cloud hosts:** when Yahoo's company-summary service refuses the server (§2a), the profile
  fields it alone provides are unavailable and market cap is a few days old (dated). The fallback was validated by
  disabling the crumb step locally; production behaviour after deployment is verified separately (see the remediation
  report).
- **Production verification:** the Sprint 6 audit found Vercel still serving Sprint 5 (§12a). Production state is only
  established by the parity script and a live check after each deployment.
