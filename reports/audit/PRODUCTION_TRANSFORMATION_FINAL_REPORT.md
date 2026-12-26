# Production transformation: final report

Date: 2026-12-24. Branch `feat/production-transformation`, from `69b0d90` to `484e86e`. Local only: not pushed, merged or
deployed.

## Outcome

The code work is done and tested locally. **The app is not in production**, because no hosting exists for it. The verdicts
are in `PRODUCTION_READINESS_SCORECARD.md`.

## Findings from the baseline audit

| ID | Result |
|---|---|
| B-01 Open redirect at sign-in | Fixed |
| B-02 Vulnerable packages | Fixed, except one Pillow advisory without a fix |
| B-03 No hosting | **Open.** Needs the owner |
| B-04, B-05 Wrong API errors | Fixed |
| B-06, B-07 Readiness check, request IDs | Added |
| B-08 Dashboard | Rebuilt |
| B-09, B-10 Finished forecasts lost from the page | Fixed |
| B-11 Work held in one process | Accepted and documented |
| B-12 Free hosting erases data | Accepted by the owner. A restore drill was added |
| B-13 Zero shown as a loss | Fixed |
| B-14, B-15, B-16 HSTS, startup test, test that failed alone | Fixed |
| B-17 Forecast history and change alerts | **Not built.** Forecasts are off in production and unproven |
| B-18 Large script file | Unchanged. The new page has its own files |

Also found and fixed: release archives could have contained saved user data and broker tokens.

## What is new

- **Market overview:** indices with the day's range, gainers and losers among the symbols shown, a paper portfolio summary
  and recent alerts. Every price shows how fresh it is, and one failing panel does not break the others.
- **Cosmic Market Insights:** an isolated entertainment page.
- **Operations:** `/api/ready`, request IDs, `scripts/restore_drill.py`, and guides for deployment, recovery and users.

## Evidence

| Check | Result |
|---|---|
| Full suite without browser, on `af41ac1` | 1,770 passed, 13 skipped, 0 failed |
| All browser test files, and the platform tests, on `6468ddd` | 187 passed, 0 failed |
| Sign-in and CSRF on all 109 route and method pairs | Only the 8 public paths answer. No write is accepted without a token |
| `pip-audit` on the Python 3.11 pins | Pillow 1, no fix. soupsieve 3, only on Python older than 3.11.5 |
| Contrast, control names, duplicate IDs and heading order | No failures on 16 pages in light and dark. The checker found faults planted on purpose |
| Sideways scrolling on the rebuilt overview | None at desktop and phone sizes |
| Restore drill | Passed with two backups, and refused a damaged one |

Commits after `af41ac1` changed the Linux lock file, a script, tests and documents, not application code. The full suite was
not repeated for them.

The Pillow advisory needs `ImageMath` and a crafted TIFF file. This app uses neither. Render uses Python 3.11.9, so it gets
the fixed soupsieve.

## Models and data

- Training and test data are split by time. Tests cover leakage, purged walk-forward folds and reused checkpoints.
- Results are compared with naive and drift baselines on the same days. In the recorded test (4 US stocks, 99 days) the models did not beat
  the naive one, and the app says so.
- No model was changed or retrained in this work. No accuracy claim is made.
- Quotes without a currency are not guessed, and stale or unverified quotes cannot fill a paper purchase.

## Performance

Local server, median of 15 requests: 15 to 16 ms for most routes, 31 ms for one year of history. The first request for the
six indices took 958 ms because it goes to the provider. `ws.js` is 354 KB before compression. The audit found no
bottleneck, so nothing was optimised. Hosted speed is unknown.

## Not done or not verified

- Production, in any respect: address, deployed code, data and recovery.
- Linux CI. The CI file does not run on `feat/**` pushes. It runs once a pull request to `main` exists.
- The Linux 3.12 lock file was updated and resolves, but the tests were not run from it.
- Firefox, Safari, a real phone and a screen reader.
- PostgreSQL, user accounts, email and push alerts. The reasons are in the baseline, section 6.
- Live trading stays off. No broker was contacted.

## For the next local start

Two packages are new. Without `astronomy-engine` the Cosmic page reports that it is unavailable, and the rest works:

```
pip install -r requirements.txt -r webapp/requirements.txt -c requirements-constraints-py311.txt
```
