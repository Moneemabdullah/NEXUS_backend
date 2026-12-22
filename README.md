# NEXUS backend

NEXUS is a personal autonomous AI system, built as a **backend-only** Python service. It will
provide a Groq-powered agent, tasks, planning, memory and integrations (Google, GitHub,
weather, Notion) through a versioned REST API consumed by the owner's existing portfolio
admin panel, plus a Telegram bot as its messaging channel. There is no frontend in this
repository.

Stack: Python 3.12+, FastAPI, Pydantic, structlog, HTTPX, SQLAlchemy 2 (async, psycopg 3) +
Alembic on Neon PostgreSQL, and the official Groq Python SDK (`groq`). Runs on the Vercel Python Runtime — no persistent processes;
automation will use HTTP-triggered jobs and Vercel Schedules.

## Status

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | FastAPI foundation, health endpoint, config, errors, logging, CORS | **Done** |
| 2 | Neon connection, SQLAlchemy models, Alembic migrations | **Done** |
| 3 | Auth, Groq provider, tool registry, permission policy, approvals, activity log, conversations and agent orchestrator | **Implemented and verified** |
| 4 | Telegram integration & messaging agent (webhook, account linking, commands, approval buttons, notifications) | **Implemented and verified** |
| 5 | Google integrations (Calendar, Classroom, Gmail; read-only OAuth), Open-Meteo weather, daily context and deadline intelligence | **Implemented** (mocked tests; OAuth, Calendar/Gmail sync and weather verified live locally on 2026-12-22; Classroom coursework not yet exercised live) |
| 6 | Personal context, tasks, memory | Planned |
| 7 | GitHub, optional Notion (Open-Meteo weather moved to Phase 5) | Planned |
| 8 | Scheduled automation and deployment hardening | Planned |

Implemented today: `GET /health`, a consistent JSON error envelope, `X-Request-ID`
propagation, structured JSON logs, env-driven CORS, and OpenAPI docs (disabled in
production), the Phase 3 AI endpoints, the Phase 4 Telegram and notification endpoints and
the Phase 5 Google, weather and context endpoints below — see [docs/api.md](docs/api.md) for
the full contract.

Phase 2 added the database layer only: a lazily created async engine for Neon, a per-request
session dependency, eight SQLAlchemy models (User, UserProfile, Project, Task, Schedule,
CalendarEvent, Integration, AgentActivity) and the initial Alembic migration. No endpoint uses
the database (Phase 2 itself added no endpoints).

Phase 3 (AI core) adds:

- **Authentication** (`app/core/auth.py`): bearer-secret owner identity plus an optional
  development-only header — see "Authentication".
- **LLM provider layer** (`app/ai/`): a provider-independent `LLMProvider` interface,
  normalized message/tool-call types, and `GroqProvider` (official `groq` SDK, `AsyncGroq`).
- **Agent core** (`app/agent/`): typed tool registry with five built-in tools, a server-side
  permission policy, a tool executor (savepoint + timeout per call), approval requests and an
  audit (activity) logger with secret redaction (`app/utils/redaction.py`).
- **Context builder and orchestrator** (`app/agent/context.py`, `prompts.py`,
  `orchestrator.py`): a per-turn system prompt (never stored or returned), history trimmed in
  whole turns, and a bounded tool-calling loop (iteration, tool-call and time limits;
  duplicate-write protection).
- **Conversations** (`app/conversations/`): persisted conversations and messages; each chat
  turn commits atomically, and a failed turn still keeps the user's message.
- **Endpoints** (all under `/api/v1`, authenticated):

  | Method | Path | Purpose |
  | --- | --- | --- |
  | POST | `/conversations` | Create a conversation (optionally with the first message) |
  | GET | `/conversations` | List conversations |
  | GET | `/conversations/{id}` | Get a conversation |
  | GET | `/conversations/{id}/messages` | User/assistant message history |
  | POST | `/conversations/{id}/messages` | Send a message, get the assistant's reply |
  | GET | `/agent/tools` | Tools the assistant may use |
  | GET | `/agent/activity` | Audit log of agent actions |
  | GET | `/approvals` | Approval requests |
  | POST | `/approvals/{id}/approve` | Approve and run a held action |
  | POST | `/approvals/{id}/reject` | Reject a held action |

