# NEXUS backend

NEXUS is a personal autonomous AI system, built as a **backend-only** Python service. It will
provide a Groq-powered agent, tasks, planning, memory and integrations (Google, GitHub,
weather, Notion) through a versioned REST API consumed by the owner's existing portfolio
admin panel, plus a Telegram bot as its messaging channel. There is no frontend in this
repository.

Stack: Python 3.12+, FastAPI, Pydantic, structlog, HTTPX, SQLAlchemy 2 (async, psycopg 3) +
Alembic on Neon PostgreSQL, and the official Groq Python SDK (`groq`). Runs on the Vercel Python Runtime — no persistent processes;
automation uses authenticated HTTP ticks (Vercel Schedules, a daily Vercel Cron and an
optional external pinger) and durable job records in PostgreSQL.

## Status

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | FastAPI foundation, health endpoint, config, errors, logging, CORS | **Done** |
| 2 | Neon connection, SQLAlchemy models, Alembic migrations | **Done** |
| 3 | Auth, Groq provider, tool registry, permission policy, approvals, activity log, conversations and agent orchestrator | **Implemented and verified** |
| 4 | Telegram integration & messaging agent (webhook, account linking, commands, approval buttons, notifications) | **Implemented and verified** |
| 5 | Google integrations (Calendar, Classroom, Gmail; read-only OAuth), Open-Meteo weather, daily context and deadline intelligence | **Implemented** (mocked tests; OAuth, Calendar/Gmail sync and weather verified live locally on 2026-12-22; Classroom coursework not yet exercised live) |
| 6 | Autonomous planning and daily life management: schedule items and class routines, tasks, deterministic planning engine, reminders, durable automation (tick), morning briefing, evening check-in, daily reports, proactive monitoring, document import from Telegram, opt-in Google Calendar writes | **Implemented and tested locally** (mocked externals, SQLite + local PostgreSQL); **not yet deployed**: scheduled automation is unverified in production — see "Phase 6 status" |
| 7 | GitHub, optional Notion (Open-Meteo weather moved to Phase 5) | Planned |
| 8 | Deployment hardening (scheduled automation moved into Phase 6) | Planned |

Implemented today: `GET /health`, a consistent JSON error envelope, `X-Request-ID`
propagation, structured JSON logs, env-driven CORS, and OpenAPI docs (disabled in
production), the Phase 3 AI endpoints, the Phase 4 Telegram and notification endpoints and
the Phase 5 Google, weather and context endpoints and the Phase 6 planning, task, reminder,
report, document and automation endpoints below — see [docs/api.md](docs/api.md) for the
full contract.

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

Phase 6 (autonomous planning and daily life management) adds:

- **Schedule** (`app/scheduling/`): fixed commitments and dated items (exams, classes,
  meetings, work shifts, busy blocks, events) with dedupe and conflict detection, weekly
  class routines, a merged agenda over schedule items, synced Calendar events and class
  meetings, free-slot search and deterministic resolution of relative dates in the user's
  timezone (default `Asia/Dhaka`). Confirmed exams, classes, meetings and work shifts are
  *fixed commitments*: never moved automatically, and the agent changes them only through an
  approval (`change_fixed_commitment`).
- **Tasks** (`app/tasks/`): idempotent creation (no duplicates on repeated requests),
  progress, dependencies (cycle-checked), breakdown into subtasks, daily/weekly recurrence,
  overdue detection and carry-over of unfinished plan work. **Due dates are never changed by
  the planner or by carry-over.** Completing a task cancels its pending reminders.
- **Planning engine** (`app/planning/`): a pure, deterministic engine that places task work
  into free time around every commitment, with breaks, buffers, a daily focus cap and a
  utilization limit, exam preparation before exams, overload detection and plain-English
  explanations. Identical inputs write nothing (stable inputs hash). AI only suggests
  priorities and explains; it never decides where blocks go. See [docs/planning.md](docs/planning.md).
- **Reminders** (`app/reminders/`): persistent reminders for tasks, schedule items, class
  meetings, Calendar events and custom times; sensible defaults per kind (exams: 3 days,
  1 day and 2 h before), per-kind preferences, idempotent delivery through the existing
  `NotificationService`, retries, snooze, cancellation and a small recurrence subset. See
  [docs/reminders.md](docs/reminders.md).
