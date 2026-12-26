# Stock Prediction Python: quality before the work

**68 of 100.** This is the newest code at the start (`346af0d`), including open pull requests. The public main branch is older and has more faults.

| Dimension | Points | Score |
|---|---|---|
| Functional correctness | 20 | 13 |
| Security and privacy | 15 | 12 |
| Reliability and fault tolerance | 15 | 11 |
| Architecture and maintainability | 15 | 9.5 |
| Test quality and verification | 15 | 12 |
| Performance and resources | 10 | 5.5 |
| Simplicity (little AI slop) | 5 | 2 |
| Documentation and operation | 5 | 3 |

Points are given for behaviour that was seen to work, not because a test, document or library exists. Allow about 5 points either way.

## What was wrong

| No. | Severity | Finding | Files |
|---|---|---|---|
| S1 | High | Risk limits ignored the other holdings | trading/risk_manager.py, trading/trade_executor.py |
| S2 | Medium | Paper orders from the web page skipped the limits the page promised | webapp/api_v2.py |
| S3 | Medium | One backtest paired prices from different days | webapp/api_v2.py |
| S4 | High | The "ensemble" was one model | config.py, webapp/static/ws.js, README.md |
| S5 | Low | Sortino ratio used the wrong spread | backtest.py |
| S6 | Medium | The demo page lost its protective headers | vercel.json |
| S7 | Medium | Slow start-up | webapp/app.py, data_loader.py |
| S8 | High | About 5,000 lines of model code ran but were never shown | models/ |
| S9 | High | Forecasts are off on the hosted site | config.py, hosting plan |
| S10 | Medium | Saved data is lost on the hosted site | hosting plan |
| S11 | Low | Currency text "USD" is fixed in some places | webapp/static/ws.js |
| S12 | Low | The daily-loss limit starts counting at the first order of the day | trading/risk_manager.py |
| S13 | Medium | No licence | repository root |

Causes and results are in the [final report](ENGINEERING_QUALITY_FINAL_REPORT.md).

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed.
