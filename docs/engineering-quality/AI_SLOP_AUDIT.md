# Stock Prediction Python: AI slop

**Before 43, after 39.5** (0 is clean, 100 is worst). AI slop means code, text or claims that add volume but no value.

| Part | Most possible | Before | After |
|---|---|---|---|
| Look and wording | 15 | 8 | 7.5 |
| Substance behind the claims | 25 | 8 | 6.5 |
| Code | 20 | 10.5 | 9.5 |
| Documents | 15 | 9 | 8.5 |
| Usefulness | 15 | 5.5 | 5.5 |
| Engineering habits | 10 | 2 | 2 |

## Findings

### S4. The "ensemble" was one model (High, fixed)

- **Files:** config.py, webapp/static/ws.js, README.md
- **Cause:** Default weights give the LSTM everything.
- **Fix:** The page says when the result is the LSTM alone. The project is now called a research workstation.
- **Check:** tests/test_v29_portfolio_limits.py

### S8. About 5,000 lines of model code ran but were never shown (High, fixed)

- **Files:** models/
- **Cause:** A second forecasting stack was added and never connected to a page.
- **Fix:** It no longer runs on every forecast. The code is kept; deleting it is the owner's decision.
- **Check:** whole test suite

### S13. No licence (Medium, open)

- **Files:** repository root
- **Cause:** The owner has not chosen one.
- **Status:** Owner's decision.

Safety checks, validation, tests and useful documents were not removed to lower the score.

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed. The score is a judgement; allow about 7 points either way. Unused imports were found with ruff.
