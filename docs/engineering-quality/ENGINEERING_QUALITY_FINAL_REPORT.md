# Stock Prediction Python: final quality report

**Quality 68 → 75.5 of 100. AI slop 43 → 39.5** (lower is better). 8 findings fixed, 5 left. Critical left: 0. High left: 1.

| Dimension | Points | Before | After | Reason |
|---|---|---|---|---|
| Functional correctness | 20 | 13 | 16 | Limits, backtest and metrics were wrong in several places and are corrected. No model reliably beats "no change", and the app says so. |
| Security and privacy | 15 | 12 | 13 | Sign-in, request checks and rate limits are sound. The demo page gets its protective headers back. Live trading stays off. |
| Reliability and fault tolerance | 15 | 11 | 11.5 | Atomic saves, locks and readable errors. On the free host saved data does not survive, because there is no database. |
| Architecture and maintainability | 15 | 9.5 | 9.5 | Two forecasting stacks, two backtest engines and two web interfaces remain. The unused stack is off by default. |
| Test quality and verification | 15 | 12 | 13 | 2,029 tests, including browser tests. 32 cannot pass on this computer because one package is missing. |
| Performance and resources | 10 | 5.5 | 6.5 | Start-up went from 4.3 s to 2.0 s. The cold hosted sign-in page took 9.7 s. |
| Simplicity (little AI slop) | 5 | 2 | 2.5 | 47 unused imports removed. About 5,000 lines of model code that no page shows remain. |
| Documentation and operation | 5 | 3 | 3.5 | Every setting is listed, and the name no longer promises an ensemble. No licence. |
| **Total** | **100** | **68** | **75.5** | |

Both scores use the same scale. Allow about 5 points either way. The same reviewer fixed the code and scored it, so an outside check would add confidence.

## Hosting

**Operational with free-tier limitations.** The demo page and the sign-in page answer at stock-prediction-python.vercel.app. Forecasting is off there, saved data does not last, and the demo page lacks its protective headers until this branch is deployed. The address in the repository's "homepage" field is an old one that no longer works.

## Fixed

### S1. Risk limits ignored the other holdings (High, fixed)

- **Files:** trading/risk_manager.py, trading/trade_executor.py
- **Cause:** The portfolio value was cash plus the one share being bought.
- **Fix:** Position size, total exposure and daily loss use cash plus every holding.
- **Check:** tests/test_v29_portfolio_limits.py

### S2. Paper orders from the web page skipped the limits the page promised (Medium, fixed)

- **Files:** webapp/api_v2.py
- **Cause:** The route checked only the number of trades per day.
- **Fix:** The same limits now apply there.
- **Check:** tests/test_v29_portfolio_limits.py

### S3. One backtest paired prices from different days (Medium, fixed)

- **Files:** webapp/api_v2.py
- **Cause:** Entry dates were joined to closes of the target date.
- **Fix:** An entry is priced at the entry day's close.
- **Check:** tests/test_v29_portfolio_limits.py

### S4. The "ensemble" was one model (High, fixed)

- **Files:** config.py, webapp/static/ws.js, README.md
- **Cause:** Default weights give the LSTM everything.
- **Fix:** The page says when the result is the LSTM alone. The project is now called a research workstation.
- **Check:** tests/test_v29_portfolio_limits.py

### S5. Sortino ratio used the wrong spread (Low, fixed)

- **Files:** backtest.py
- **Cause:** Losing days were measured around their own average.
- **Fix:** Downside deviation over all days.
- **Check:** tests/test_phase_improvements.py

### S6. The demo page lost its protective headers (Medium, fixed)

- **Files:** vercel.json
- **Cause:** A hosting change replaced the file.
- **Fix:** Content policy and anti-framing headers are back in the file. The live page still lacks them until this is deployed.
- **Check:** tests/test_v24_vercel_headers.py

### S7. Slow start-up (Medium, fixed)

- **Files:** webapp/app.py, data_loader.py
- **Cause:** scikit-learn, SciPy and the chart library loaded before any page needed them.
- **Fix:** They load when a forecast or chart is made.
- **Check:** tests/test_startup_imports.py

### S8. About 5,000 lines of model code ran but were never shown (High, fixed)

- **Files:** models/
- **Cause:** A second forecasting stack was added and never connected to a page.
- **Fix:** It no longer runs on every forecast. The code is kept; deleting it is the owner's decision.
- **Check:** whole test suite

## Not fixed

### S9. Forecasts are off on the hosted site (High, blocked)

- **Files:** config.py, hosting plan
- **Cause:** TensorFlow does not fit the free plan.
- **Status:** By design under the no-cost rule. Forecasts work locally.

### S10. Saved data is lost on the hosted site (Medium, blocked)

- **Files:** hosting plan
- **Cause:** The free host has no lasting disk and no database is connected.
- **Status:** Needs the owner to connect a free database, and code to use it.

### S11. Currency text "USD" is fixed in some places (Low, open)

- **Files:** webapp/static/ws.js
- **Cause:** Written for US shares first.
- **Status:** Not changed.

### S12. The daily-loss limit starts counting at the first order of the day (Low, open)

- **Files:** trading/risk_manager.py
- **Cause:** No value is recorded when the market opens.
- **Status:** Marked in the code with the condition for changing it.

### S13. No licence (Medium, open)

- **Files:** repository root
- **Cause:** The owner has not chosen one.
- **Status:** Owner's decision.

## Remaining risks

S9 and S10 cannot be solved without a different host or a connected database.

## Tests

| Suite | Result |
|---|---|
| Whole test suite in five parts | 1,997 passed, 32 failed |
| Web app script (webapp/test_app.py) | 58 of 58 |

The 32 failures are the same before and after this work. All need the package astronomy-engine, which is listed in the requirements but not installed on this computer. They cover the optional astrology page, which is off by default. Forecast quality on future prices cannot be tested.

## Commits

- `b7fb05e` fix(paper,backtest,hosting): count the whole portfolio in limits, use real entry closes, restore demo headers
- `8536408` perf(web): start without loading scikit-learn, SciPy and matplotlib
- `bfe51e2` refactor: remove unused imports from the application code

40 files changed, 330 insertions(+), 122 deletions(-). The list of files: `git diff --stat 346af0d..bfe51e2`.

See also: [before](ENGINEERING_QUALITY_BASELINE.md), [AI slop](AI_SLOP_AUDIT.md), [security](SECURITY_REVIEW.md), [architecture](ARCHITECTURE_REVIEW.md), [performance](PERFORMANCE_REVIEW.md), [tests](TEST_QUALITY_REPORT.md).

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed.
