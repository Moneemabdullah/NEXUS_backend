# NEXUS API contract

This document is the contract between the NEXUS backend and the portfolio admin panel
(a separate frontend, not in this repository). It describes what is implemented **now**
and what is **planned**. Anything marked planned does not exist yet — do not build
against it as if it were live.

Current version: `0.1.0` (Phases 1–2 done; Phase 3 AI core implemented; Phase 4 Telegram
integration and notifications in progress, see the README for verification status).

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
- IDs are UUID strings.
- Successful responses return the resource directly, or a page (below) for lists; errors
  always use the envelope below.

### Pagination

List endpoints take `?limit=` (1–100, default 20) and `?offset=` (0–100000, default 0) and
return:

```json
{"items": [...], "total": 42, "limit": 20, "offset": 0}
```

`total` is the number of matching items across all pages. Out-of-range values →
`422 validation_error`.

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
| `unauthorized` | 401 | Missing, malformed or invalid credentials, or a disabled account. Response has `WWW-Authenticate: Bearer`. |
| `forbidden` | 403 | Authenticated but not allowed. |
| `not_found` | 404 | Unknown route or resource. |
| `method_not_allowed` | 405 | Route exists, method does not. |
| `validation_error` | 422 | Body/query/path failed validation; see `details`. |
| `conversation_busy` | 409 | Another message in the same conversation is still being answered; the send waited 5 s. Retry shortly. |
| `approval_not_pending` | 409 | Approve/reject on a request that is no longer `pending`; `details.status` holds its status (e.g. `expired`, `executed`). |
| `rate_limited` | 429 | The AI provider's rate limit was hit (`details.retry_after_seconds`, number or null), or too many Telegram link codes were requested (5 per 10 minutes). |
| `telegram_not_linked` | 409 | The action needs a linked Telegram account and there is none (e.g. `POST /notifications/test`). |
| `telegram_account_conflict` | 409 | That Telegram account is already linked to another NEXUS user (reported to the sender in the bot). |
| `invalid_webhook_url` | 400 | `TELEGRAM_WEBHOOK_URL` is not an absolute `https` URL without credentials, query or fragment. |
| `payload_too_large` | 413 | Telegram webhook body over 256 KB. |
| `telegram_api_error` | 502 | The Telegram Bot API refused the call or could not be reached; `details.error_code` (Telegram's numeric code or null) and `details.retryable`. Telegram's text is not echoed. |
| `telegram_not_configured` | 503 | A required Telegram variable is unset (`details.missing`, e.g. `["TELEGRAM_BOT_TOKEN"]`) or invalid (`details.invalid`). |
| `webhook_not_configured` | 503 | `TELEGRAM_WEBHOOK_SECRET` is unset or invalid (32–256 chars of `A-Z a-z 0-9 _ -` required), so the Telegram webhook rejects every request. |
| `update_in_progress` | 503 | Telegram webhook only: the same update is still being processed; Telegram retries. |
| `internal_error` | 500 | Unexpected server error. No internal details are leaked. |
| `llm_invalid_request` | 502 | The AI provider rejected the request (e.g. unknown model). The message may include the provider's short error code, never its text. |
| `llm_provider_error` | 502 | The AI provider could not be reached or returned an error. |
| `service_unavailable` | 503 | A required dependency (e.g. the database) is unavailable or misconfigured. |
| `auth_not_configured` | 503 | A valid bearer token was sent but `OWNER_EMAIL` is not set on the server. |
| `llm_not_configured` | 503 | `GROQ_API_KEY` is not set on the server. |
| `llm_unavailable` | 503 | The AI provider rejected the server's credentials. |
| `llm_timeout` | 504 | The AI provider did not answer within `GROQ_TIMEOUT_SECONDS`. |
| `agent_timeout` | 504 | The whole chat turn exceeded `AGENT_TURN_TIMEOUT_SECONDS`. |

The `llm_*`, `rate_limited` and `agent_timeout` errors on a chat turn also carry
`details.conversation_id` (see "Failed turns").

Other HTTP errors without a dedicated code are returned with `code: "http_error"`.

The OpenAPI schema (`/openapi.json`) does not declare these error responses yet; this table
is the reference.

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

Note: authentication is server-to-server (below), so the admin panel's **server** calls
NEXUS and CORS is not involved. Do not call `/api/v1` from browser code.

## Authentication

Every `/api/v1` endpoint requires authentication; `/health` does not. The server resolves the
calling user itself — **no endpoint accepts a user id from the client**, and every query is
scoped to the authenticated user (another user's resources answer `404`).

### Bearer secret (admin panel backend → NEXUS)

```
Authorization: Bearer <API_AUTH_SECRET>
```

- **Server-to-server only.** Send it from the admin panel's backend. Never ship the secret
  to a browser or store it client-side.
- The token is compared in constant time with `API_AUTH_SECRET`. A match authenticates as
  the single NEXUS owner, the user whose email is `OWNER_EMAIL` (created on first use).
- This is the only mechanism in `preview` and `production`.

### Development header

```
X-Dev-User-Email: you@example.com
```

Honoured **only** when `DEV_AUTH_ENABLED=true` **and** `ENVIRONMENT` is `development` or
`test` **and** the `VERCEL` environment variable is not set; ignored everywhere else (so
never on a Vercel deployment, whatever `ENVIRONMENT` says). Acts as that email (created on first use). If an
`Authorization` header is present it is always evaluated first.

### Failures

| Situation | Response |
| --- | --- |
| No credentials | `401 unauthorized` |
| `Authorization` not of the form `Bearer <token>` | `401 unauthorized` |
| Wrong token, or bearer sent while `API_AUTH_SECRET` is unset | `401 unauthorized` |
| `X-Dev-User-Email` not an email (dev auth active) | `401 unauthorized` |
| User is disabled (`is_active=false`) | `401 unauthorized` |
| Valid token but `OWNER_EMAIL` unset | `503 auth_not_configured` |

All 401 responses include `WWW-Authenticate: Bearer`. Misconfiguration never stops the app
from starting; it fails per request.

### Telegram webhook

`POST /api/v1/webhooks/telegram` does **not** use bearer auth. It is called only by Telegram
and authenticated by the `X-Telegram-Bot-Api-Secret-Token` header, compared in constant time
with `TELEGRAM_WEBHOOK_SECRET` before the body is read (see "Telegram webhook" below).

### Planned (later phases)

- **Scheduled jobs (cron, Phase 8):** require the `CRON_SECRET` shared secret.
- **Google OAuth (Phase 5):** authorization-code flow with a `state` parameter; tokens stored
  encrypted (`ENCRYPTION_KEY`).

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

## Conversations

A conversation is a persisted chat between the owner and the assistant. Sending a message
runs one **turn**: the assistant may call tools (read or change the user's data) before
replying. Only user and assistant **text** is ever returned: the system prompt, tool
payloads and internal message metadata are never exposed.

### Objects

**Conversation**

| Field | Type | Notes |
| --- | --- | --- |
| `id` | uuid | |
| `title` | string \| null | Set from the first message (≤ 80 chars) unless given. |
| `status` | `"active"` \| `"archived"` | |
| `channel` | `"api"` \| `"telegram"` | Where the conversation's messages arrive from. |
| `created_at`, `updated_at` | datetime | |
| `last_message_at` | datetime \| null | |

**Message**

| Field | Type | Notes |
| --- | --- | --- |
| `id` | uuid | |
| `conversation_id` | uuid | |
| `sequence` | integer | Strict order within the conversation (1, 2, 3, …). Gaps are normal: internal tool messages also take numbers but are not returned. |
| `role` | `"user"` \| `"assistant"` | |
| `content` | string | |
| `created_at` | datetime | |

**Turn** (result of sending a message)

| Field | Type | Notes |
| --- | --- | --- |
| `conversation` | Conversation | After the turn. |
| `user_message` | Message | The stored user message. |
| `assistant_message` | Message | The assistant's final reply. |
| `state` | string | `completed`, `tool_call_limit` (some tool calls were refused because `AGENT_MAX_TOOL_CALLS_PER_TURN` was reached) or `iteration_limit` (safety stop). |
| `tool_calls` | list of `{name, status, approval_id}` | One entry per tool call the model requested, in order. |
| `pending_approval_ids` | list of uuid | Approval requests created by this turn; show them to the user (see "Approvals"). |
| `usage` | `{prompt_tokens, completion_tokens, total_tokens}` | Summed over all model calls in the turn. |
| `model` | string | Model that produced the reply. |

Tool call `status` values: `succeeded`, `failed`, `timed_out`, `invalid_arguments`,
`unknown_tool`, `denied`, `approval_required` (not executed; `approval_id` is set),
`duplicate` (an identical write in the same turn was skipped), `limit_reached`.

### `POST /api/v1/conversations`

Create a conversation, optionally running the first turn immediately.

Request (all fields optional; unknown fields rejected):

```json
{"title": "Planning", "message": "What's due this week?"}
```

| Field | Type | Rules |
| --- | --- | --- |
| `title` | string \| null | ≤ 200 chars. Kept even if the first turn fails. |
| `message` | string \| null | 1–8000 chars, not blank. |

Response `201 Created`:

```json
{
  "conversation": {"id": "…", "title": "Planning", "status": "active", "channel": "api",
                   "created_at": "…", "updated_at": "…", "last_message_at": "…"},
  "turn": { … Turn … }
}
```

`turn` is `null` when no `message` was sent. With a `message`, the conversation (with the
given `title`) and the whole first turn commit once, together; otherwise the call behaves like sending a
message (same errors, see "Failed turns").

### `GET /api/v1/conversations`

List the user's conversations, most recently active first (never-used ones last).

Query: `limit`, `offset`, `status` (`active` \| `archived`, optional).
Response `200 OK`: `Page[Conversation]`.

### `GET /api/v1/conversations/{conversation_id}`

Response `200 OK`: Conversation. Unknown or another user's id → `404 not_found`.

### `GET /api/v1/conversations/{conversation_id}/messages`

Conversation history, **oldest first**. Only `user` and `assistant` messages with non-empty
text are returned; tool messages and assistant messages without text (pure tool requests)
are omitted (`total` counts visible messages only). An assistant message that had text
alongside tool calls is returned with its text only.

Query: `limit`, `offset`. Response `200 OK`: `Page[Message]`. Unknown conversation → `404`.

### `POST /api/v1/conversations/{conversation_id}/messages`

Send a user message and get the assistant's reply.

Request (unknown fields rejected; there is no `role` — clients can only send user messages):

```json
{"content": "Create a task to call the bank tomorrow at 10am"}
```

`content`: 1–8000 chars, not blank.

Response `200 OK`: Turn, for example:

```json
{
  "conversation": {"id": "6b1f…", "title": "Create a task to call the bank tomorrow at 10am",
                   "status": "active", "created_at": "…", "updated_at": "…",
                   "last_message_at": "…"},
  "user_message": {"id": "…", "conversation_id": "6b1f…", "sequence": 1, "role": "user",
                   "content": "Create a task to call the bank tomorrow at 10am",
                   "created_at": "…"},
  "assistant_message": {"id": "…", "conversation_id": "6b1f…", "sequence": 4,
                        "role": "assistant", "content": "Done — I created …",
                        "created_at": "…"},
  "state": "completed",
  "tool_calls": [{"name": "create_task", "status": "succeeded", "approval_id": null}],
  "pending_approval_ids": [],
  "usage": {"prompt_tokens": 1234, "completion_tokens": 85, "total_tokens": 1319},
  "model": "openai/gpt-oss-120b"
}
```

**Behaviour**

- The turn is **atomic**: messages, tool changes, approval requests and activity records
  commit together.
- Only one turn per conversation runs at a time. A send to a conversation that is still
  answering another message waits up to **5 s**, then fails with `409 conversation_busy`
  (nothing is saved; retry). Other conversations are unaffected, and approving/rejecting
  approvals or reading history is not blocked by a running turn.
- The assistant sees the most recent history within `CONTEXT_MAX_HISTORY_MESSAGES` /
  `CONTEXT_MAX_HISTORY_TOKENS`, trimmed in whole turns; older messages stay stored and listed.
- A turn makes at most `AGENT_MAX_ITERATIONS` model calls and `AGENT_MAX_TOOL_CALLS_PER_TURN`
  tool calls, and must finish within `AGENT_TURN_TIMEOUT_SECONDS`.
- A reply never claims an approval-gated action happened: such calls return
  `approval_required` and the action only runs after `POST /approvals/{id}/approve`.

### Failed turns

If the AI provider fails (`llm_*`, `rate_limited`) or the turn times out (`agent_timeout`),
all changes of the turn are rolled back; then the **user's message is still saved** (for a
new conversation, the conversation is created with it) together with a failed `chat_turn`
activity record. The error envelope includes `details.conversation_id`, so the client can
show the stored message and let the user retry:

```json
{
  "error": {
    "code": "llm_timeout",
    "message": "The AI provider did not respond in time.",
    "details": {"conversation_id": "6b1f…"},
    "request_id": "…"
  }
}
```

(`rate_limited` details also contain `retry_after_seconds`; no `Retry-After` header is
sent.) When the conversation was being created with a `title`, the saved conversation keeps
that title. If even that fallback save
fails, the original error is returned without `conversation_id`. Other errors (validation,
`404`, `500`) save nothing.

## Agent

### `GET /api/v1/agent/tools`

The tools the assistant may request (admin-level tools are never listed), sorted by name.

Response `200 OK`: a list (not paginated) of:

| Field | Type | Notes |
| --- | --- | --- |
| `name` | string | |
| `description` | string | |
| `permission` | `"read"` \| `"write"` \| `"sensitive"` \| `"admin"` | |
| `access` | `"read"` \| `"write"` | |
| `requires_approval` | boolean | True when every call needs approval (flagged or `sensitive`). A `write` tool can still need approval when the user's autonomy level is `suggest_only`. |
| `timeout_seconds` | number | Effective timeout. |
| `parameters` | object | JSON Schema of the arguments. |

Current tools: `create_task` (write), `get_current_datetime` (read), `get_user_profile`
(read), `list_tasks` (read), `reschedule_task` (write), `update_task_status` (write).

### `GET /api/v1/agent/activity`

The audit log, newest first (`created_at` descending, then `started_at` descending).

Query: `limit`, `offset`, and optional filters `status` (`pending`, `running`,
`awaiting_approval`, `succeeded`, `failed`, `cancelled`), `activity_type` (`chat_turn`,
`tool_execution`, `approval_request`, `approval_resolution`), `conversation_id`,
`tool_name` (≤ 64 chars).

Response `200 OK`: `Page[Activity]`:

| Field | Type | Notes |
| --- | --- | --- |
| `id` | uuid | |
| `conversation_id` | uuid \| null | |
| `activity_type` | string | See filter values. |
| `agent` | string | `"assistant"`. |
| `action` | string | e.g. `chat.turn`, `tool.create_task`, `approval.request.create_task`, `approval.approve.create_task`. |
| `tool_name` | string \| null | |
| `status` | string | See filter values. |
| `summary` | string | Human-readable. |
| `requires_approval` | boolean | |
| `error_message` | string \| null | |
| `started_at`, `completed_at` | datetime \| null | |
| `duration_ms` | integer \| null | |
| `created_at` | datetime | |
| `input`, `output` | object \| null | Sanitized when stored: secret-looking values replaced by `[REDACTED]`, long strings/lists truncated. A `chat_turn` record's `output` holds the turn's state, iterations, tool calls, usage and internal events. |

## Approvals

When the permission policy requires approval for a tool call, the assistant does not run it;
it creates an approval request and tells the user. A request is resolved only by these
authenticated endpoints **or** by the Approve/Reject buttons in the owner's linked Telegram
chat; both go through the same `ApprovalService`. Nothing said in a chat counts as approval.

**Telegram push.** After a turn through `POST /conversations` or
`POST /conversations/{id}/messages` that created approvals, NEXUS also sends each pending
one to the owner's linked Telegram chat with buttons (best effort: skipped when
`TELEGRAM_BOT_TOKEN` is unset or no account is linked; the loop is bounded to 20 s and
anything cut off stays a `queued` notification). It never changes the turn's response.

Lifecycle: `pending` → `approved` → `executed` | `failed`; or `pending` → `rejected`; or
`pending` → `expired` (after `APPROVAL_TTL_MINUTES`, default 60).

**Approval**

| Field | Type | Notes |
| --- | --- | --- |
| `id` | uuid | |
| `conversation_id` | uuid \| null | |
| `action` | string | Human label, e.g. "Create a task". |
| `tool_name` | string | |
| `arguments` | object | The validated arguments that will be used. |
| `status` | string | `pending`, `approved`, `rejected`, `expired`, `executed`, `failed`. |
| `created_at`, `expires_at` | datetime | |
| `resolved_at` | datetime \| null | |
| `result` | object \| null | Tool result (sanitized) when `executed`. |
| `error_message` | string \| null | Why it `failed`. |

### `GET /api/v1/approvals`

Newest first. Pending requests past `expires_at` are marked `expired` before listing.
Query: `limit`, `offset`, `status` (optional). Response `200 OK`: `Page[Approval]`.

### `POST /api/v1/approvals/{approval_id}/approve`

Approves and **immediately runs** the held action as the authenticated user. No body.
Before running, the server re-checks that the tool still exists and is allowed, and
re-validates the stored arguments.

Response `200 OK`: the Approval with final status `executed` (see `result`) or `failed` (see
`error_message`) — a failed execution is still a `200`; check `status`.

Errors: unknown or another user's id → `404 not_found`; not pending (including just expired)
→ `409 approval_not_pending` with `details.status`.

### `POST /api/v1/approvals/{approval_id}/reject`

Body optional (unknown fields rejected):

```json
{"reason": "Not now"}
```

`reason`: string ≤ 500 chars, optional. Response `200 OK`: the Approval with status
`rejected`. Same `404` / `409` errors as approve.

## Telegram integration

Telegram is the NEXUS messaging channel. Setup, linking walkthrough and troubleshooting:
[integrations/telegram.md](integrations/telegram.md). All endpoints below except the webhook
require normal authentication (bearer / dev header). No response ever contains the bot
token or the webhook secret.

### `GET /api/v1/integrations/telegram/status`

Response `200 OK`:

```json
{
  "bot_configured": true,
  "webhook_secret_configured": true,
  "webhook_url_configured": true,
  "linked": true,
  "account": {
    "telegram_user_id": 123456789,
    "username": "owner_username",
    "first_name": "Owner",
    "linked_at": "2026-12-22T14:03:11Z",
    "last_interaction_at": "2026-12-22T15:20:00Z"
  },
  "bot": {"username": "my_nexus_bot"},
  "bot_error": null
}
```

| Field | Notes |
| --- | --- |
| `*_configured` | Whether `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL` are set. |
| `linked` / `account` | `account` is `null` unless an active link exists. Identity is `telegram_user_id`; `username` is display data only. |
| `bot` | From Telegram `getMe`; `null` when the token is unset or the call failed. |
| `bot_error` | A fixed message when `getMe` failed (the endpoint still returns `200`). |

### `POST /api/v1/integrations/telegram/link-code`

Issues a single-use link code for the authenticated user. No body. Response
`201 Created` (with `Cache-Control: no-store`):

```json
{
  "code": "<one-time code>",
  "expires_at": "2026-12-22T14:13:11Z",
  "command": "/start <one-time code>",
  "deep_link": "https://t.me/my_nexus_bot?start=<one-time code>"
}
```

- The code is shown **only in this response**; only its SHA-256 hash is stored. It expires
  after `TELEGRAM_LINK_CODE_TTL_MINUTES` (default 10) and works once.
- Issuing a code revokes the user's earlier unused codes.
- `deep_link` is `null` when the bot username is unavailable (token unset or `getMe`
  failed); the owner then sends `command` to the bot by hand.
- More than 5 codes in 10 minutes → `429 rate_limited`.

The code is redeemed in Telegram (`/start <code>`), not through this API. Refused with
`telegram_account_conflict` (reported in the chat): a Telegram account already linked to
another user, and, while the owner's link is active, a code redeemed from a **different**
Telegram account. To switch accounts, unlink first (`POST .../unlink` or `/unlink` in the
linked chat), then issue a new code.

### `POST /api/v1/integrations/telegram/unlink`

No body. Deactivates the link and revokes unused codes; the `telegram` integration row
becomes `revoked`. Response `200 OK`: `{"unlinked": true}`, or `{"unlinked": false}` if
nothing was linked. Relinking needs a new code.

### `POST /api/v1/integrations/telegram/webhook/register`

Calls Telegram `setWebhook` with the configured `TELEGRAM_WEBHOOK_URL`, the
`TELEGRAM_WEBHOOK_SECRET` as `secret_token`, and `allowed_updates: ["message",
"callback_query"]`. The URL always comes from configuration, never from the request.

Body optional (unknown fields rejected): `{"drop_pending_updates": false}`.

After a successful `setWebhook` it also sets the bot's command menu (Telegram's "/" Menu
button) with `setMyCommands`: `tasks`, `today`, `briefing`, `new`, `status`, `help`,
`unlink`. This step is best-effort: if it fails the registration still succeeds and
`commands_registered` is `false` (re-run the endpoint to retry).

