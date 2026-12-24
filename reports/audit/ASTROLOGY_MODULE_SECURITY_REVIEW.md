# Cosmic Market Insights: security and privacy review

Date: 2026-12-24. Reviewed by the author of the code, not by an outside party. **Verdict: PASS**, with the remaining risks
below.

## Checks

Each row is covered by a test in `tests/test_v25_cosmic.py` unless noted.

| Risk | Control |
|---|---|
| Astrology affects a forecast or an order | No other module may import it, and it may not import them. Forecast, signal, risk and backtest results are identical with and without it |
| A reading sounds like advice | No text may contain trading words. Two stocks in one sector get the same theme, so it cannot rank them |
| Users take it for research | The full disclaimer is in every answer and on the page, and the page sits in its own Entertainment group |
| Birth data stored without agreement | Saving without consent is refused |
| Birth data leaks | It is not in backups, exports, other routes or logs. Error messages name the field and never repeat the value. Release archives leave the file out (`test_v25_platform_hardening.py`) |
| Birth data survives deletion | Deleting removes the file and any side copies. It works even if the file is damaged |
| Access without sign-in, or forged requests | Sign-in and CSRF tokens are required |
| Bad input | Dates, times, zones and coordinates are validated. A local time that never existed is refused |
| Birth data sent to third parties | No network calls. Coordinates are typed in, not looked up |
| Invented positions | If the astronomy library is missing, the page says so |
| Wrong positions | Match NASA JPL Horizons to within 0.01 degrees on three dates |

## Remaining risks

- **Not encrypted.** The app does not encrypt the birth profile. Anyone who can read the server's disk can read it. This
  is acceptable for one owner on their own server. It is not enough if user accounts are added.
- **Copies outside the app.** Disk snapshots by the host or the owner are not removed by deleting the profile.
- **One shared sign-in.** Anyone with the administrator password can see the profile.
- **New dependency.** `astronomy-engine` 2.1.19, MIT licence, pure Python. `pip-audit` lists no known vulnerabilities.
