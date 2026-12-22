# NEXUS API contract

This document is the contract between the NEXUS backend and the portfolio admin panel
(a separate frontend, not in this repository). It describes what is implemented **now**
and what is **planned**. Anything marked planned does not exist yet — do not build
against it as if it were live.

Current version: `0.1.0` (Phase 1).

## Base URL

| Environment | Base URL |
| --- | --- |
| Local | `http://localhost:8000` |
| Preview / Production | The Vercel deployment URL (or custom domain) for this project |

When `ENVIRONMENT` is not `production`, interactive docs are served at `/docs` (Swagger UI),
`/redoc`, and the raw schema at `/openapi.json`. All three are disabled in production.

## Versioning

- Feature endpoints live under `/api/v1` (configurable via `API_V1_PREFIX`).
- Operational endpoints (`/health`) are unversioned.
- Breaking changes will ship under a new prefix (`/api/v2`); `/api/v1` stays stable once
  endpoints are released.

## JSON conventions

- Request and response bodies are `application/json`, UTF-8.
- Field names are `snake_case`.
- Timestamps are ISO 8601 with a timezone offset, in UTC (e.g. `2026-12-22T14:03:11.204Z`
  or `+00:00`).
- Successful responses return the resource (or a list wrapper, to be defined per endpoint)
  directly; errors always use the envelope below.

## Error envelope

Every error response — including 404s for unknown routes, validation failures, and
unhandled exceptions — has this shape:

```json
{
  "error": {
    "code": "not_found",
    "message": "Not Found",
    "details": null,
    "request_id": "3f6c2a9e0b1d4e5f8a7b6c5d4e3f2a1b"
  }
}
```

| Field | Type | Notes |
| --- | --- | --- |
| `code` | string | Stable, machine-readable. Branch on this, not on `message`. |
| `message` | string | Human-readable; may change. |
| `details` | any \| null | Extra context. For `validation_error`, a list of `{loc, message, type}`. |
| `request_id` | string \| null | Same value as the `X-Request-ID` response header. |

### Error codes

| Code | HTTP status | When |
| --- | --- | --- |
| `bad_request` | 400 | Malformed or invalid request. |
| `unauthorized` | 401 | Missing or invalid credentials (once auth lands). |
| `forbidden` | 403 | Authenticated but not allowed. |
| `not_found` | 404 | Unknown route or resource. |
| `method_not_allowed` | 405 | Route exists, method does not. |
| `validation_error` | 422 | Body/query/path failed validation; see `details`. |
| `rate_limited` | 429 | Too many requests. |
| `service_unavailable` | 503 | A required dependency is unavailable. |
| `internal_error` | 500 | Unexpected server error. No internal details are leaked. |

Other HTTP errors without a dedicated code are returned with `code: "http_error"`.

Example `validation_error`:

```json
{
  "error": {
    "code": "validation_error",
    "message": "Request validation failed",
    "details": [
      {"loc": ["body", "title"], "message": "Field required", "type": "missing"}
    ],
    "request_id": "9a8b7c6d5e4f..."
  }
}
```

## Request IDs

- Clients may send `X-Request-ID` (1–128 chars of `A-Z a-z 0-9 . _ -`). If valid, it is
  reused; otherwise the server generates one.
- Every response carries `X-Request-ID`, and it is included in every log line for that
  request and in `error.request_id`. Quote it when reporting problems.

## CORS

- Allowed origins come from `CORS_ALLOWED_ORIGINS` (comma-separated exact origins, e.g.
  `https://admin.example.com`). The wildcard `*` is rejected at startup.
- If the variable is empty, no CORS headers are sent (browser cross-origin calls fail).
- Allowed methods: `GET, POST, PATCH, PUT, DELETE, OPTIONS`.
- Allowed request headers: `Authorization`, `Content-Type`, `X-Request-ID`.
- Exposed response headers: `X-Request-ID`. Credentials are allowed; preflight cache 600 s.

Note: under the planned auth design (below), the recommended pattern is for the admin
panel's **server** to call NEXUS, in which case CORS is not involved at all.

## Authentication (planned — not implemented)

Phase 1 has **no authentication**; the only endpoint is the public `/health`. Do not
expose a Phase 1 deployment with sensitive data. The intended design:

- **Admin panel → NEXUS:** server-to-server. The admin panel's backend sends
  `Authorization: Bearer <token>`, either a static secret (`API_AUTH_SECRET`) or a short-lived
  signed JWT. The token is never shipped to or stored in the browser.
- **Webhooks** (e.g. WhatsApp): verified by the provider's signature header (HMAC with
  `WHATSAPP_APP_SECRET`) plus the verify-token handshake; no bearer token.
- **Scheduled jobs (cron):** require the `CRON_SECRET` shared secret.
- **Google OAuth:** standard authorization-code flow with a `state` parameter; tokens stored
  encrypted (`ENCRYPTION_KEY`).

Failures will return `unauthorized` (401) or `forbidden` (403) in the error envelope.

## Implemented endpoints

### `GET /health`

Liveness check. Reports only what the process itself knows; it does **not** check the
database or any external service yet. No authentication.

Response `200 OK`:

```json
{
  "status": "ok",
  "service": "NEXUS",
  "version": "0.1.0",
  "environment": "development",
  "timestamp": "2026-12-22T14:03:11.204512Z"
}
```

| Field | Type | Notes |
| --- | --- | --- |
| `status` | `"ok"` | Always `ok` if the process is serving. |
| `service` | string | `APP_NAME`. |
| `version` | string | Application version. |
| `environment` | string | `development` \| `test` \| `preview` \| `production`. |
| `timestamp` | string | Server time, UTC, ISO 8601. |

## Planned endpoints

None of these exist yet; requests to them return `404 not_found`. Request/response schemas
will be documented here as each phase lands.

| Method | Path | Purpose | Phase | Status |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/assistant/chat` | Chat with the Groq-powered assistant/agent | 3 | planned |
| POST | `/api/v1/agent/execute` | Run an agent instruction with tool calls (approval-gated) | 3 | planned |
| GET | `/api/v1/agent/activity` | Audit log of agent actions (AgentActivity) | 3 | planned |
| GET | `/api/v1/tasks` | List tasks | 4 | planned |
| POST | `/api/v1/tasks` | Create a task | 4 | planned |
| PATCH | `/api/v1/tasks/{task_id}` | Update a task | 4 | planned |
| GET | `/api/v1/schedule` | Daily plan / schedule | 4 | planned |
| GET | `/api/v1/dashboard` | Aggregated overview for the admin panel | 4 | planned |
| GET | `/api/v1/integrations` | Integration connection status | 5 | planned |
| GET | Google OAuth authorize (path TBD under `/api/v1`) | Start Google OAuth consent | 5 | planned |
| GET | Google OAuth callback (path TBD under `/api/v1`) | OAuth redirect target; stores tokens | 5 | planned |
| GET/POST | `/api/v1/webhooks/whatsapp` | WhatsApp verify handshake (GET) and inbound events (POST) | 6 | planned |
| POST | Cron job endpoints (paths TBD) | HTTP-triggered jobs invoked by Vercel Schedules | 8 | planned |
