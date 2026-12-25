# Stock Prediction Python: architecture review

Flask app, plain JavaScript pages, LSTM and linear regression models, files as storage.

**Good:** data access, evaluation, risk limits and the order ledger are separate modules with tests.

**Weak:** there are two of several things: two forecasting stacks, two backtest engines, two interfaces, and one 3,655-line script kept in two copies (a test keeps them equal). Removing the second stack would be the largest single simplification.

## Findings

### S10. Saved data is lost on the hosted site (Medium, blocked)

- **Files:** hosting plan
- **Cause:** The free host has no lasting disk and no database is connected.
- **Status:** Needs the owner to connect a free database, and code to use it.

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed.