Response `200 OK`:
`{"registered": true, "url": "https://<domain>/api/v1/webhooks/telegram", "commands_registered": true}`.

Errors: `503 telegram_not_configured` (any of the three variables missing,
`details.missing`; or the secret is not 32–256 chars of `A-Z a-z 0-9 _ -`,
`details.invalid: ["TELEGRAM_WEBHOOK_SECRET"]`), `400 invalid_webhook_url`, `502 telegram_api_error`.

### `DELETE /api/v1/integrations/telegram/webhook`

Calls `deleteWebhook`. Query: `drop_pending_updates` (bool, default false). Response
`200 OK`: `{"deleted": true}`. Errors: `503 telegram_not_configured`, `502
telegram_api_error`.

### `GET /api/v1/integrations/telegram/webhook/status`

Compares the configured webhook with Telegram's `getWebhookInfo`. Response `200 OK`:

```json
{
  "configured_url": "https://<domain>/api/v1/webhooks/telegram",
  "registered_url": "https://<domain>/api/v1/webhooks/telegram",
  "matches": true,
  "pending_update_count": 0,
  "last_error_at": null,
  "last_error_message": null
}
```

`last_error_at` / `last_error_message` are Telegram's record of the last failed delivery
(secrets redacted, ≤ 300 chars). Errors: `503 telegram_not_configured`, `502
telegram_api_error`.

