# Stock Prediction Python: security review

Threats considered: a stranger on the public site, a cross-site request, password guessing, and an order sent by mistake.

- Live trading stays off: ENABLE_LIVE_TRADING=false was not touched, and a live order also needs a typed confirmation.
- Model state is stored as plain data, not as pickled objects that could run code.
- No secret was found in tracked files; matches are made-up test values.
- Pinned Python packages were checked against the OSV database. In the current lock file one moderate advisory applies: Pillow 13.0.0, in a function the app does not use. The development constraints file also pins soupsieve 2.10, which has two high advisories fixed in 4.0.0; the app passes it no selector from a user. The file named "legacy" lists old packages with several advisories and should not be installed.

## Findings

### S6. The demo page lost its protective headers (Medium, fixed)

- **Files:** vercel.json
- **Cause:** A hosting change replaced the file.
- **Fix:** Content policy and anti-framing headers are back in the file. The live page still lacks them until this is deployed.
- **Check:** tests/test_v24_vercel_headers.py

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `346af0d` and checked at `bfe51e2`. Nothing was deployed. This was a code review with tests, not a penetration test. Nothing was attacked in production.