- **Durable automation** (`app/automation/`): `POST|GET /api/v1/automation/tick`,
  authenticated with `Authorization: Bearer <CRON_SECRET | AUTOMATION_PINGER_SECRET>`,
  claims due jobs from PostgreSQL through leases within a 25 s budget. Ten jobs (reminder
  dispatch, Google sync, monitoring, weather refresh, plan generation, morning briefing,
  evening check-in, daily report, task maintenance, housekeeping) with retries, backoff,
  missed-run rules and run history. No in-process scheduler. See
  [docs/automation.md](docs/automation.md) and
  [docs/integrations/vercel-cron.md](docs/integrations/vercel-cron.md).
- **Briefings and reports** (`app/briefings/`): a morning briefing (07:30) and an evening
  check-in (21:00) in Telegram, built from stored, verified data only (the only AI part is an
  optional one-line focus note), and a deterministic, persistent daily report.
- **Proactive monitoring** (`app/monitoring/`): turns sync results into observed changes
  (new coursework, deadline changes, calendar changes, important email, overdue work,
  weather) and notifies each change at most once, with quiet hours, a daily cap and a
  digest for the overflow.
- **Documents** (`app/documents/`): send a PDF, photo or text file (exam routine, timetable,
  assignment list) to the Telegram bot; NEXUS extracts the items as untrusted data, asks
  about unclear dates, and imports them only after you approve.
- **Google Calendar writes** (opt-in, `app/integrations/google/calendar_write.py`): create,
  update and delete events on the primary calendar after reconnecting Google with
  `capabilities: ["calendar_write"]` (scope `calendar.events.owned`). **Every Calendar
  write needs your approval.**
- **Telegram**: `/plan`, `/week`, `/reminders` and a deterministic `/briefing`; reminder
  buttons (snooze, done, cancel), check-in and plan buttons; natural-language replies to
  NEXUS messages ("not yet, move it to tomorrow") resolved through stored notification
  references. Same bot, same webhook, same conversation service.
- **Agent tools**: about forty new tools (scheduling, tasks, planning, reminders, check-in,
  documents, Calendar writes) that call the same services as the API.
- **Endpoints** (under `/api/v1`, bearer auth except the tick):

  | Method | Path | Purpose |
  | --- | --- | --- |
  | GET | `/schedule/agenda` | Merged agenda for a date range |
  | GET, POST | `/schedule/items` | List / create schedule items (idempotent) |
  | GET, PATCH | `/schedule/items/{id}` | Read / change a schedule item |
  | GET | `/schedule/routines` | Class routines with their weekly slots |
  | GET, POST | `/tasks` | List / create tasks (idempotent) |
  | GET | `/tasks/upcoming`, `/tasks/overdue` | Due soon / overdue |
  | POST | `/tasks/reschedule-unfinished` | Carry unfinished plan work over |
  | GET, PATCH | `/tasks/{id}` | Read / update a task |
  | POST | `/tasks/{id}/complete`, `/tasks/{id}/progress`, `/tasks/{id}/breakdown` | Complete, record progress, add subtasks |
  | POST, DELETE | `/tasks/{id}/dependencies[/{dep_id}]` | Add / remove a dependency |
  | GET, PUT | `/planning/preferences` | Planning preferences (working hours, quiet hours, briefing times, …) |
  | POST | `/planning/plans/generate` | Generate plans (1–14 days) |
  | GET | `/planning/plans`, `/planning/plans/{date}` | Read plans |
  | POST | `/planning/plans/{date}/regenerate` | Regenerate one day |
  | PATCH | `/planning/blocks/{id}` | Move, pin, confirm or finish a block |
  | GET | `/planning/blocks/{id}/explanation`, `/planning/workload` | Why a block is there; load per day |
  | GET, POST | `/reminders` | List / create reminders |
  | GET | `/reminders/preferences` | Per-kind reminder preferences |
  | PUT | `/reminders/preferences/{kind}` | Change a kind's preferences |
  | GET, PATCH | `/reminders/{id}` | Read / move a reminder |
  | POST | `/reminders/{id}/cancel` | Cancel a scheduled reminder |
  | GET | `/reports/daily`, `/reports/daily/{date}` | Stored daily reports |
  | POST | `/reports/daily/{date}/generate` | Generate one day's report |
  | GET | `/documents/imports`, `/documents/imports/{id}` | Document imports (read-only) |
  | GET, POST | `/automation/tick` | The tick (CRON_SECRET / pinger secret only) |
  | GET | `/automation/status`, `/automation/runs`, `/automation/failures` | Health, run history, failing jobs |
  | POST | `/automation/jobs/{job_type}/run` | Run one job now |
  | PATCH | `/automation/jobs/{job_type}` | Enable or disable a job |

  Changed: `POST /integrations/google/authorize` accepts `capabilities: ["calendar_write"]`;
  `GET /integrations/google/status` reports `capabilities` and `missing_capabilities`;
  `POST /integrations/google/sync` returns `new_deadline_ids`; approvals carry a server-built
  `preview` object.