- **Schema**: `conversations`, `messages` and `approval_requests` tables plus new
  `agent_activities` columns (migration `2a37b101d4a5`).

Phase 4 (Telegram integration & messaging agent) adds:

- **Telegram bot** (`app/telegram/`): a secret-verified webhook with a durable update ledger
  (deduplication, rate limits), secure account linking with single-use hashed codes,
  commands (`/tasks`, `/today`, `/briefing`, `/status`, `/new`, `/unlink`, …), ordinary
  messages answered by the same agent through `ConversationService` (channel `telegram`),
  and Approve/Reject buttons for held actions (approvals from API turns are pushed to the
  linked chat too).
- **Notifications** (`app/notifications/`): stored, idempotent, delivered inline with
  bounded retries and never sent twice.
- **Endpoints** (under `/api/v1`):

  | Method | Path | Auth | Purpose |
  | --- | --- | --- | --- |
  | GET | `/integrations/telegram/status` | bearer | Configuration, bot and link status |
  | POST | `/integrations/telegram/link-code` | bearer | Issue a one-time link code |
  | POST | `/integrations/telegram/unlink` | bearer | Unlink the Telegram account |
  | POST | `/integrations/telegram/webhook/register` | bearer | Register the webhook with Telegram |
  | DELETE | `/integrations/telegram/webhook` | bearer | Remove the webhook |
  | GET | `/integrations/telegram/webhook/status` | bearer | Telegram's view of the webhook |
  | POST | `/webhooks/telegram` | Telegram secret header | Receive Telegram updates |
  | GET | `/notifications` | bearer | Notification history |
  | GET | `/notifications/{id}` | bearer | One notification |
  | POST | `/notifications/test` | bearer | Send a test notification |

- **Schema**: `telegram_accounts`, `telegram_link_codes`, `telegram_updates`,
  `notifications` and `conversations.channel` (migration `915d319284b0`).

Phase 5 (Google Workspace integrations + weather) adds:

- **Google OAuth** (`app/integrations/google/`): one read-only connection (Calendar,
  Classroom, Gmail) with PKCE, single-use hashed state, tokens encrypted at rest (Fernet,
  `GOOGLE_TOKEN_ENCRYPTION_KEY`), automatic refresh, disconnect and revoke.
- **Synchronization** (`app/integrations/sync.py`): explicit (`POST
  /integrations/google/sync`) or on demand when data is stale, within time budgets, with
  database leases and cursors (incremental Calendar `syncToken` and Gmail `historyId`;
  Classroom full fetch with change hashing). No background worker. Optional Telegram
  notifications for new coursework, important emails, calendar changes and near deadlines.
- **Calendar** events with categories (university/work/personal/deadline/other) and conflict
  detection; **Classroom** courses, assignments (due dates, own submission state) and
  announcements; **Gmail** importance flags, live search and on-demand message reading. Email
  bodies are never stored.
- **Weather** (`app/integrations/weather/`): Open-Meteo current conditions and forecast, no
  API key, cached in the database with a stale fallback.
- **Context** (`app/integrations/context/`): a daily overview across all sources, and
  deadlines that are *verified* (explicit Classroom due dates) or *inferred* (calendar
  events, email date patterns) with a confidence score.
- **Agent tools**: eleven read-only tools (`get_calendar_events`, `get_upcoming_deadlines`,
  `search_gmail`, `get_email`, `get_weather`, `get_daily_context`, …). External text is
  treated as untrusted data and is not kept in the stored conversation. Telegram `/today`
  shows today's events and weather.
