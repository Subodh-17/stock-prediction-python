# Production deployment verification

Date: 2026-12-24. **Result: not deployed, and not verified in production.** No deployment, push, merge or hosting change was
made.

## What was checked

| Check | Result |
|---|---|
| `https://stockpredictionpython.vercel.app/` | 404 |
| `https://stock-prediction-python-api-ga16.onrender.com/api/health` | 404 |
| Vercel and Render accounts connected to this session | No project or service for this app |
| Render Postgres | None. The app does not use a database |
| Auto-Deploy | `off` in `render.yaml`. There is no live service on which to confirm it |
| Would a push or merge deploy now? | **Possibly.** Corrected later the same day: a Render Blueprint named `stock` is still linked to `main` with Auto Sync on, and a merge that changes `render.yaml` can recreate its deleted service. Turn Auto Sync off first |
| Would a deploy erase data? | Yes, on the free plan. The disk is erased on every deploy, restart and idle spin-down |
| `WEBAPP_ADMIN_PASSWORD_HASH` in production | Cannot be confirmed without a service. The server refuses to start without it, and a test proves that |

If the app was hosted under another account, that account was not visible.

## Backup and recovery

| Item | Result |
|---|---|
| `backups/workstation-backup-2026-11-29.json` | Restored into an empty temporary server in production mode. Every record came back identical |
| A full backup from the scratch test server, with a paper portfolio and trade log | Same result |
| A deliberately damaged backup | Refused with a clear reason. Nothing was restored |
| Original files | Checksums unchanged |

**Gap:** the backup from 2026-11-29 holds watchlists, alerts, presets and research only. It has **no paper portfolio or trade
log**. **Closed later the same day:** a full backup with the real paper portfolio was made and restored in a test. No trade log exists on this
computer.

The drill is `scripts/restore_drill.py`. It proves the restore code, not a restore on Render.

## Steps that need the owner

1. Copy the full backup off this computer. It was made and tested on 2026-12-24.
2. Commit and push the local changes to pull request 7, which is open. Wait for all three CI jobs.
3. Decide about open pull requests 4 and 5 (PR #6 is CLOSED as superseded by PR #7).
4. Approve requiring all three CI jobs on `main`. Only one is required today.
5. Create the Render service from `render.yaml`, and check that Auto-Deploy is off.
6. Set `WEBAPP_ADMIN_PASSWORD_HASH` in the Render dashboard. Never paste it into a chat.
7. Create the Vercel project. If the Render address changes, update `vercel.json` and `CORS_ALLOWED_ORIGINS`.
8. Approve the deployment itself.

After that, follow the checks and rollback steps in `docs/DEPLOYMENT_AND_RECOVERY.md`.
