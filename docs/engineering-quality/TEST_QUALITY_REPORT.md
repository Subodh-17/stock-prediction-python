# Stock Prediction Python: tests

| Suite | Result |
|---|---|
| Whole test suite in five parts | 1,997 passed, 32 failed |
| Web app script (webapp/test_app.py) | 58 of 58 |

The 32 failures are the same before and after this work. All need the package astronomy-engine, which is listed in the requirements but not installed on this computer. They cover the optional astrology page, which is off by default. Forecast quality on future prices cannot be tested.

## Tests added or changed for each fix

| No. | Fault | Check |
|---|---|---|
| S1 | Risk limits ignored the other holdings | tests/test_v29_portfolio_limits.py |
| S2 | Paper orders from the web page skipped the limits the page promised | tests/test_v29_portfolio_limits.py |
| S3 | One backtest paired prices from different days | tests/test_v29_portfolio_limits.py |
| S4 | The "ensemble" was one model | tests/test_v29_portfolio_limits.py |
| S5 | Sortino ratio used the wrong spread | tests/test_phase_improvements.py |
| S6 | The demo page lost its protective headers | tests/test_v24_vercel_headers.py |
| S7 | Slow start-up | tests/test_startup_imports.py |
| S8 | About 5,000 lines of model code ran but were never shown | whole test suite |

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed.
