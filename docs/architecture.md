# NEXUS architecture

NEXUS is a backend-only personal autonomous AI system. It exposes a versioned REST API that
the owner's existing portfolio admin panel (a separate frontend, not in this repo) consumes.

Stack: Python 3.12+, FastAPI, Pydantic (settings + schemas), structlog, HTTPX, SQLAlchemy 2
(asyncio, psycopg 3 driver) + Alembic on Neon PostgreSQL, and — in later phases — the Groq
Python SDK. Deployed on the Vercel Python Runtime.

## Module layout

### Exists now (Phases 1–2)

```
app/
  main.py            create_app() factory + module-level ASGI `app`; lifespan disposes DB engine
  core/
    config.py        Settings (pydantic-settings), env + .env loading, CORS validation,
                     DATABASE_URL / DIRECT_URL (SecretStr), connect timeout, SQL echo
    errors.py        AppError hierarchy + handlers -> JSON error envelope
    logging.py       structlog configuration (JSON or console)
    middleware.py    RequestContextMiddleware: X-Request-ID + access log
  api/
    health.py        GET /health (unversioned)
    v1/__init__.py   api_router mounted at API_V1_PREFIX (empty until Phase 3+)
  schemas/
    health.py        HealthResponse
  database/
    base.py          DeclarativeBase + naming convention, UUID PK and timestamp mixins, JSONType
    url.py           PostgreSQL URL parsing -> psycopg 3 driver, DatabaseConfigError, redact()
    engine.py        lazy AsyncEngine (NullPool) + async_sessionmaker, dispose_engine()
    session.py       get_db_session dependency / DbSession annotated type
    health.py        check_database(): SELECT 1 + database/user/server version
  models/            User, UserProfile, Project, Task, Schedule, CalendarEvent, Integration,
                     AgentActivity; enums.py (StrEnums stored as VARCHAR + CHECK)
migrations/
  env.py             Alembic environment (DIRECT_URL only)
  versions/          initial schema revision
scripts/
  verify_neon.py     pooled-connection check + CRUD smoke test
alembic.ini          Alembic config (no database URL)
tests/               pytest suite
docs/                API contract, architecture, data-model reference
```

### Planned

| Package | Purpose | Phase |
| --- | --- | --- |
| `app/ai` | Groq client wrapper (model config, retries, tool-call plumbing) | 3 |
| `app/agent` | Orchestrator, tool registry, approval gating, AgentActivity recording | 3 |
| `app/memory` | Personal context and memory retrieval | 4 |
| `app/tasks` | Task and project domain logic | 4 |
| `app/services` | Use-case services shared by routes, agent tools and jobs (dashboard, planning) | 4 |
| `app/integrations` | Gmail, Classroom, Calendar (5); WhatsApp (6); GitHub, Open-Meteo, Notion (7) | 5–7 |
| `app/scheduler` | HTTP-triggered job handlers and ScheduledJob bookkeeping | 8 |
| `app/utils` | Small shared helpers | as needed |

Routes stay thin: they validate input (Pydantic schemas), call a service, and return a schema.
Agent tools call the same services, so the agent never has a privileged side path.

## Request lifecycle

1. The Vercel Python Runtime (or uvicorn locally) passes the request to the ASGI `app`.
2. **CORS middleware** (only if `CORS_ALLOWED_ORIGINS` is set) handles preflight and headers.
3. **RequestContextMiddleware** reuses a valid incoming `X-Request-ID` or generates one, binds
   it to the structlog context, and stores it on `request.state`.
4. The router dispatches to the endpoint; dependencies (e.g. `get_settings`) are injected.
   Planned: an auth dependency on every `/api/v1` route.
5. Errors raised anywhere are converted by the registered handlers into the JSON error
   envelope (`{"error": {code, message, details, request_id}}`); unexpected exceptions are
   logged with a stack trace and returned as `internal_error` without internal details.
6. The middleware adds `X-Request-ID` to the response and emits one structured `request`
   log line (method, path, status, duration).

## Serverless constraints

The app runs as Vercel Python Functions, so:

- **No persistent processes.** No in-process schedulers (APScheduler etc.), background
  threads, or long-lived workers. Each invocation must finish its work before returning.
- **Automation is HTTP-triggered.** Vercel Schedules call cron endpoints protected by
  `CRON_SECRET`. Jobs are recorded in a `ScheduledJob` table so runs are idempotent,
  retryable and observable rather than relying on in-memory state.
- **Stateless instances.** Nothing is cached across requests beyond module-level, rebuildable
  objects (settings, clients). All state lives in Postgres.
- **Database connections.** Neon's pooled connection string (`DATABASE_URL`) at runtime, the
  direct one (`DIRECT_URL`) only for migrations; no client-side pool (see "Database").
