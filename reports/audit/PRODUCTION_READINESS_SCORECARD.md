# Production readiness scorecard

Date: 2026-12-24. Branch `feat/production-transformation`, commit `484e86e`, not pushed.

**The project is not production-ready.** The code is in good shape locally, but the app is not hosted, so nothing about
production could be verified.

| Area | Verdict | Why |
|---|---|---|
| Code quality | CONDITIONAL PASS | 1,770 tests pass and none fail. `ws.js` is still one file of 3,637 lines, and Linux CI has not run on this branch |
| Security | CONDITIONAL PASS | All findings from the audit are fixed and every route is tested for sign-in. One Pillow advisory has no fix yet. No outside penetration test |
| Frontend quality | CONDITIONAL PASS | Contrast and labels pass on 16 pages in light and dark, with no sideways scrolling at desktop or phone size. Tested in Chrome only, with no real phone or screen reader |
| Backend reliability | CONDITIONAL PASS | Readiness check, request IDs and restore drill work. Jobs are held in memory and are lost on a restart |
| ML quality | CONDITIONAL PASS | The method is sound and honest. The models have **not** beaten the simple baseline, so they have no proven forecasting value |
| Astrology module | PASS | Isolated, private and tested. See `ASTROLOGY_MODULE_SECURITY_REVIEW.md` |
| Infrastructure | FAIL | No Render service or Vercel project exists in the connected accounts |
| Production deployment | FAIL | Not deployed. See `PRODUCTION_DEPLOYMENT_VERIFICATION.md` |
| Operational readiness | FAIL | No monitoring, no hosted recovery test, and the only saved backup has no paper portfolio |

PASS means checked with evidence. CONDITIONAL PASS means good, with the stated gap. FAIL means missing or unproven.

## What would change each verdict

| Area | Needed |
|---|---|
| Code quality | All three CI jobs green on the pushed branch |
| Security | A fixed Pillow release, and the required checks on `main` extended to all three jobs |
| Frontend quality | A check with a screen reader, a real phone, Firefox and Safari |
| Backend reliability | Stored job results, if losing a running job on restart ever matters. Acceptable today for one user |
| ML quality | Results that beat the baseline on unseen data. Until then forecasting stays off in production |
| Infrastructure, deployment, operations | The owner steps in `PRODUCTION_DEPLOYMENT_VERIFICATION.md`, then live checks |