### `POST /api/v1/webhooks/telegram`

Called by Telegram only. Not for the admin panel.

**Authentication:** `X-Telegram-Bot-Api-Secret-Token: <TELEGRAM_WEBHOOK_SECRET>` (constant-time
comparison, checked before the body is read). No bearer token.

**Request:** a Telegram `Update` object (JSON). NEXUS reads `message`, `callback_query` and
recognises `edited_message`; unknown fields are ignored.

**Response `200 OK`:** `{"ok": true}`, or `{"ok": true, "duplicate": true}` when this
`update_id` was already processed to completion and was not processed again. Updates that are ignored
(unsupported or edited messages, group chats, rate-limited senders) and updates whose
handling failed unexpectedly are also acknowledged with `200`, so Telegram does not redeliver
them.

| Status | Code | When |
| --- | --- | --- |
| 401 | `unauthorized` | Secret header missing or wrong. |
| 503 | `webhook_not_configured` | `TELEGRAM_WEBHOOK_SECRET` is unset or invalid (not 32–256 chars of `A-Z a-z 0-9 _ -`); every request is rejected. |
| 413 | `payload_too_large` | Body over 256 KB. |
| 400 | `bad_request` | Body is not a valid Telegram update. |
| 503 | `service_unavailable` | The update could not be recorded in the ledger (or the rate-limit check failed; the record is then removed); Telegram retries. |
| 503 | `update_in_progress` | This `update_id` is still being processed by another request (younger than 330 s); Telegram retries until it finishes (then `200` duplicate) or goes stale. |

