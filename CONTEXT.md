# AgentOS Backend — Context Document

> Generated from full codebase analysis. Describes what this service does, its
> components, roles, security model, and external integrations.

---

## 1. What This Backend Is

**AgentOS Backend** is a Python **FastAPI** API that powers an AI creative agent for
**LS Design Productions** house of brands. It:

- Hosts the AgentOS agents (`agents/<agent>/`: Graphics Designer, Marketing
  Research, SEO/GEO, Blog Writer, Inbox Triage, PR Writer) behind one app.
- Serves a **Next.js frontend** (hosted on Vercel) over CORS.
- Deploys to **Google Cloud Run** from GCP Cloud Build triggers (see §9.2).

The backend is the "brain" for brand-aware creative generation: it retrieves brand
context from Firestore/GCS, synthesizes a master prompt from brand rules + user
brief, and generates image assets via OpenRouter.

---

## 2. Tech Stack

| Layer | Technology |
|-------|------------|
| Framework | FastAPI + Uvicorn |
| LLM / image generation | OpenRouter (OpenAI-compatible API) |
| Database | Google Cloud Firestore |
| File storage | Google Cloud Storage (GCS) |
| Auth | Google Identity Services (ID tokens) + app JWT (PyJWT, HS256) |
| Config | pydantic-settings (`.env`) |
| Container | Docker (Python 3.12-slim) → Cloud Run |

**Key dependencies:** `langchain`, `google-cloud-firestore`,
`google-cloud-storage`, `httpx`, `PyJWT`, `google-auth`, `pypdf`, `python-docx`,
`svglib`, `pillow`.

---

## 3. Project Structure

```
Backend/
├── app/
│   ├── main.py              # FastAPI entry, CORS, router mounting, error handler
│   ├── config.py            # Typed settings from environment
│   ├── security.py          # Google ID-token verify + JWT issue/verify
│   ├── ingest.py            # Brand Kits → GCS + Firestore ingestion CLI
│   ├── services/
│   │   ├── firestore_repo.py  # Firestore CRUD (brands, creatives, users, conversations)
│   │   ├── storage.py         # GCS upload, signed URLs, gallery helpers
│   │   ├── openrouter.py      # LLM + image generation + vision OCR
│   │   └── imaging.py         # Logo rasterization + compositing
│   └── routers/             # HTTP route modules (see §5)
├── Dockerfile
├── requirements.txt
└── .env.example
```

---

## 4. Core Domain & Data Model

### 4.1 Firestore Collections

| Collection | Purpose |
|------------|---------|
| `brands` | Brand records: name, metadata (colors, fonts, tone), source folder |
| `creatives` | Brand-kit files linked to a brand (stores `gs://` URIs, not bytes) |
| `reference_creatives` | User-uploaded reference files (per-user) |
| `users` | Google sign-in accounts (email, name, picture, provider) |
| `conversations` | Chat history per user (messages with agent results) |
| `creative_events` | Analytics events for generated creatives (admin dashboard) |

### 4.2 GCS Layout

| Path pattern | Contents |
|--------------|----------|
| `{brand_id}/creatives/{file}` | Ingested brand-kit assets |
| `references/{user_id}/{file}` | User reference uploads |
| `generated/{partition}/{file}` | AI-generated images (never in Firestore) |

**Important design rule:** AI-generated assets live only under `generated/` and are
**never** written to Firestore. This prevents the agent from conditioning on its own
prior outputs and causing quality drift.

### 4.3 Brand Ingestion

Run: `python -m app.ingest`

- Reads `BRAND_KITS_DIR` (each top-level folder = one brand).
- Uploads all files to GCS, records metadata in Firestore with
  `creative_metadata.author = "Marketing Team"`.
- Re-runs are idempotent (deletes prior ingested creatives, preserves AI-generated).
- Never reads `LS DESIGN PRODUCTIONS/` folder.

---

## 5. API Endpoints