- **Execution time limits.** Long agent runs must be bounded; multi-step work that needs
  human approval is persisted (`ApprovalRequest`) and resumed by a later request.
- **Logs to stdout** as JSON, which Vercel collects.

Deployment details are in the README's "Deploying to Vercel" section and the Vercel
configuration in the repository.

## Database

### Configuration

`Settings` (`app/core/config.py`) reads:

| Variable | Type / default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `SecretStr`, optional | Neon **pooled** URL; all runtime queries |
| `DIRECT_URL` | `SecretStr`, optional | Neon **direct** URL; Alembic only |
| `DATABASE_CONNECT_TIMEOUT` | int 1–60, default 10 | seconds to wait when connecting |
| `DATABASE_ECHO` | bool, default false | log SQL statements |

Blank values count as unset. Both URLs are `SecretStr`, so they never appear in reprs or
logs. `app/database/url.py` accepts `postgres://`, `postgresql://` and
`postgresql+psycopg://`, requires a host and database name, switches the driver to
`postgresql+psycopg` (psycopg 3) and keeps query parameters such as `sslmode` and
`channel_binding`, which libpq handles natively. Invalid or missing configuration raises
`DatabaseConfigError` (an `AppError`: 503 `service_unavailable` in the error envelope) with a
message naming the variable but never its value. `redact()` renders a URL with the password
hidden; only that form is logged.

### Engine lifecycle in serverless

- **Nothing connects at import time.** Importing `app.main` (what Vercel does on cold start)
  creates no engine; a missing `DATABASE_URL` only matters when something first asks for a
  session. `/health` does not use the database.
- **Lazy, per-process engine.** `get_engine()` / `get_session_factory()` build a module-level
  `AsyncEngine` on first use and reuse it for the life of the process (warm invocations).
- **`NullPool`.** Every session opens a fresh connection and closes it when done. Neon's
  PgBouncer pooler already pools server-side, and a client-side pool in a serverless instance
  would hold sockets that can go stale while the instance is frozen between invocations.
- **`prepare_threshold=None`.** Disables psycopg's server-side prepared statements, which
  PgBouncer in transaction mode does not reliably support.
- **Shutdown.** The FastAPI lifespan calls `dispose_engine()` on shutdown (also used by tests).
  Startup does no database work and never runs migrations.

### Sessions

`get_db_session` (and the `DbSession = Annotated[AsyncSession, Depends(get_db_session)]`
alias) yields one `AsyncSession` per request from the factory configured with the app's
settings (`expire_on_commit=False`). Handlers commit explicitly; on an exception the session
is rolled back and re-raised, and the session is always closed, so anything left uncommitted
is discarded. No endpoint uses it yet.

`check_database(engine)` (`app/database/health.py`) runs `SELECT 1` and returns the current
database, user and server version. It is used by `scripts/verify_neon.py` and is available for
a future readiness check.

### Pooled vs direct connection

| | `DATABASE_URL` (pooled, `-pooler` host) | `DIRECT_URL` (direct) |
| --- | --- | --- |
| Used by | app runtime, `scripts/verify_neon.py` | Alembic (`migrations/env.py`) only |
| Driver | async psycopg 3, `NullPool` | sync psycopg 3, `NullPool` |
| Needed in Vercel runtime | yes | no |

`migrations/env.py` fails with an actionable error if `DIRECT_URL` is missing or its host
contains `-pooler`; it never falls back to `DATABASE_URL`, because transaction-mode PgBouncer
breaks session-level features that DDL and Alembic's version locking rely on. The URL is never
written to `alembic.ini`. Migrations are run manually (`uv run alembic upgrade head`); see the
README for commands. Programmatic callers (tests) can pass a URL through
`config.attributes["database_url"]`.

### Schema conventions

- **Naming convention** on `Base.metadata` gives every index and constraint a deterministic
  name (`ix_…`, `uq_<table>_<cols>`, `ck_<table>_<name>`, `fk_<table>_<col>_<ref>`,
  `pk_<table>`), so autogenerated migrations are stable and downgrades can drop by name.
- **Primary keys:** UUID (`Uuid` → PostgreSQL `uuid`), generated in Python with `uuid4`.
- **Timestamps:** every model has `created_at` / `updated_at` as `timestamptz`, defaulted by
  the database (`now()`); `updated_at` is refreshed on ORM updates (there is no database
  trigger, so raw SQL updates must set it themselves). All other datetimes are also
  timezone-aware and stored in UTC.
- **JSON** columns use `JSONB` on PostgreSQL and plain `JSON` elsewhere (SQLite in tests).
- **Enums** are Python `StrEnum`s stored as `VARCHAR(32)` with a named `CHECK` constraint
  (non-native enums) holding the lowercase values. Adding a value later is a constraint change
  in a migration instead of `ALTER TYPE` on a PostgreSQL enum.