**Processing:** each update is first committed to the `telegram_updates` ledger (unique
`update_id`), then deduplicated, rate-limited (per Telegram user per minute; per hour for
unlinked senders; rate-limited updates get no reply) and handled. Ordinary messages run a
full assistant turn **synchronously inside this request** (bounded by
`AGENT_TURN_TIMEOUT_SECONDS`). A `processing` record older than 330 s (its request died) is
reclaimed by the next redelivery: commands and button presses are re-run, but a plain text
message is **not** (its turn may already have committed tool side effects); it is marked
`failed:abandoned` and the user is asked to send it again. See [architecture.md](architecture.md#telegram-channel-phase-4).

## Notifications

Messages NEXUS sends to the owner on a channel (Telegram only so far), with their delivery
state.

**Notification**

| Field | Type | Notes |
| --- | --- | --- |
| `id` | uuid | |
| `channel` | `"telegram"` | |
| `notification_type` | string | `test`, `system`, `reminder`, `task`, `schedule`, `briefing`, `agent_result`, `approval_request`, `approval_result`. |
| `title` | string | ≤ 200 chars. |
| `message` | string | Body as sent (Telegram HTML). |
| `status` | string | See below. |
| `attempts` | integer | Send attempts so far. |
| `scheduled_at`, `next_attempt_at` | datetime \| null | `next_attempt_at` is set while `queued` for a retry. |
| `sent_at` | datetime \| null | When Telegram accepted it. |
| `delivered_at` | datetime \| null | Always `null` for Telegram (no delivery receipts for bots). |
| `failed_at` | datetime \| null | |
| `error_summary` | string \| null | Short code plus Telegram's redacted description, e.g. `chat_unreachable: Forbidden: bot was blocked by the user (…)`. Never message text. |
| `provider_message_id` | string \| null | Telegram `message_id`. |
| `created_at`, `updated_at` | datetime | |

The internal `payload` (e.g. button data) is not exposed.

Status values:

| Status | Meaning |
| --- | --- |
| `queued` | Stored; not attempted yet, or waiting for a retry at `next_attempt_at`. |
| `sending` | Claimed by one request and being sent (prevents double sends). |
| `sent` | Telegram **accepted** the message. Not proof it was read. |
| `failed` | Permanent failure (`chat_unreachable`, `bad_request`, `telegram_not_linked`, …) or `retries_exhausted`. |
| `unknown` | The send timed out; it may have arrived. Never re-sent automatically. |

There is no scheduler yet: a notification left `queued` (long Telegram `retry_after`, repeated
5xx) stays queued until the Phase 8 scheduler calls `NotificationService.deliver_due()`. That
method first moves `sending` rows older than 10 minutes to `unknown` (`error_summary`
`stuck_sending`, never resent), then delivers due `queued` rows.

### `GET /api/v1/notifications`

Newest first. Query: `limit`, `offset`, optional `status`, `notification_type`, `channel`.
Response `200 OK`: `Page[Notification]`.

### `GET /api/v1/notifications/{notification_id}`

Response `200 OK`: Notification. Unknown or another user's id → `404 not_found`.

### `POST /api/v1/notifications/test`

Sends a test message to the linked Telegram account, delivered inside the request.

Body optional (unknown fields rejected): `{"message": "Hello from NEXUS"}` (1–500 chars,
plain text; HTML is escaped). Without it a fixed text is sent.

Response `201 Created`: the Notification with its real outcome (`sent`, `failed`, `queued`
or `unknown`); a failed delivery is still `201`, check `status`. No linked account →
`409 telegram_not_linked`.

## Planned endpoints

None of these exist yet; requests to them return `404 not_found`. Request/response schemas
will be documented here as each phase lands.

| Method | Path | Purpose | Phase | Status |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/tasks` | List tasks | 6 | planned |
| POST | `/api/v1/tasks` | Create a task | 6 | planned |
| PATCH | `/api/v1/tasks/{task_id}` | Update a task | 6 | planned |
| GET | `/api/v1/schedule` | Daily plan / schedule | 6 | planned |
| GET | `/api/v1/dashboard` | Aggregated overview for the admin panel | 6 | planned |
| GET | `/api/v1/integrations` | Integration connection status | 5 | planned |
| GET | Google OAuth authorize (path TBD under `/api/v1`) | Start Google OAuth consent | 5 | planned |
| GET | Google OAuth callback (path TBD under `/api/v1`) | OAuth redirect target; stores tokens | 5 | planned |
| POST | Cron job endpoints (paths TBD) | HTTP-triggered jobs invoked by Vercel Schedules (incl. retrying queued notifications) | 8 | planned |

**Superseded:** `POST /api/v1/assistant/chat` and `POST /api/v1/agent/execute` from the
original plan will not be built. Chat and tool execution go through the conversation
endpoints above, and approval-gated actions through `/api/v1/approvals`.