- **Schema**: fifteen new tables (`schedule_items`, `class_routines`, `class_slots`,
  `task_dependencies`, `planning_preferences`, `plan_blocks`, `reminders`,
  `reminder_preferences`, `automation_ticks`, `automation_jobs`, `automation_runs`,
  `external_changes`, `daily_reports`, `document_imports`, `document_import_items`) and new
  columns on `tasks`, `schedules` (daily plans) and `calendar_events` (migration
  `3c87e5412575`).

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

## Phase 6 setup (manual configuration)

Everything below is an **owner action**; nothing in NEXUS or Vercel does it for you.

1. **Apply the Phase 6 migration** (`3c87e5412575`, revises `771c97982c18`) against the Neon
   **direct** connection, before deploying the Phase 6 code. It is never run automatically:

   ```bash
   DIRECT_URL='postgresql://<user>:<password>@<direct-host>/<db>?sslmode=require' \
     uv run alembic upgrade head
   uv run alembic current        # expect 3c87e5412575 (head)
   ```

2. **Generate `CRON_SECRET`** and set it in Vercel (Production, Sensitive):

   ```bash
   python -c "import secrets;print(secrets.token_urlsafe(48))"
   ```

   NEXUS accepts only 32–256 characters of `A-Z a-z 0-9 _ -`. Vercel itself accepts 16+, so
   a shorter value passes Vercel but makes every tick answer `503 automation_not_configured`.
   Vercel sends `Authorization: Bearer $CRON_SECRET` automatically on its schedules and crons.
   Redeploy after setting or changing it (Vercel sends the value captured at deploy time).
3. **Optional, recommended: an external pinger** for ~5-minute reminder precision. Set a
   second, different secret `AUTOMATION_PINGER_SECRET` in Vercel, redeploy, and create a
   cron-job.org job every 5 minutes: `POST https://nexxusagent.asf.run/api/v1/automation/tick`
   with header `Authorization: Bearer <AUTOMATION_PINGER_SECRET>`. Never put a secret in the
   URL (`400 secret_in_query_not_allowed`).
4. **Google Calendar writes (optional):** reconnect Google with
   `POST /api/v1/integrations/google/authorize` and body `{"capabilities": ["calendar_write"]}`
   (adds the `calendar.events.owned` scope; add it to the OAuth consent screen first). Check
   `GET /api/v1/integrations/google/status` → `capabilities` / `missing_capabilities`.
5. **Preferences:** set working hours, quiet hours, briefing/check-in/report times and the
   other planning preferences with `PUT /api/v1/planning/preferences`, and per-kind reminder
   offsets with `PUT /api/v1/reminders/preferences/{kind}`. A user gets automation jobs only
   once they have a linked Telegram account, a Google connection or stored planning
   preferences.
6. **Verify after deploying:** `GET /api/v1/automation/status` with the owner API key:
   `health.configured` and `cron_secret_configured` must be `true`; after an hour,
   `last_tick_at`, `ticks_last_24h` and `p90_gap_minutes` show whether ticks really arrive.

`vercel.json` (now `"framework": "fastapi"`) declares a Vercel Schedule `nexus-tick`
(`*/15 * * * *`, POST; on Hobby with up to 15 minutes of jitter) and a daily `crons` backstop
at `30 0 * * *` (fires somewhere in 00:00–00:59 UTC on Hobby). Static schedules and crons are
active **only on production deployments**. Full guide:
[docs/integrations/vercel-cron.md](docs/integrations/vercel-cron.md).

Other Phase 6 settings (all optional, defaults in `.env.example`): `AUTOMATION_ENABLED`,
`AUTOMATION_TICK_BUDGET_SECONDS`, `AUTOMATION_MAX_TICKS_PER_MINUTE`, retry/backoff and
retention settings, `REMINDER_*`, `MONITOR_MAX_NOTIFICATIONS_PER_RUN`, `BRIEFING_AI_*`,
`PLANNING_MAX_TASKS`, `DOCUMENT_*`, `GROQ_EXTRACTION_MODEL`, `GROQ_VISION_MODEL`.

### Phase 6 status

**Implemented and tested locally** (pytest with mocked Telegram, Google and Groq; on SQLite
and on a local PostgreSQL container, including PostgreSQL concurrency tests for claiming,
leases and reminder dispatch):

