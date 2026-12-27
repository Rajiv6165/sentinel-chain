# Sentinel-Chain Public Deployment Guide

This guide describes how to configure, harden, and deploy Sentinel-Chain as a public web application or demo on free-tier cloud hosting.

---

## 1. Architecture Overview

```
                      ┌───────────────────────────────────────┐
                      │          Public Web Browser           │
                      └──────────────────┬────────────────────┘
                                         │ HTTPS
                      ┌──────────────────▼────────────────────┐
                      │    Frontend (Vercel / Netlify)        │
                      │  - React 19 + Vite                    │
                      │  - Visitor UUID in localStorage       │
                      │  - Dynamic sandbox tab visibility     │
                      └──────────────────┬────────────────────┘
                                         │ HTTPS / CORS (X-Visitor-Id)
                      ┌──────────────────▼────────────────────┐
                      │   Backend API (Render / Railway)      │
                      │  - Non-root production container      │
                      │  - Listens on $PORT (default 8000)    │
                      │  - Auto-migrations when DATABASE_URL  │
                      │  - Rate limiting per IP (SlowAPI)     │
                      │  - Safe zip extraction (anti-slip)    │
                      │  - 7-day public-demo retention job    │
                      │  - Disabled sandbox by default        │
                      └──────────┬──────────────────┬─────────┘
                                 │                  │
                ┌────────────────▼─────────┐   ┌────▼─────────────────┐
                │ Hosted PostgreSQL (Neon) │   │ Anthropic Claude API │
                │ - Alembic 001 & 002      │   │ - Capped daily quota │
                │ - In-memory fallback     │   └──────────────────────┘
                └──────────────────────────┘
```

---

## 2. Environment Variables Reference

| Variable | Scope | Default | Required in Prod | Description |
| :--- | :---: | :---: | :---: | :--- |
| `PUBLIC_DEMO` | Backend | `true` | No | Enables per-visitor (`X-Visitor-Id`) scoping on project/scan history and the 7-day retention purge on startup and daily. |
| `RETENTION_DAYS` | Backend | `7` | No | Number of days before scans and artifacts are deleted by the retention job when `PUBLIC_DEMO=true`. |
| `ENABLE_SANDBOX` | Backend | `false` | No | **Critical Security Flag**. Keep `false` in public deployments. Running untrusted package install scripts requires privileged Docker access. |
| `DATABASE_URL` | Backend | *(empty)* | Recommended | PostgreSQL connection string (`postgresql://user:pass@host:5432/db`). Runs Alembic migrations on startup when set; omits falls back to in-memory store. |
| `CORS_ORIGINS` | Backend | `http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173` | Yes | Comma-separated list of allowed frontend origins (e.g. `https://sentinel-chain.vercel.app`). Wildcard `*` is disallowed in production. |
| `PORT` | Backend (Docker) | `8000` | Auto-injected | HTTP port bound by `uvicorn` inside `backend/Dockerfile` (`--port ${PORT:-8000}`). Injected automatically by Render/Railway. |
| `ENABLE_DOCS` | Backend | `true` | No | Exposes Swagger UI at `/api/docs` when `true`. Set to `false` to disable public API docs. |
| `ANTHROPIC_API_KEY` | Backend | *(empty)* | No | Optional server-only Anthropic key enabling AI narratives and Sentinel Assistant LLM mode. Never exposed to `/api/config` or frontend. |
| `ASSISTANT_ENABLED` | Backend | `false` *(unless key set)* | No | Enables Sentinel Assistant LLM mode (`true`/`false`). Defaults to `false` when `ANTHROPIC_API_KEY` is missing; falls back to deterministic Guide Mode. |
| `ASSISTANT_MODEL` | Backend | `claude-haiku-5-5` | No | Anthropic model ID used by Sentinel Assistant when AI mode is active. |
| `ASSISTANT_DAILY_CAP` | Backend | `150` | No | Global daily request cap for Sentinel Assistant before returning HTTP `429` with Guide Mode fallback. |
| `LLM_DAILY_CAP` | Backend | `50` | No | Maximum number of Anthropic per-finding narrative calls per calendar day. |
| `MAX_UPLOAD_MB` | Backend | `15` | No | Maximum upload size in MB for manifests/zips (legacy fallback: `MAX_UPLOAD_SIZE_BYTES`). Exceeding returns HTTP `413`. |
| `MAX_UNCOMPRESSED_MB` | Backend | `50` | No | Maximum cumulative uncompressed zip size in MB (legacy fallback: `MAX_UNCOMPRESSED_SIZE_BYTES`). |
| `MAX_ZIP_FILES` | Backend | `1000` | No | Maximum extracted file count per zip archive (legacy fallback: `MAX_FILE_COUNT`), excluding skipped dirs/media. |
| `SCAN_TIMEOUT_SECONDS` | Backend | `60` | No | Maximum execution duration in seconds before a reachability or unified scan times out. |
| `MAX_LIVE_LOOKUPS` | Backend | `40` | No | Per-scan cap on outbound live npm/PyPI registry HTTP metadata lookups for cache-miss flagged dependencies. |
| `MAX_REGISTRY_CONCURRENCY` | Backend | `5` | No | Maximum concurrent outbound registry HTTP requests allowed by the bounded semaphore. |
| `SENTINEL_OFFLINE` | Backend | *(empty)* | No | Set to `1` to disable live outbound registry and OSV patch HTTP calls (offline/benchmark mode). |
| `GITHUB_TOKEN` | CI Action Only | *(empty)* | No | Used only by `github_action_runner.py` to post PR comments (skipped if unset). **Not read** by `backend/utils/vulnerability.py` patch extraction (fetches public `.patch` URLs without auth; failed fetches log and return `[]`). |
| `GITHUB_REPOSITORY`, `GITHUB_EVENT_PATH`, `GITHUB_RUN_ID`, `SENTINEL_PROJECT_NAME` | CI / Provenance | *(empty / `local`)* | No | Populated by GitHub Actions CI runner (`github_action_runner.py`) and Sigstore attestation metadata (`GITHUB_RUN_ID`). |
| `VITE_API_URL` | Frontend | *(empty)* | Yes | Backend base URL baked into the Vite production build (e.g. `https://sentinel-chain-api.onrender.com`). |