All routes are mounted under `/api` unless noted.

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/` | – | Service info + docs link |
| GET | `/api/health` | – | Liveness (`status`, `env`) |
| POST | `/api/auth/google` | – | Google ID token → app JWT |
| GET | `/api/brands` | Bearer | List all brands |
| GET | `/api/brands/{id}` | Bearer | Brand detail + creatives |
| GET | `/api/brands/{id}/kit` | Bearer | Compact kit (colors, fonts, tone, logo URL) |
| GET | `/api/library` | Bearer | All brands + curated brand-kit gallery |
| GET | `/api/admin/users` | Admin | User directory |
| GET | `/api/admin/analytics` | Admin | Creative-request analytics (monthly, by brand/category) |

**Note:** this table is a sample. Only `/`, `/api/health` and `/api/auth/google`
are public, and the cron endpoints (`CRON_SECRET` in the ledger) take the cron
key header; every other route needs the Bearer JWT. The complete route list,
with each route's tenancy class, is `ROUTE_LEDGER` in
`app/routers/tests/test_route_tenancy_conformance.py`.

---

## 6. Roles & Access Control

### 6.1 User Roles

| Role | How assigned | Capabilities |
|------|--------------|--------------|
| **Authenticated user** | Google sign-in → JWT | Every route that is not admin-only |
| **Super Admin** | Email in `ADMIN_EMAILS` env var | Above + `/api/admin/users`, `/api/admin/analytics` |

Admin status is embedded in the JWT payload (`admin: true/false`) and enforced via
`require_admin` dependency.

### 6.2 User Lifecycle

1. Frontend obtains Google ID token (Google Identity Services).
2. `POST /api/auth/google` verifies token against `GOOGLE_CLIENT_ID`.
3. User upserted in Firestore (`get_or_create_google_user`).
4. App issues HS256 JWT (`sub`, `email`, `admin`, `iat`, `exp`).
5. Frontend sends `Authorization: Bearer <token>` on protected routes.

### 6.3 Resource Ownership

- **Brand kits / library:** Shared across all authenticated users (read-only).

---

## 7. Security Model

### 7.1 Authentication

- **Google-only login** — No password registration. `verify_google_id_token()` uses
  `google.oauth2.id_token` with audience = `GOOGLE_CLIENT_ID`.
- Requires verified email (`email_verified: true`).
- **JWT** — HS256, secret from `JWT_SECRET`, default expiry 7 days
  (`JWT_EXPIRES_MINUTES=10080`).

### 7.2 Authorization

- `HTTPBearer` scheme; missing/invalid token → 401.
- Admin routes → 403 if `is_admin` is false.

### 7.3 Data Handling

- **Signed URLs** — 1-hour expiry.
- **CORS** — Configurable via `CORS_ORIGINS`; credentials allowed.
- **Error handler** — Global 500 handler echoes CORS headers so frontend sees real errors.

### 7.4 Secrets & Config

Required for full operation (each service raises on first use if missing):

- `JWT_SECRET`, `GOOGLE_CLIENT_ID`
- `OPENROUTER_API_KEY`
- `GCP_PROJECT_ID`, `GCS_BUCKET_NAME` (optional for demo — falls back to data URLs)

Local dev: `GOOGLE_APPLICATION_CREDENTIALS` points to service account JSON.
Cloud Run: attached service account (no JSON file).

---

## 8. External Integrations

### 8.1 OpenRouter

**Purpose:** LLM reasoning + image generation + vision OCR.

| Setting | Default | Use |
|---------|---------|-----|
| `OPENROUTER_MODEL` | `anthropic/claude-opus-4.6` | Reasoning slot: drafting, synthesis, art direction |
| `OPENROUTER_FAST_MODEL` | `anthropic/claude-sonnet-5.5` | Fast slot: parsing and classification (`fast=True`) |
| `OPENROUTER_IMAGE_MODEL` | `google/gemini-3-pro-image-preview` | Creative image generation |
| `OPENROUTER_IMAGE_MODEL_HERO` | `black-forest-labs/flux.2-max` | Optional alt/background model |
| `OPENROUTER_VISION_MODEL` | `openai/gpt-4o-mini` | OCR on uploaded images |

- LLM via LangChain `ChatOpenAI` (OpenAI-compatible).
- Images via `/chat/completions` with `modalities: ["image"]` or `["image","text"]`.
- Attribution headers: `HTTP-Referer`, `X-Title`.

### 8.2 Google Cloud Firestore

- Lazy client initialization.
- Custom database ID via `FIRESTORE_DATABASE` (default: `(default)`).
- Collections listed in §4.1.

### 8.3 Google Cloud Storage

- Lazy client; `is_configured()` checks `GCP_PROJECT_ID` + `GCS_BUCKET_NAME`.
- V4 signed URLs; Cloud Run uses IAM `signBlob` (needs `serviceAccountTokenCreator`).
- `to_gallery()` filters browser-renderable images for UI thumbnails.

### 8.4 Google Identity (OAuth)

- Web Client ID shared with frontend (`NEXT_PUBLIC_GOOGLE_CLIENT_ID`).
- Backend verifies ID tokens; no direct Google OAuth redirect on backend.

### 8.5 Brand Website Analysis

- The agent resolves the brand's official website (from `brand_metadata` or web
  search) and crawls the homepage.
- Extracts colors, fonts, hero image, copy → LLM compiles a **Brand Style
  Profile** (colors, typography, visual style, tone, audience, personality).
- Profiles are cached per brand for the process lifetime so follow-up turns are fast.

---

## 9. Deployment & Operations

### 9.1 Local Development

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt -c constraints.txt
copy .env.example .env
uvicorn app.main:app --reload --port 8080
```