- **Endpoints** (under `/api/v1`, bearer auth except the OAuth callback):

  | Method | Path | Purpose |
  | --- | --- | --- |
  | POST | `/integrations/google/authorize` | Start connecting Google (returns the consent URL) |
  | GET | `/integrations/google/callback` | Google's redirect target (no bearer; state-checked) |
  | GET | `/integrations/google/status` | Configuration, connection and granted services |
  | POST | `/integrations/google/disconnect` | Delete stored credentials (optionally synced data) |
  | POST | `/integrations/google/revoke` | Revoke at Google, then disconnect |
  | POST | `/integrations/google/sync` | Sync now |
  | GET | `/integrations/google/sync/status` | Per-resource sync state |
  | GET | `/calendar/calendars` | Calendar list (live) |
  | PUT | `/calendar/calendars/{id}/category` | Category for a whole calendar |
  | GET | `/calendar/events`, `/calendar/events/upcoming`, `/calendar/events/{id}`, `/calendar/conflicts` | Stored events and overlaps |
  | GET | `/classroom/courses`, `/classroom/assignments`, `/classroom/announcements` | Stored Classroom data |
  | GET | `/gmail/search`, `/gmail/important`, `/gmail/messages/{id}` | Live search, flagged mail, one message (live) |
  | GET | `/weather/current`, `/weather/forecast` | Open-Meteo weather |
  | GET | `/context/daily`, `/context/deadlines`, `/context/sync-status` | Daily overview, deadlines, freshness |
  | PATCH | `/context/deadlines/{id}` | Confirm, dismiss or reopen a deadline |

- **Schema**: `oauth_states`, `integration_sync_states`, `external_records`,
  `extracted_deadlines`, `weather_cache`, `integrations.settings` and new `calendar_events`
  columns (migration `771c97982c18`).

## Local setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                      # create .venv and install deps (including dev tools)
cp .env.example .env         # then edit values as needed
uv run uvicorn app.main:app --reload
```

Then open:

- http://localhost:8000/health
- http://localhost:8000/docs (Swagger UI; also `/redoc`, `/openapi.json`)

The app imports and starts without any database configuration; `/health` does not touch the
database, and it starts without Groq or auth configuration (those fail per request with a
clear error instead). The "Phase 1" to "Phase 5" blocks of `.env.example` are read today
(Phase 5: `GOOGLE_*`, `GMAIL_*`, `CALENDAR_*`, `WEATHER_*`; see "Google setup" and
"Weather setup"); the "Planned" block documents variables later phases will need.

## Database setup (Neon)

NEXUS uses two Neon connection strings for the same database:

| Variable | Neon connection | Used by | Needed where |
| --- | --- | --- | --- |
| `DATABASE_URL` | **pooled** (host contains `-pooler`) | the app, for all queries; `scripts/verify_neon.py` | local `.env` and Vercel runtime env |
| `DIRECT_URL` | **direct** (host without `-pooler`) | Alembic migrations only | wherever you run migrations (local or CI); not needed in the Vercel runtime env |

### 1. Get the connection strings

1. In the [Neon console](https://console.neon.tech), open your project and click **Connect**.
2. Choose the branch, database and role.
3. With **Connection pooling** turned **on**, copy the URL → `DATABASE_URL`
   (host looks like `ep-xxxx-xxxx-pooler.<region>.aws.neon.tech`).
4. Turn **Connection pooling** **off** and copy the URL → `DIRECT_URL`
   (same host without `-pooler`).

Keep the query string Neon provides (`?sslmode=require&channel_binding=require`). Both
`postgres://` and `postgresql://` schemes are accepted; the app selects the psycopg 3 driver
itself. Connection strings are never logged (only a password-redacted form is).

### 2. Configure them

- **Local:** put both in `.env` (git-ignored, also excluded from Vercel uploads).
- **Vercel:** Project Settings → Environment Variables → add `DATABASE_URL` (required at
  runtime for anything that uses the database). `DIRECT_URL` does not need to be in the
  Vercel runtime environment; it is only used where migrations are run.

Optional: `DATABASE_CONNECT_TIMEOUT` (seconds, default 10) and `DATABASE_ECHO` (log SQL,
default false).