### Data model

All user-owned tables reference `users.id` with `ON DELETE CASCADE` (mirrored in the ORM with
`cascade="all, delete-orphan", passive_deletes=True`), so deleting a user deletes everything
they own.

| Model (table) | Key fields | Constraints / indexes | Relationships and deletion |
| --- | --- | --- | --- |
| User (`users`) | email, display_name, is_active | unique `lower(email)` (case-insensitive) | owns all tables below |
| UserProfile (`user_profiles`) | timezone (IANA, default UTC), locale, workday_start/end, autonomy_level, preferences (JSON) | `user_id` unique (1:1); `workday_end > workday_start` | cascades with user |
| Project (`projects`) | name, description, status, due_at, source, external_id | unique (user_id, source, external_id); index (user_id, status) | deleting a project keeps its tasks (`tasks.project_id` → `SET NULL`) |
| Task (`tasks`) | title, status, priority, due_at, scheduled_start_at/end_at, estimated_minutes, completed_at, source, external_id | unique (user_id, source, external_id); end > start; estimated_minutes > 0; indexes (user_id, status), (user_id, due_at), (user_id, scheduled_start_at) | optional project (`SET NULL`); optional parent task — subtasks `CASCADE` with their parent |
| Schedule (`schedules`) | plan_date, status, summary, blocks (JSON list) | unique (user_id, plan_date): one plan per user per day | cascades with user |
| CalendarEvent (`calendar_events`) | title, description, location, starts_at, ends_at, is_all_day, source, external_id | unique (user_id, source, external_id); ends_at ≥ starts_at; index (user_id, starts_at) | optional integration and task, both `SET NULL` |
| Integration (`integrations`) | provider, status, account_label, external_account_id, scopes (JSON list), encrypted_credentials, token_expires_at, last_synced_at, last_error | unique (user_id, provider); index (user_id, status) | its calendar events survive deletion (`SET NULL`) |
| AgentActivity (`agent_activities`) | agent, action, status, summary, input/output (JSON), error_message, requires_approval, started_at, completed_at | indexes (user_id, created_at DESC), (user_id, status) | optional task (`SET NULL`) |

The (user_id, source, external_id) unique constraints make imports from external sources
idempotent; manual records have a NULL `external_id`, and NULLs never collide in PostgreSQL.
`Integration.encrypted_credentials` is meant to hold ciphertext only; the encryption service
arrives with the OAuth phase, so nothing writes it yet.

Enums: `TaskStatus`, `Priority`, `ProjectStatus`, `DataSource` (manual, agent, gmail,
google_classroom, google_calendar, github, whatsapp, notion), `ScheduleStatus`,
`AutonomyLevel`, `IntegrationProvider`, `IntegrationStatus`, `AgentActivityStatus` — see
`app/models/enums.py`.

### Changes from the Prisma draft

`docs/reference/data-model-v0.prisma` (from the removed Next.js prototype) was used as a
reference, not a specification. It is not read by anything. Differences:

- **UUID primary keys** instead of `cuid()` strings.
- **Deferred to later phases:** the `Memory` and `Notification` models (and their enums),
  `Task.tags`, `Task.rescheduleCount` and `Memory.tags`. They will be added by migration when
  the features that use them are built.
- **One Schedule per user per day** (unique (user_id, plan_date)) instead of non-unique
  indexes; regenerating a day's plan updates the row.
- **Integration scopes as JSON** (a JSON list) instead of a Postgres `String[]` array, so the
  same model works on SQLite in tests.
- **Lowercase enum values** (e.g. `in_progress`) stored as VARCHAR + CHECK, not native enums.
- **`AgentType` enum dropped** for now: `AgentActivity.agent` is a free-form string until the
  agents exist (Phase 3).
- User email uniqueness is case-insensitive (unique index on `lower(email)`).

Still planned (not in the schema yet):

- **ScheduledJob** — durable record of cron-triggered job runs (Phase 8).
- **ApprovalRequest** — pending/approved/rejected sensitive agent actions (Phase 3+).

### Verification status

The initial migration (`migrations/versions/20261222_6fe2bb289b8d_initial_schema.py`) was
applied to the Neon database (PostgreSQL 18) via the direct URL, and `alembic check` reports no
drift. The pooled connection passed `SELECT 1` and the `scripts/verify_neon.py` CRUD smoke
test with cleanup. `upgrade` → `downgrade` → `upgrade` was verified on a local PostgreSQL 17.

## Principles

- Never fabricate integration or AI results; surface errors (`service_unavailable`) instead.
- Sensitive agent actions require approval; every agent action is recorded in AgentActivity.
- Secrets come only from environment variables; stored credentials are encrypted.