API docs: `http://localhost:8080/docs`

### 9.2 Docker / Cloud Run

- **Image:** Python 3.12-slim + cairo dev libs (for SVG rasterization).
- **Port:** `8080` (Cloud Run injects `$PORT`).
- **Resources:** 2 GiB RAM, 2 CPU, 900 s request timeout (set on the service).
- **Deploy:** a push to `main` builds and deploys production (`agentsbackend`)
  via the Cloud Build trigger `rmgpgab-agentsbackend-…`; a push to `develop`
  builds staging (`agentsbackend-staging`) via `agentsbackend-staging-develop`.
  Neither trigger runs tests. Production traffic is pinned to a named
  revision, so a new prod build serves nothing until traffic is moved to it;
  staging follows its latest revision. Env vars live on each service.

### 9.3 Graceful Degradation

| Missing config | Behavior |
|----------------|----------|
| GCS | Generated images returned as inline `data:` URLs |
| Firestore | Brand lookup skipped; agent may return "brand not found" |
| OpenRouter | Agent nodes fall back to keyword/deterministic logic where possible |

---

## 10. Frontend Contract Summary

- **CORS origins:** `CORS_ORIGINS` (comma-separated, e.g. Vercel URL + localhost:3000).
- **Auth header:** `Authorization: Bearer <jwt>` on protected routes.

---

## 11. File Index (Quick Reference)

| File | Responsibility |
|------|----------------|
| `app/main.py` | App factory, CORS, routers, global error handler |
| `app/config.py` | All env-based settings |
| `app/security.py` | Google verify, JWT, `get_current_user`, `require_admin` |
| `app/services/firestore_repo.py` | All Firestore operations |
| `app/services/storage.py` | GCS upload/download/sign/gallery |
| `app/services/openrouter.py` | LLM, image gen, vision OCR |
| `app/services/imaging.py` | Logo PNG conversion + compositing |
| `app/ingest.py` | Brand Kits ingestion CLI |
| `app/routers/*.py` | HTTP endpoints per domain |

---

*This document reflects the codebase as analyzed. For credential setup, see
`credentials.md` in the parent project. For endpoint examples, see `README.md`.*
