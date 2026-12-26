# Stock Prediction Python: performance review

| Measure | Before | After |
|---|---|---|
| Loading the web app, four alternating runs | 4.2 to 4.7 s | 2.0 to 2.1 s |
| /login, 20 calls, local | not measured | 2.9 ms median |
| Live sign-in page after sleeping | 9.7 s | not deployed yet |

The first forecast after a start now carries the loading time that start-up used to carry. The gain on the hosted site was not measured.

## Findings

### S7. Slow start-up (Medium, fixed)

- **Files:** webapp/app.py, data_loader.py
- **Cause:** scikit-learn, SciPy and the chart library loaded before any page needed them.
- **Fix:** They load when a forecast or chart is made.
- **Check:** tests/test_startup_imports.py

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed. Times come from one Windows laptop and vary between runs.