---

## 3. Copy-Paste Environment Blocks

### Render (Backend Web Service)
Paste these into **Render Dashboard -> Environment -> Add from .env**:

```env
PUBLIC_DEMO=true
RETENTION_DAYS=7
ENABLE_SANDBOX=false
ENABLE_DOCS=false
DATABASE_URL=postgresql://<user>:<password>@<host>/<db>?sslmode=require
CORS_ORIGINS=https://your-frontend.vercel.app
MAX_UPLOAD_MB=15
MAX_UNCOMPRESSED_MB=50
MAX_ZIP_FILES=1000
SCAN_TIMEOUT_SECONDS=60
MAX_LIVE_LOOKUPS=40
MAX_REGISTRY_CONCURRENCY=5
LLM_DAILY_CAP=50
ASSISTANT_ENABLED=false
ASSISTANT_MODEL=claude-haiku-5-5
ASSISTANT_DAILY_CAP=150
# Optional: set ANTHROPIC_API_KEY and ASSISTANT_ENABLED=true to turn on AI mode
# ANTHROPIC_API_KEY=sk-ant-...
```

### Vercel (Frontend Static App)
Paste this into **Vercel Dashboard -> Project Settings -> Environment Variables**:

```env
VITE_API_URL=https://your-backend.onrender.com
```

---

## 4. Step-by-Step Free-Tier Deployment

### Step A: Free Hosted PostgreSQL (Neon / Supabase)
1. Sign up for a free PostgreSQL instance at [Neon](https://neon.tech) or [Supabase](https://supabase.com).
2. Create a new database named `sentinel_chain`.
3. Copy the pooled connection string (`postgresql://<user>:<password>@<host>/sentinel_chain?sslmode=require`).

> [!NOTE]
> If you omit `DATABASE_URL`, Sentinel-Chain automatically runs in in-memory fallback mode with zero configuration needed.

### Step B: Backend Deployment on Render (or Railway / Fly.io)
1. Fork or push the repository to GitHub.
2. In [Render Dashboard](https://dashboard.render.com), click **New +** -> **Web Service**.
3. Connect your repository:
   - **Root Directory**: `backend`
   - **Environment**: **Docker** (Render detects `backend/Dockerfile`)
   - **Region**: Select your preferred region (e.g., Oregon or Frankfurt).
   - **Instance Type**: **Free**
4. Add the Render environment variables from Section 3 (`DATABASE_URL`, `CORS_ORIGINS`, etc.).
5. Click **Create Web Service**. The container runs as non-root `appuser` (UID `10001`), listens on `$PORT` (default `8000`), and automatically applies Alembic migrations (`001_initial_schema` -> `002_add_visitor_id`) on startup when `DATABASE_URL` is set.
6. Verify service health:
   ```bash
   curl -f https://<your-render-url>/api/health
   # Expected: {"status":"ok","loaded_packages":1988,"db_enabled":true,"sandbox_enabled":false}
   ```

### Step C: Frontend Deployment on Vercel (or Netlify / Render Static Site)
1. In [Vercel Dashboard](https://vercel.com), click **Add New** -> **Project**.
2. Import your GitHub repository.
3. Configure project settings:
   - **Framework Preset**: Vite
   - **Root Directory**: `frontend`
   - **Build Command**: `npm run build`
   - **Output Directory**: `dist`
4. Add `VITE_API_URL` from Section 3.
5. Click **Deploy**, then verify your Vercel domain is listed in the backend's `CORS_ORIGINS`.

---

## 5. Production Hardening Checklist

- [x] **Disabled Sandbox Engine**: `ENABLE_SANDBOX=false` disables the Phase 3 containerized install engine and Docker socket access, protecting the host machine.
- [x] **Per-Visitor Isolation & Retention**: `PUBLIC_DEMO=true` scopes `/api/projects`, `/api/projects/{id}/scans`, and `/api/scans/{id}/diff` by `X-Visitor-Id` and deletes scans/artifacts older than 7 days (`RETENTION_DAYS`) on startup and once daily.
- [x] **Safe Zip Extraction**: Rejects Zip-Slip directory traversal and symlinks, enforces upload/uncompressed/file-count caps, and cleans up temporary directories.
- [x] **Rate Limiting & Cost Protection**: SlowAPI per-IP upload/scan limits plus `LLM_DAILY_CAP` and `ASSISTANT_DAILY_CAP` (`5/min`, `20/day` per IP).
- [x] **Sentinel Assistant Guardrails**: Strictly read-only tools, untrusted data containment blocks, and Guide Mode fallback when `ANTHROPIC_API_KEY` is unset (see [docs/assistant.md](assistant.md)).
- [x] **Non-Root Docker Execution**: Runs as unprivileged user `appuser` (UID `10001`).
- [x] **Sigstore Server Safety**: Interactive OIDC browser flows are disabled on headless server runtimes; verification and CI-ambient token signing remain operational.