- schedule items, class routines, agenda, conflicts and date resolution;
- tasks (dedupe, progress, dependencies, recurrence, carry-over) and the planning engine;
- reminders (timing, defaults, dedupe, dispatch, retry, cancel, snooze, recurrence);
- the tick endpoint: authentication matrix, `ce-id` dedupe, throttling, leases, retries,
  missed runs, housekeeping and the owner endpoints;
- morning briefing, evening check-in, daily report and monitoring (rendering, dedupe,
  quiet hours, cap, digest);
- document import pipeline and Calendar write tools against fakes;
- the Telegram commands and buttons; an end-to-end API flow (`tests/test_phase6_e2e.py`).

**Requires deployment verification** (not done; do not rely on it yet):

- that Vercel accepts the `schedules` key, sends `ce-id` on path targets and really ticks
  every ~15 minutes on Hobby; that the daily cron fires; the pinger setup;
- reminders, briefings and check-ins actually arriving in Telegram on time in production;
- the Phase 6 migration on Neon;
- document extraction with the real Groq text and vision models;
- Calendar writes and the `calendar.events.owned` re-consent against a real Google account;
- Neon compute usage with a tick every 15 minutes (see "Known limitations (Phase 6)").

## Tests and quality checks

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy app tests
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
                   services, sync coordinator, Open-Meteo weather, daily context, deadlines;
                   Phase 6: controlled Calendar writes (google/calendar_write.py)
  domain/          Phase 6 shared contracts (DTOs, JSON shapes) and dedupe keys
  scheduling/      schedule items, class routines, agenda, conflicts, free slots, dates
  tasks/           task service (dedupe, progress, dependencies, recurrence) + maintenance job
  planning/        deterministic planning engine, inputs, preferences, explanations, service
  reminders/       reminder timing, lifecycle, dispatch job, recompute hooks
  automation/      tick auth, job registry, leases/claiming repository, runner, housekeeping
  briefings/       morning briefing, evening check-in, daily report, proactive context
  monitoring/      observed external changes, importance rules, notify-once, digest
  documents/       Telegram document import: download, sniff, PDF/image, extraction, normalize
  conversations/   conversation repository and chat-turn service
  utils/           redaction of secrets in logs and audit records
  api/             health route; v1/ routers (conversations, agent, approvals,
                   telegram_integration, telegram_webhook, notifications, google_integration,
                   google_sync, calendar, classroom, gmail, weather, context, schedule,
                   tasks, planning, reminders, reports, documents, automation)
  schemas/         Pydantic response/request models (incl. shared pagination)
  database/        declarative Base, URL handling, lazy async engine, session dependency, health check
  models/          SQLAlchemy models and enums (importing the package registers all tables)
migrations/        Alembic environment (env.py) and versions/ (initial schema; 2a37b101d4a5
                   conversations, approvals and activity fields; 915d319284b0 Telegram
                   channel and notifications; 771c97982c18 Google integrations and weather;
                   3c87e5412575 Phase 6 planning and automation)
scripts/
  verify_neon.py   connection + CRUD smoke test against DATABASE_URL
alembic.ini        Alembic config (no URL inside; DIRECT_URL comes from the environment)
tests/             pytest suite
docs/
  api.md           API contract for the admin panel
  architecture.md  module layout, request lifecycle, serverless constraints
  automation.md    ticks, jobs, leases, retries, limits, troubleshooting
  planning.md      planning engine guarantees, capacity, preferences, regeneration
  reminders.md     reminder defaults, timing, delivery labels, recurrence
  integrations/
    vercel-cron.md Vercel Schedules / Cron / pinger setup and verification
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
   - `CRON_SECRET` (and optionally `AUTOMATION_PINGER_SECRET`) for the automation tick (see
     "Phase 6 setup")
3. Apply migrations from your machine or CI (`uv run alembic upgrade head` with `DIRECT_URL`
   set) before deploying code that needs a new schema. Vercel never runs migrations.
4. Deploy, then check `https://<deployment>/health`.

Vercel detects FastAPI from `pyproject.toml` and the `app` object in `app/main.py`, installs
runtime dependencies from `uv.lock` (the `dev` group is skipped) and runs the whole API as one
Python Function on Python 3.12 (`.python-version`). Repo config:

- `vercel.json` — `"framework": "fastapi"`, excludes tests, docs and caches from the
  function bundle, and declares the automation tick schedule (`schedules`) and the daily
  `crons` backstop.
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
  calls `NotificationService.deliver_due()`. Since Phase 6 the `reminder_dispatch` job does
  this on every automation tick (only when ticks arrive).