### 3. Run migrations (manually)

Migrations **never run automatically** — not on app startup, not on deploy. Run them yourself
against the direct connection:

```bash
uv run alembic upgrade head                              # apply all migrations
uv run alembic downgrade -1                              # roll back the latest migration
uv run alembic current                                   # show the applied revision
uv run alembic check                                     # fail if models and DB have drifted
uv run alembic revision --autogenerate -m "describe change"   # new migration from model changes
```

`migrations/env.py` reads `DIRECT_URL` from the environment (or `.env`); the URL is never
stored in `alembic.ini`. It refuses to run if `DIRECT_URL` is missing or its host contains
`-pooler`, and it never falls back to the pooled `DATABASE_URL` (PgBouncer transaction pooling
is unsafe for DDL and Alembic's version locking). Review autogenerated migrations before
applying them.

### 4. Verify the connection

```bash
uv run python -m scripts.verify_neon
```

Uses `DATABASE_URL` only (run migrations first). It runs `SELECT 1`, prints the database name,
user and server version, then does a small create/read/update/delete smoke test on a throwaway
`nexus-smoke-…@example.invalid` user and deletes everything it created (also on failure).

**Phase 3 migration.** Phase 3 adds revision `2a37b101d4a5`
(`conversations`, `messages`, `approval_requests`, new `agent_activities` columns). Apply it
before using any Phase 3 feature:

```bash
uv run alembic upgrade head        # applies 2a37b101d4a5 on top of the initial schema
uv run alembic current             # should print 2a37b101d4a5 (head)
```

Verified for Phase 3 (2026-12-22):

- Migration `2a37b101d4a5` was applied to Neon.
- A real end-to-end run through the HTTP API against Groq (`openai/gpt-oss-120b`) and Neon,
  using a throwaway dev-auth user that was deleted afterwards:
  - Turn 1 asked for the time, a high-priority task and the task list:
    `get_current_datetime`, `create_task` and `list_tasks` all succeeded, state
    `completed`, about 4k tokens.
  - Turn 2, "mark that task as done", ran `update_task_status`, which succeeded.
  - The messages endpoint returned only user/assistant messages, and no system prompt
    appeared in any response.
- Error path: before the fix that makes a blank `GROQ_MODEL` fall back to the default, a
  blank model produced `502 llm_invalid_request` (`model_not_found`) with the correct error
  envelope and a failed-turn record.

Verified for Phase 2: the initial migration was applied to the Neon database (PostgreSQL 18)
via the direct URL and `alembic check` reports no drift; the pooled connection passed
`SELECT 1` and the CRUD smoke test with cleanup; `upgrade` → `downgrade` → `upgrade` was
verified on a local PostgreSQL 17.

## Groq setup

1. Create an API key in the [Groq console](https://console.groq.com/keys).
2. Set `GROQ_API_KEY` in `.env` locally and in Vercel's environment variables. It is a
   `SecretStr` and is never logged.
3. Optionally set `GROQ_MODEL` (default `openai/gpt-oss-120b`; a blank value also falls back
   to it) and the tuning values `GROQ_TEMPERATURE` (0.3), `GROQ_MAX_TOKENS` (1024),
   `GROQ_TIMEOUT_SECONDS` (30) and `GROQ_MAX_RETRIES` (1).

The Groq client is created lazily on the first AI call of a request and closed when the
request ends; nothing connects at import or startup. Without a key, AI calls fail with
`503 llm_not_configured`.

**Model choice.** Groq's catalogue depends on the key. When checked with the configured key on
2026-12-22, its model list did **not** include `llama-3.3-70b-versatile`; available chat
models included `openai/gpt-oss-120b`, `openai/gpt-oss-20b` and `qwen/qwen3.8-27b`, hence the
default. Override `GROQ_MODEL` with any chat model that supports tool calling and that your
key can use; an unknown model surfaces as `502 llm_invalid_request` (with Groq's error code,
e.g. `model_not_found`, but never Groq's error text).

LLM errors are returned in the standard error envelope:

| Code | HTTP | Cause |
| --- | --- | --- |
| `llm_not_configured` | 503 | `GROQ_API_KEY` is not set |
| `llm_unavailable` | 503 | Groq rejected the key (authentication / permission) |
| `rate_limited` | 429 | Groq rate limit; `details.retry_after_seconds` when Groq sends it |
| `llm_invalid_request` | 502 | Groq rejected the request (bad model, tool-use failure, …) |
| `llm_timeout` | 504 | Groq did not answer within `GROQ_TIMEOUT_SECONDS` |
| `llm_provider_error` | 502 | connection failure or any other provider error |

## Telegram setup

Telegram is the NEXUS messaging channel. In short:

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and set
   `TELEGRAM_BOT_TOKEN`.
2. Generate `TELEGRAM_WEBHOOK_SECRET` with `openssl rand -hex 32` (32–256 chars of
   `A-Z a-z 0-9 _ -` required) and set
   `TELEGRAM_WEBHOOK_URL=https://<your-vercel-domain>/api/v1/webhooks/telegram`.
3. Apply migration `915d319284b0` (`uv run alembic upgrade head`).
4. Register the webhook: `POST /api/v1/integrations/telegram/webhook/register`.
5. Get a code from `POST /api/v1/integrations/telegram/link-code` and send `/start <code>`
   to the bot.

The full guide (BotFather settings, local development with a tunnel, Vercel, commands,
approvals, notifications, security model, troubleshooting) is
[docs/integrations/telegram.md](docs/integrations/telegram.md).

## Google setup

NEXUS reads Google Calendar, Classroom and Gmail with read-only scopes. In short:

1. In Google Cloud Console: enable the Google Calendar, Google Classroom and Gmail APIs. Set
   up the OAuth consent screen (External, Testing, your account as a test user, the seven
   scopes). Create an OAuth client ID of type **Web application** with the redirect URI
   `https://your-nexus-domain/api/v1/integrations/google/callback`.
2. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` (exactly that URI)
   and `GOOGLE_TOKEN_ENCRYPTION_KEY`, generated with
   `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
   Optionally set `GOOGLE_OAUTH_RETURN_URL` (your admin panel page, `https`) and
   `GOOGLE_ALLOWED_ACCOUNT_EMAILS` (the Google account(s) allowed to connect; defaults to
   `OWNER_EMAIL`, and production refuses the flow when neither is set). Use Sensitive
   variables on Vercel, with a different key per environment.
3. Apply migration `771c97982c18` (`uv run alembic upgrade head`).
4. From the admin panel **server**: `POST /api/v1/integrations/google/authorize`, then open
   the returned `authorization_url` in your browser and consent. Google redirects to the
   callback, and then to `GOOGLE_OAUTH_RETURN_URL?google=connected`.
5. `POST /api/v1/integrations/google/sync`, then check `GET /api/v1/context/daily`.

In Testing mode Google expires the refresh token after 7 days, so you reconnect weekly
(`409 reauthorization_required`). The full guide (scopes and why, restricted/sensitive
scopes, university Workspace accounts, key rotation, sync model, security, curl tests,
troubleshooting) is [docs/integrations/google.md](docs/integrations/google.md).

## Weather setup

Open-Meteo needs no key. Set `WEATHER_DEFAULT_LOCATION` to a place name (`Dhaka`) or
`latitude,longitude`, and optionally `WEATHER_TIMEZONE` (default `DEFAULT_TIMEZONE`) and
`WEATHER_CACHE_MINUTES` (30). See [docs/integrations/weather.md](docs/integrations/weather.md).

## Authentication

NEXUS has a **single owner** and is called **server-to-server** by the portfolio admin
panel's backend. Every authenticated request resolves a `User` server-side; a client-supplied
user id is never accepted.

### Admin panel (preview / production)

1. Generate a secret (at least 32 characters):
   ```bash
   openssl rand -base64 48
   ```
2. Set `API_AUTH_SECRET=<secret>` and `OWNER_EMAIL=<your email>` in Vercel, and the same
   secret in the admin panel's **server-side** environment.
3. The admin panel's server sends `Authorization: Bearer <secret>` on each call. The token is
   compared in constant time; a match authenticates as the owner, whose `users` row is
   created on first use.

**Never ship the secret to a browser** (no `NEXT_PUBLIC_*` variables, no client-side fetches
carrying it). Browser code should call the admin panel's own backend, which then calls NEXUS.

Misconfiguration does not stop the app from starting; it fails per request: a bearer token
when `API_AUTH_SECRET` is unset → `401 unauthorized`; a valid token without `OWNER_EMAIL` →
`503 auth_not_configured`. Wrong, missing or malformed credentials and disabled accounts →
`401 unauthorized` with `WWW-Authenticate: Bearer`.

### Local development

For local testing without a secret, set:

```bash
ENVIRONMENT=development        # or test
DEV_AUTH_ENABLED=true
```

and send `X-Dev-User-Email: you@example.com` instead of a bearer token. That user is created on
first use. The header is **ignored** in `preview` and `production`, and on any Vercel
deployment (the `VERCEL` variable is set) whatever `ENVIRONMENT` or `DEV_AUTH_ENABLED` say. A
bearer token, when present, always takes precedence.

## Tests and quality checks

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy app
```

Tests never use production credentials. Tests whose behaviour SQLite reproduces faithfully
run everywhere; PostgreSQL-specific tests run only when
`TEST_DATABASE_URL` points at a **disposable** PostgreSQL database and are skipped otherwise:

```bash
docker run -d --name nexus-pg-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=nexus_test \
  -p 55432:5432 postgres:17-alpine
TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/nexus_test uv run pytest
docker rm -f nexus-pg-test   # when done
```

Never point `TEST_DATABASE_URL` at Neon production — the tests create and drop tables.

## Project structure

```
app/
  main.py          FastAPI app factory + ASGI entrypoint (`app`); disposes the DB engine on shutdown
  core/            settings, auth (owner bearer secret / dev header), errors, logging,
                   request-context middleware
  ai/              LLMProvider interface, normalized types, errors, GroqProvider
  agent/           tool registry + built-in tools, permission policy, executor, approvals,
                   activity logger, prompts, context builder, orchestrator
  telegram/        Telegram channel: Bot API client, webhook ledger, update handler, commands,
                   account linking, approval buttons, HTML rendering
  notifications/   notification service (create, deliver, retry) and channel adapters
  integrations/    Phase 5: Google OAuth, credentials, HTTP client, Calendar/Classroom/Gmail
                   services, sync coordinator, Open-Meteo weather, daily context, deadlines
  conversations/   conversation repository and chat-turn service
  utils/           redaction of secrets in logs and audit records
  api/             health route; v1/ routers (conversations, agent, approvals,
                   telegram_integration, telegram_webhook, notifications, google_integration,
                   google_sync, calendar, classroom, gmail, weather, context)
  schemas/         Pydantic response/request models (incl. shared pagination)
  database/        declarative Base, URL handling, lazy async engine, session dependency, health check
  models/          SQLAlchemy models and enums (importing the package registers all tables)
migrations/        Alembic environment (env.py) and versions/ (initial schema; 2a37b101d4a5
                   conversations, approvals and activity fields; 915d319284b0 Telegram
                   channel and notifications; 771c97982c18 Google integrations and weather)
scripts/
  verify_neon.py   connection + CRUD smoke test against DATABASE_URL
alembic.ini        Alembic config (no URL inside; DIRECT_URL comes from the environment)
tests/             pytest suite
docs/
  api.md           API contract for the admin panel
  architecture.md  module layout, request lifecycle, serverless constraints
  integrations/
    telegram.md    Telegram bot setup, linking, operations and troubleshooting
    google.md      Google Cloud setup, OAuth, sync, security, testing, troubleshooting
    weather.md     Open-Meteo configuration, caching and endpoints
  reference/       data-model draft (Prisma, from the removed Next.js prototype)
pyproject.toml     dependencies and tool config (ruff, mypy, pytest)
```

## Deploying to Vercel

1. Import this repository as a new project in Vercel. It deploys with the Vercel Python
   Runtime; the FastAPI ASGI app is `app.main:app`.
2. Set environment variables in Project Settings → Environment Variables (see
   `.env.example`). At minimum for production:
   - `ENVIRONMENT=production` (disables `/docs`, `/redoc`, `/openapi.json`)
   - `LOG_JSON=true`
   - `CORS_ALLOWED_ORIGINS=<your admin panel origin>` if the browser calls the API directly
   - `DATABASE_URL=<Neon pooled connection string>` (see "Database setup (Neon)")
   - `API_AUTH_SECRET` and `OWNER_EMAIL` (see "Authentication"); leave `DEV_AUTH_ENABLED`
     unset (it is refused on Vercel and outside development/test anyway)
   - `GROQ_API_KEY` (and optionally `GROQ_MODEL`; see "Groq setup")
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL` (see "Telegram
     setup"); the function's maximum duration must exceed `AGENT_TURN_TIMEOUT_SECONDS`,
     because Telegram messages run an agent turn inside the webhook request
   - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`,
     `GOOGLE_TOKEN_ENCRYPTION_KEY` (Sensitive; per environment) and optionally
     `GOOGLE_OAUTH_RETURN_URL` and `GOOGLE_ALLOWED_ACCOUNT_EMAILS` (else `OWNER_EMAIL`);
     `WEATHER_DEFAULT_LOCATION` (see "Google setup" and "Weather
     setup")
3. Apply migrations from your machine or CI (`uv run alembic upgrade head` with `DIRECT_URL`
   set) before deploying code that needs a new schema. Vercel never runs migrations.
4. Deploy, then check `https://<deployment>/health`.

Vercel detects FastAPI from `pyproject.toml` and the `app` object in `app/main.py`, installs
runtime dependencies from `uv.lock` (the `dev` group is skipped) and runs the whole API as one
Python Function on Python 3.12 (`.python-version`). Repo config:

- `vercel.json` — excludes tests, docs and caches from the function bundle.
- `.vercelignore` — keeps `.env`, `.venv`, tests and caches out of uploads.

If the Vercel project was created earlier with the Next.js preset, switch the Framework Preset
to FastAPI (or auto-detect) in Project Settings.

Preview deployments can use `ENVIRONMENT=preview` to keep docs enabled.

## Known limitations (Phase 3)

- **Single owner identity.** The bearer secret maps to exactly one user (`OWNER_EMAIL`). There
  are no per-user API keys, sessions, scopes or key rotation beyond changing the secret.
- **Dev auth trusts a header.** `X-Dev-User-Email` lets a caller act as any email; it is only
  honoured in `development`/`test` with `DEV_AUTH_ENABLED=true`, and never when `VERCEL` is
  set. Never enable it on a machine reachable by others.
- **Auth needs the database.** Resolving the user reads `users`, so without `DATABASE_URL`
  every `/api/v1` request fails with `503 service_unavailable`.
- **No streaming.** A chat turn runs within one request, bounded by
  `AGENT_TURN_TIMEOUT_SECONDS`. A second send to a conversation that is mid-turn waits up to
  5 s, then fails with `409 conversation_busy`.
- **Approval outcomes stay out of the chat.** Approving runs the action, but its result is
  not fed back into the conversation; the assistant learns of it only if the user says so.
- **Approve returns 200 even when the action fails**; check `status` (`executed` / `failed`).
- **Rate limits** are reported only in `details.retry_after_seconds`; there is no
  `Retry-After` response header.
- **OpenAPI does not declare error responses** yet; see docs/api.md for the error codes.
- **`get_user_profile` sends the user's email to Groq** (as part of the tool result).
- **Five tools only.** The agent can read the date/time and profile and create, list or
  update the status of tasks. No integrations (Phase 5 later added eleven read-only
  integration tools).
- **No rename/archive/delete endpoints** for conversations yet (the `archived` status exists
  in the schema and list filter only).
- **Token budgeting is estimated** (~4 characters per token), not measured with a tokenizer.

## Known limitations (Phase 4)

- **LLM turn inside the webhook request.** A Telegram message runs a full agent turn before
  the webhook answers (no background workers on serverless). Slow turns hold the request
  open up to `AGENT_TURN_TIMEOUT_SECONDS`; `vercel.json` sets `maxDuration` to 300 s. If the
  request dies mid-turn, the redelivered message is not re-run; the user is asked to resend.
- **Queued notifications retry only via a scheduler.** Notifications are delivered inside
  the request that creates them. Ones left `queued` (long Telegram `retry_after`, Telegram
  outage, approval push cut off by its 20 s budget) are retried only when a later scheduler
  calls `NotificationService.deliver_due()` (Phase 8); nothing calls it yet.
- **No retention purge.** `telegram_updates`, `notifications` and `telegram_link_codes` grow
  without cleanup until Phase 8 adds one.
- **No delivery receipts.** `sent` means Telegram accepted the message; `delivered_at` stays
  empty because Telegram gives bots no delivery or read receipts. A timed-out send is
  `unknown` and never resent.
- **Approval traces in Telegram.** An approval's Telegram message is the only Telegram trace
  of it: the result is edited into that message, and nothing is added to the conversation.
- **Telegram-HTML message bodies.** `NotificationDraft.message` uses a small Telegram-HTML
  subset, so a future non-Telegram channel (e.g. email) must convert it.
- **Single owner.** One NEXUS user and one linked Telegram account; private chats only, text
  messages only. Switching Telegram accounts requires unlinking first.
- **Replies are not retried.** If sending a chat reply to Telegram fails, it is logged, not
  resent (resending the update would repeat the agent turn).

## Known limitations (Phase 5)

- **Partly verified live.** Verified live (locally, on 2026-12-22, against a real Google account): OAuth connect with account check, a full and an incremental sync of Calendar (7 calendars) and Gmail (100 messages, metadata only), Gmail search, Classroom course listing, the daily context, revoke with purge, and Open-Meteo weather. Not yet exercised live: Classroom coursework/announcements (the test account had no active student courses), deadline extraction from real data, Telegram sync notifications, and the deployed Vercel instance.
- **Weekly reconnect in Testing mode.** Google expires Testing-mode refresh tokens after 7
  days. Publishing would require Google's verification, which includes a security
  assessment for the restricted `gmail.readonly` scope.
- **No background sync.** Data is only as fresh as the last explicit sync, tool call or
  `?refresh=true` read. A periodic sync arrives with the scheduler (Phase 8).
- **Read-only.** NEXUS cannot send or reply to email, or create or change calendar events or
  Classroom work.
- **Classroom is a full fetch** per sync (no incremental API), bounded by the sync budget.
  Large course loads may need several syncs (`partial` results).
- **Inferred deadlines are heuristics** (calendar keywords, email date patterns; day/month
  numeric dates). They are shown as unconfirmed with a confidence score and may miss or
  misread deadlines.
- **Single Google account** per NEXUS user.

## Documentation

- [docs/api.md](docs/api.md) — API contract: authentication, error envelope, conversation,
  agent, approval, Telegram, notification, Google, calendar, classroom, Gmail, weather and
  context endpoints, planned endpoints
- [docs/architecture.md](docs/architecture.md) — architecture and serverless design
- [docs/integrations/telegram.md](docs/integrations/telegram.md) — Telegram bot setup and
  operations
- [docs/integrations/google.md](docs/integrations/google.md) — Google Cloud / OAuth setup,
  synchronization, security, testing and troubleshooting
- [docs/integrations/weather.md](docs/integrations/weather.md) — Open-Meteo weather
- [docs/reference/data-model-v0.prisma](docs/reference/data-model-v0.prisma) — original data-model draft
  (reference only; the SQLAlchemy models in `app/models` are the source of truth)
