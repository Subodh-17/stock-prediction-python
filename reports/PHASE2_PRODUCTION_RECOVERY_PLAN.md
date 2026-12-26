# Phase 2 Production Recovery Plan (Verified Repository Config + Live Probe Baseline)

- **Checked UTC:** `2026-12-24T11:52:26Z`
- **Repository Commit:** `590a40b` (`phase2/reconciled-hardening`)
- **Status:** **PLAN ONLY — no production deployment, provisioning, or credential change has been performed.**

---

## 1. Current Verified Live Status

| Target Endpoint | Probe Time (UTC) | Observed HTTP Status | Key Headers / Body | Diagnosis |
|---|---|---|---|---|
| `https://stockpredictionpython.vercel.app/` | `2026-12-24T11:52:26Z` | **`404 Not Found`** | `X-Vercel-Error: DEPLOYMENT_NOT_FOUND`, `Server: Vercel` | Active alias / project deployment missing or removed on Vercel |
| `https://stock-prediction-python-api-ga16.onrender.com/api/health` | `2026-12-24T11:52:26Z` | **`404 Not Found`** | `x-render-routing: no-server`, `Server: cloudflare`, body `Not Found` | Render web service absent, suspended, or unbound at that hostname |

Because both public hosts return edge-level `404` responses, configuration edits alone (`render.yaml`, `vercel.json`) do not restore production; an authorized operator must re-establish or redeploy both services in the Vercel and Render dashboards/CLIs.

---

## 2. Repository Deployment Contract Verified on `590a40b`

### Backend Service (`render.yaml`)
- **Service type / name / plan:** `web`, `stock-prediction-python-api`, `free` (`region: oregon`, `PYTHON_VERSION: "3.11.9"`)
- **Build command:** `pip install -r requirements.txt -r webapp/requirements.txt gunicorn -c requirements-constraints-py311.txt`
- **Start command:** `gunicorn wsgi:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120` *(single worker required because `forecast_service.JOBS`, rate-limiter state, and quote pool are process-local)*
- **Health check & Deploy trigger:** `healthCheckPath: /api/health` (returns `{status, service, commit}` via `RENDER_GIT_COMMIT`), `autoDeployTrigger: off` *(prevents accidental free-plan disk resets on non-release commits)*
- **Required Env Vars:**
  - `FLASK_ENV=production`
  - `WEBAPP_COOKIE_SECURE=true`
  - `ENABLE_LIVE_TRADING=false`
  - `DATA_SOURCE=auto` *(note: `wsgi.py` / config refuses startup if `DATA_SOURCE=fixture` in production)*
  - `WEBAPP_SECRET_KEY` (mandatory >=32-char secret in production; `generateValue: true`)
  - `WEBAPP_ADMIN_PASSWORD_HASH` (declared in `render.yaml` with `sync: false`; mandatory valid Werkzeug `scrypt`/`pbkdf2` hash in production unless `WEBAPP_AUTH_ENABLED=false` — validated at startup by `wsgi.check_production_auth()`, and no real credentials/hashes stored in Git)
  - `CORS_ALLOWED_ORIGINS=https://stockpredictionpython.vercel.app` (exact origin; no wildcards)

### Static Frontend (`vercel.json`)
- **Root / Output directory:** `public` (`framework: null`, `cleanUrls: true`), `public/index.html` aligned with `webapp/templates/workstation.html` and verified by `tests/test_v24_shell_parity.py`.
- **Rewrites:** `/api/:path*` -> `https://stock-prediction-python-api-ga16.onrender.com/api/:path*` *(must be updated only if a newly provisioned Render service receives a different `.onrender.com` URL)*; `/((?!api|static|favicon.ico).*)` -> `/index.html`.
- **Cache Policy & Security Headers (`tests/test_v24_vercel_headers.py` verified parity with Flask):**
  - `/static/(.*)`: `Cache-Control: public, max-age=0, must-revalidate`
  - `/((?!api/).*)`: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, `Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'`.

---

## 3. Pre-Release & Recovery Sequence (Owner-Gated)

1. **Confirm External Review & Merge Target:**
   - Complete independent Claude Pro review using `outputs/phase2_review_package/README_REVIEW_PACKAGE.md`.
   - Land approved commits onto `main` cleanly and close/supersede open PRs #4, #5, #6 as decided by owner.
2. **Step 1 — Re-verify & Restore Render API First:**
   - Confirm in Render Dashboard whether `stock-prediction-python-api-ga16` was suspended/deleted or moved to a new URL; confirm all environment variables above (including `WEBAPP_SECRET_KEY`, `WEBAPP_ADMIN_PASSWORD_HASH`, `ENABLE_LIVE_TRADING=false`, `CORS_ALLOWED_ORIGINS`).
   - Confirm Render Auto-Deploy is **Off** (`autoDeployTrigger: off`), then manually trigger deploy of the approved `main` commit `<SHA>`.
   - Wait for cold-start build/boot (~3–6 min) and verify `GET https://<render-host>/api/health` returns `200` with `"commit": "<SHA>"` and `GET /api/v2/auth/status` returns `200` (`auth_enabled: true`).
3. **Step 2 — Deploy Vercel Static Frontend Second (Clean LF Export of `public/` + `vercel.json`):**
   - Ensure `vercel.json` `/api/:path*` rewrite points to the live Render host, verify `stockpredictionpython.vercel.app` project linkage/alias in Vercel Dashboard (kept unlinked from auto-previews until a staging API exists), and deploy `public/` (`vercel deploy --prod`).
4. **Step 3 — Post-Deploy Parity & Header Verification:**
   - Run:
     ```bash
     python scripts/verify_deploy_parity.py --ref <SHA> --require-auth --require-commit
     ```
   - Verify HTTP `200`, byte-for-byte asset SHA-256 parity across both hosts, `/api/health` `commit == <SHA>`, `/api/v2/meta` fail-closed `401 unauthorized` while unauthenticated, and expected CSP/`X-Frame-Options`/`nosniff`/`Cache-Control` headers.
   - Only after `verify_deploy_parity.py` exits `0` should production be declared recovered.