- **No retention purge.** `telegram_updates`, `notifications` and `telegram_link_codes` grow
  without cleanup. (The Phase 6 `housekeeping` job prunes only automation runs and ticks,
  old external changes, expired document imports and stale approvals.)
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
  `?refresh=true` read. Since Phase 6 the `google_sync` automation job syncs every 30 minutes
  when ticks arrive.
- **Read-only.** NEXUS cannot send or reply to email or change Classroom work. (Since
  Phase 6 it can create, change and delete Calendar events after an opt-in re-consent and
  your approval.)
- **Classroom is a full fetch** per sync (no incremental API), bounded by the sync budget.
  Large course loads may need several syncs (`partial` results).
- **Inferred deadlines are heuristics** (calendar keywords, email date patterns; day/month
  numeric dates). They are shown as unconfirmed with a confidence score and may miss or
  misread deadlines.
- **Single Google account** per NEXUS user.

## Known limitations (Phase 6)

- **Not deployed.** Everything in Phase 6 has been tested locally only. Scheduled automation
  is unverified in production; see "Phase 6 status".
- **Nothing runs without a tick.** There is no background process. If Vercel Schedules, the
  daily cron and the pinger all stop, no reminder, briefing, check-in, sync or monitoring run
  happens. Daily jobs are not caught up beyond their lateness window.
- **Reminders can be late by up to the gap between ticks**: about 5 minutes with the pinger,
  up to about 30 minutes with Vercel Schedules alone on Hobby (15-minute cadence plus up to
  15 minutes of jitter), up to a day with only the daily cron. A reminder more than
  `REMINDER_MAX_LATENESS_MINUTES` (720) late expires instead of being sent; a late one is sent
  with a late prefix.
- **"Sent" does not mean "read".** It only means Telegram accepted the message. **A sent
  reminder cannot be recalled.**
- **The daily report is not sent to Telegram with the default settings.** It is always
  generated and stored (`GET /api/v1/reports/daily/{date}`), but sending needs
  `daily_report_telegram=true` (default false), and the default report time (23:30) is inside
  the default quiet hours (23:00–07:00); such a run is recorded as succeeded with
  `telegram: quiet_hours` and is not retried later. Move the report time before 23:00 (or
  change the quiet hours) and enable `daily_report_telegram` to receive it.
- **Daily briefings skipped for quiet hours or the daily cap are not retried that day**, even
  though the handler returns a retry hint: the runner marks a daily job done for the day. The
  default times (07:30, 21:00) are outside the default quiet hours.
- **Neon compute.** A tick every 15 minutes wakes the Neon compute about 96 times a day
  (roughly 8 hours active with the default 5-minute auto-suspend), more with a 5-minute
  pinger. Check this against your Neon plan; widen the cadence if needed.
- **Default reminders are created only when an item is saved.** An exam saved as tentative
  and confirmed later gets no default reminders; the `event` default (60 min) is never
  auto-created. Add reminders explicitly in those cases.
- **Single owner, at most 10 users per tick**, and a 25 s budget per tick; on a busy tick
  some jobs (e.g. `google_sync`, which needs 20 s of budget) wait for the next one.
- **Document extraction depends on Groq** (text and vision models) and is bounded (10 PDF
  pages, 60 items, 90 s, 8 MB by default); results are always shown for approval first.

## Documentation

- [docs/api.md](docs/api.md) — API contract: authentication, error envelope, conversation,
  agent, approval, Telegram, notification, Google, calendar, classroom, Gmail, weather,
  context, schedule, task, planning, reminder, report, document and automation endpoints
- [docs/architecture.md](docs/architecture.md) — architecture and serverless design
- [docs/automation.md](docs/automation.md) — durable automation: ticks, jobs, leases,
  retries, briefings, monitoring, limits and troubleshooting
- [docs/planning.md](docs/planning.md) — the deterministic planning engine
- [docs/reminders.md](docs/reminders.md) — reminder defaults, timing and delivery
- [docs/integrations/vercel-cron.md](docs/integrations/vercel-cron.md) — Vercel Schedules,
  Vercel Cron and external pinger setup
- [docs/integrations/telegram.md](docs/integrations/telegram.md) — Telegram bot setup and
  operations
- [docs/integrations/google.md](docs/integrations/google.md) — Google Cloud / OAuth setup,
  synchronization, security, testing and troubleshooting
- [docs/integrations/weather.md](docs/integrations/weather.md) — Open-Meteo weather
- [docs/reference/data-model-v0.prisma](docs/reference/data-model-v0.prisma) — original data-model draft
  (reference only; the SQLAlchemy models in `app/models` are the source of truth)
