# NEXUS backend

NEXUS is a personal AI assistant that runs as a **backend-only** FastAPI service on Vercel
with Neon PostgreSQL. A Groq-powered agent manages tasks, schedules, daily plans and
reminders, reads Google Calendar, Classroom and Gmail, sends briefings and proactive alerts
through a Telegram bot, and holds every risky action for the owner's approval. It exposes a
versioned REST API for the owner's separate admin panel; there is no frontend in this
repository.

## Features

| Area | What it does |
| --- | --- |
| **Agent and approvals** | Provider-independent LLM layer with a Groq provider; a typed tool registry (about 60 tools); a server-side permission policy; approval requests with server-built previews; a bounded tool-calling loop; an audit log with secret redaction; external text treated as untrusted data. |
| **Telegram** | Secret-verified webhook with a deduplicating update ledger and rate limits; one-time link codes; commands (`/today`, `/tasks`, `/plan`, `/week`, `/reminders`, `/briefing`, `/status`, `/new`, `/unlink`, ...); Approve/Reject, reminder, check-in and plan buttons; replies to NEXUS messages resolved in context. |
| **Google integrations** | Read-only OAuth with PKCE and an account allow-list for Calendar, Classroom and Gmail; tokens encrypted at rest; incremental sync with leases and cursors; opt-in, approval-gated Calendar writes. |
| **Weather** | Open-Meteo current conditions and forecast (no API key), cached in the database. |
| **Planning** | A pure, deterministic engine that places task work into free time around fixed commitments, with breaks, buffers, focus caps, exam preparation, overload detection and plain-English explanations. AI suggests and explains; it never places blocks. |
| **Schedule** | Schedule items, weekly class routines, a merged agenda, conflict detection, free-slot search and relative-date resolution in the user's timezone. |
| **Tasks** | Idempotent creation, progress, dependencies (cycle-checked), subtasks, daily/weekly recurrence, overdue detection and carry-over. Due dates are never moved automatically. |
| **Reminders** | Persistent reminders for tasks, schedule items, classes, Calendar events and custom times; per-kind defaults; idempotent delivery with retries, snooze and cancel; honest delivery states. |
| **Briefings** | Morning briefing, evening check-in and a stored daily report built from verified data. |
| **Monitoring** | Turns sync results into observed changes (new coursework, deadline and calendar changes, important email, overdue work) and notifies each once, with quiet hours, a daily cap and a digest. |
| **Documents** | Send a PDF, photo or text file (exam routine, timetable, assignment list) to the bot; NEXUS extracts items, asks about unclear dates and imports them only after approval. |
| **Automation** | No background processes: an authenticated HTTP tick (`/api/v1/automation/tick`) claims due jobs from PostgreSQL with leases, retries, backoff and run history. Ten jobs cover reminders, sync, monitoring, weather, plans, briefings, reports, task maintenance and housekeeping. |

## Tech stack

- Python 3.12+, [uv](https://docs.astral.sh/uv/)
- FastAPI, Pydantic v2 / pydantic-settings, structlog, HTTPX
- SQLAlchemy 2 (async) with psycopg 3, Alembic
- Neon PostgreSQL (pooled connection for the app, direct connection for migrations)
- Groq Python SDK (`groq`) for chat, extraction and vision
- `cryptography` (Fernet) for stored credentials; `pypdf` and Pillow for documents
- Vercel Python Runtime (one Function), Vercel Schedules and Cron
- pytest, pytest-asyncio, aiosqlite, ruff, mypy (strict)

## Architecture at a glance

```mermaid
flowchart LR
    Admin[Admin panel server] -- Bearer API_AUTH_SECRET --> API
    TG[Telegram] -- webhook + secret header --> API
    Cron[Vercel Schedules / Cron / pinger] -- Bearer CRON_SECRET --> API
    subgraph Vercel[Vercel Function]
        API[FastAPI /api/v1] --> Services[Agent, planning, tasks, reminders, briefings, monitoring]
    end
    Services --> DB[(Neon PostgreSQL)]
    Services --> Groq[Groq LLM]
    Services --> Google[Google APIs]
    Services --> Meteo[Open-Meteo]
    Services --> TGAPI[Telegram Bot API]
```

Module layout, request lifecycle, the agent loop, automation and serverless constraints are
described in [docs/architecture.md](docs/architecture.md).

## Quick start (local development)

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/) and a PostgreSQL database.

```bash
uv sync                      # create .venv and install runtime + dev dependencies
cp .env.example .env         # then fill in the values you need
```

**Database.** The app only accepts PostgreSQL URLs (`postgres://` or `postgresql://`).
Use a Neon branch or a local PostgreSQL, for example:

```bash
docker run -d --name nexus-pg -e POSTGRES_PASSWORD=dev -e POSTGRES_DB=nexus \
  -p 5432:5432 postgres:17-alpine
# in .env:
# DATABASE_URL=postgresql://postgres:dev@localhost:5432/nexus
# DIRECT_URL=postgresql://postgres:dev@localhost:5432/nexus
uv run alembic upgrade head
```

SQLite is used only by the test suite (through `aiosqlite`), not by the running app. The app
still starts without any database; `/health` does not touch it.

**Run the API.**

```bash
uv run uvicorn app.main:app --reload
```

Open http://localhost:8000/health and http://localhost:8000/docs (also `/redoc` and
`/openapi.json`; all three are disabled when `ENVIRONMENT=production`).

For local calls without a secret, set `ENVIRONMENT=development` and `DEV_AUTH_ENABLED=true`,
then send `X-Dev-User-Email: you@example.com`. The header is ignored in preview and
production and on any Vercel deployment.

**Tests and checks.**

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy app tests
```

PostgreSQL-specific tests (concurrency, leases, reminder dispatch, migrations) run only when
`TEST_DATABASE_URL` points at a **disposable** database, and are skipped otherwise:

```bash
docker run -d --name nexus-pg-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=nexus_test \
  -p 55432:5432 postgres:17-alpine
TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/nexus_test uv run pytest
docker rm -f nexus-pg-test
```

Never point `TEST_DATABASE_URL` at a real database: the tests create and drop tables. Tests
never use production credentials; Telegram, Google and Groq are faked.

**Verify a Neon connection** (uses `DATABASE_URL`; run migrations first):

```bash
uv run python -m scripts.verify_neon
```

It runs `SELECT 1`, prints server details and does a create/read/update/delete smoke test on
a throwaway user that it deletes afterwards.

## Configuration

Every setting is an environment variable, documented with defaults and limits in
[.env.example](.env.example). Unset optional integrations do not stop the app from starting;
the affected endpoints answer `503` with a clear error code instead.

| Group | Main variables | Guide |
| --- | --- | --- |
| App | `ENVIRONMENT`, `LOG_LEVEL`, `LOG_JSON`, `CORS_ALLOWED_ORIGINS`, `DEFAULT_TIMEZONE` | [.env.example](.env.example) |
| Database | `DATABASE_URL` (pooled, runtime), `DIRECT_URL` (direct, migrations only) | [Deployment](#deployment-on-vercel) |
| Auth | `API_AUTH_SECRET`, `OWNER_EMAIL`, `DEV_AUTH_ENABLED` (local only) | [docs/api.md](docs/api.md) |
| Groq | `GROQ_API_KEY`, `GROQ_MODEL` (default `openai/gpt-oss-120b`), `GROQ_EXTRACTION_MODEL`, `GROQ_VISION_MODEL` | [docs/api.md](docs/api.md) |
| Agent | `AGENT_*`, `APPROVAL_TTL_MINUTES`, `CONTEXT_*` | [docs/architecture.md](docs/architecture.md) |
| Telegram | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL` | [docs/integrations/telegram.md](docs/integrations/telegram.md) |
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `GOOGLE_TOKEN_ENCRYPTION_KEY`, `GOOGLE_ALLOWED_ACCOUNT_EMAILS` | [docs/integrations/google.md](docs/integrations/google.md) |
| Weather | `WEATHER_DEFAULT_LOCATION`, `WEATHER_TIMEZONE` | [docs/integrations/weather.md](docs/integrations/weather.md) |
| Automation | `CRON_SECRET`, `AUTOMATION_PINGER_SECRET`, `AUTOMATION_*` | [docs/automation.md](docs/automation.md) |
| Reminders, briefings, planning, documents | `REMINDER_*`, `MONITOR_*`, `BRIEFING_*`, `PLANNING_MAX_TASKS`, `DOCUMENT_*` | [docs/reminders.md](docs/reminders.md), [docs/planning.md](docs/planning.md) |

`GITHUB_TOKEN` and `NOTION_TOKEN` are listed for a later phase and are not read yet.

## Deployment on Vercel

1. **Import the repository** as a Vercel project. `vercel.json` sets
   `"framework": "fastapi"`; the ASGI app is `app.main:app` on Python 3.12
   (`.python-version`). Vercel installs runtime dependencies from `uv.lock` (the `dev` group
   is skipped). If the project was created with another preset, switch it to FastAPI.
2. **Set environment variables** (Project Settings, Environment Variables; mark secrets
   Sensitive). For production at least:
   - `ENVIRONMENT=production`, `LOG_JSON=true`, and `CORS_ALLOWED_ORIGINS` if a browser calls
     the API directly;
   - `DATABASE_URL` (Neon **pooled** URL, host contains `-pooler`);
   - `API_AUTH_SECRET` (`openssl rand -base64 48`) and `OWNER_EMAIL=you@example.com`; leave
     `DEV_AUTH_ENABLED` unset;
   - `GROQ_API_KEY`;
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` (`openssl rand -hex 32`),
     `TELEGRAM_WEBHOOK_URL=https://<your-domain>/api/v1/webhooks/telegram`;
   - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`,
     `GOOGLE_TOKEN_ENCRYPTION_KEY` (a different key per environment), optionally
     `GOOGLE_OAUTH_RETURN_URL` and `GOOGLE_ALLOWED_ACCOUNT_EMAILS`; `WEATHER_DEFAULT_LOCATION`;
   - `CRON_SECRET` and optionally `AUTOMATION_PINGER_SECRET` (see below).
3. **Run migrations manually** before deploying code that needs them. Vercel never runs
   migrations, and the app never runs them on startup. Alembic reads `DIRECT_URL` (the Neon
   **direct** URL, no `-pooler`) and refuses to run without it or against a pooled host:

   ```bash
   DIRECT_URL='postgresql://<user>:<password>@<direct-host>/<db>?sslmode=require' \
     uv run alembic upgrade head
   uv run alembic current        # expect 3c87e5412575 (head)
   uv run alembic check          # no drift between models and database
   ```

   `DIRECT_URL` is not needed in the Vercel runtime environment.
4. **Deploy**, then check `https://<your-domain>/health`.

### Automation: `CRON_SECRET` and schedules

- Generate `CRON_SECRET` with `python -c "import secrets;print(secrets.token_urlsafe(48))"`
  and set it in Vercel Production. NEXUS accepts only 32 to 256 characters of
  `A-Z a-z 0-9 _ -`; Vercel accepts shorter values, but those make every tick answer
  `503 automation_not_configured`. Redeploy after setting or changing it.
- `vercel.json` declares a Vercel Schedule `nexus-tick` (`*/15 * * * *`, `POST
  /api/v1/automation/tick`) and a daily `crons` backstop (`30 0 * * *`). Both run only on
  production deployments, and on Hobby with jitter. Vercel sends
  `Authorization: Bearer $CRON_SECRET` automatically.
- Optional, recommended: an external pinger (for example cron-job.org every 5 minutes,
  `POST`, header `Authorization: Bearer <AUTOMATION_PINGER_SECRET>`) for about 5-minute
  reminder precision. Never put a secret in the URL.
- After deploying, `GET /api/v1/automation/status` (owner API key) must report
  `health.configured` and `cron_secret_configured` as `true`; after an hour,
  `last_tick_at`, `ticks_last_24h` and `p90_gap_minutes` show whether ticks arrive.

Full guide: [docs/integrations/vercel-cron.md](docs/integrations/vercel-cron.md).

### Phase 6 manual configuration (owner actions)

1. Apply migration `3c87e5412575` against the direct connection (step 3 above).
2. Set `CRON_SECRET` (and optionally the pinger secret) and redeploy.
3. Optional Calendar writes: reconnect Google with `POST /api/v1/integrations/google/authorize`
   and body `{"capabilities": ["calendar_write"]}` (adds `calendar.events.owned`; add the
   scope to the OAuth consent screen first), then check `capabilities` /
   `missing_capabilities` in `GET /api/v1/integrations/google/status`.
4. Set preferences with `PUT /api/v1/planning/preferences` (working hours, quiet hours,
   briefing, check-in and report times) and `PUT /api/v1/reminders/preferences/{kind}`. A
   user gets automation jobs only once they have a linked Telegram account, a Google
   connection or stored planning preferences.
5. Telegram: register the webhook with `POST /api/v1/integrations/telegram/webhook/register`,
   get a code from `POST /api/v1/integrations/telegram/link-code` and send `/start <code>` to
   the bot.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/README.md](docs/README.md) | Documentation index |
| [docs/architecture.md](docs/architecture.md) | Architecture, module layout, request lifecycle, serverless design |
| [docs/api.md](docs/api.md) | API contract: auth, error envelope and every endpoint |
| [docs/automation.md](docs/automation.md) | Ticks, jobs, leases, retries, briefings, monitoring, troubleshooting |
| [docs/planning.md](docs/planning.md) | The deterministic planning engine |
| [docs/reminders.md](docs/reminders.md) | Reminder defaults, timing, delivery states, recurrence |
| [docs/integrations/telegram.md](docs/integrations/telegram.md) | Telegram bot setup, linking, commands, operations |
| [docs/integrations/google.md](docs/integrations/google.md) | Google Cloud and OAuth setup, sync, Calendar writes, security |
| [docs/integrations/weather.md](docs/integrations/weather.md) | Open-Meteo configuration and caching |
| [docs/integrations/vercel-cron.md](docs/integrations/vercel-cron.md) | Vercel Schedules, Cron and external pinger setup and verification |
| [docs/reference/data-model-v0.prisma](docs/reference/data-model-v0.prisma) | Early data-model draft (reference only; `app/models` is the source of truth) |
| [CHANGELOG.md](CHANGELOG.md) | Changes by phase |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development workflow |
| [SECURITY.md](SECURITY.md) | Reporting issues and secret handling |

## Project structure

```
app/
  main.py          FastAPI app factory and ASGI entrypoint (`app`)
  core/            settings, auth, errors, logging, request-context middleware
  ai/              LLMProvider interface and the Groq provider
  agent/           tool registry and tools, permission policy, executor, approvals,
                   activity log, prompts, context builder, orchestrator
  conversations/   conversation repository and chat-turn service
  telegram/        Bot API client, webhook ledger, handler, commands, linking, rendering
  notifications/   notification service (create, deliver, retry) and channel adapters
  integrations/    credential encryption, Google OAuth, Calendar/Classroom/Gmail sync,
                   Calendar writes, Open-Meteo weather, daily context and deadlines
  domain/          shared contracts (DTOs, JSON shapes) and dedupe keys
  scheduling/      schedule items, class routines, agenda, conflicts, free slots, dates
  tasks/           task service and maintenance job
  planning/        deterministic planning engine and service
  reminders/       reminder timing, lifecycle, dispatch job
  automation/      tick auth, job registry, leases, runner, housekeeping
  briefings/       morning briefing, evening check-in, daily report
  monitoring/      observed external changes, importance rules, notify-once, digest
  documents/       Telegram document import: download, PDF/image, extraction
  api/             health route and v1/ routers
  schemas/         Pydantic request/response models
  database/        Base, URL handling, lazy async engine, session dependency
  models/          SQLAlchemy models and enums
  utils/           secret redaction
migrations/        Alembic environment and versions (initial, 2a37b101d4a5, 915d319284b0,
                   771c97982c18, 3c87e5412575)
scripts/           verify_neon.py: connection and CRUD smoke test
tests/             pytest suite (SQLite by default, PostgreSQL via TEST_DATABASE_URL)
docs/              documentation (see docs/README.md)
vercel.json        Vercel Function, schedule and cron configuration
pyproject.toml     dependencies and tool configuration (ruff, mypy, pytest)
```

## Status

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | FastAPI foundation: health, config, error envelope, request IDs, logging, CORS | Done |
| 2 | Neon connection, SQLAlchemy models, Alembic migrations | Done; verified on Neon |
| 3 | Auth, Groq provider, tool registry, permission policy, approvals, audit log, conversations, orchestrator | Implemented and verified end to end against Groq and Neon |
| 4 | Telegram webhook, linking, commands, approval buttons, notifications | Implemented and verified |
| 5 | Google Calendar, Classroom and Gmail (read-only OAuth), weather, daily context, deadlines | Implemented; OAuth, Calendar/Gmail sync and weather verified live locally; Classroom coursework not yet exercised live |
| 6 | Schedule, tasks, planning engine, reminders, automation tick, briefings, reports, monitoring, document import, opt-in Calendar writes | Implemented and tested locally; **not yet verified on a deployment** |
| 7 | GitHub, optional Notion | Planned |
| 8 | Deployment hardening | Planned |

**Phase 6, implemented and tested locally** (pytest with fakes for Telegram, Google and Groq,
on SQLite and on local PostgreSQL including concurrency tests): schedule items and routines,
tasks and the planning engine, reminders (timing, defaults, dedupe, dispatch, retry, snooze,
recurrence), the tick endpoint (auth, `ce-id` dedupe, throttling, leases, retries, missed
runs, housekeeping), briefings, check-ins, reports and monitoring, the document import
pipeline, Calendar write tools, Telegram commands and buttons, and an end-to-end API flow.

**Phase 6, needs deployment verification** (do not rely on it yet):

- that Vercel accepts the `schedules` key, sends `ce-id` and ticks about every 15 minutes on
  Hobby, that the daily cron fires, and the pinger setup;
- reminders, briefings and check-ins arriving in Telegram on time in production;
- the Phase 6 migration on Neon;
- document extraction with the real Groq text and vision models;
- Calendar writes and the `calendar.events.owned` re-consent against a real Google account;
- Neon compute usage with a tick every 15 minutes.

## Known limitations

- **Single owner.** One bearer secret maps to one user (`OWNER_EMAIL`); one linked Telegram
  account (private chats only); one Google account.
- **Nothing runs without a tick.** If Vercel Schedules, the daily cron and the pinger all
  stop, no reminder, briefing, sync or monitoring run happens. Reminders can be late by the
  gap between ticks (about 5 minutes with a pinger, up to about 30 minutes with Hobby
  Schedules alone); one more than `REMINDER_MAX_LATENESS_MINUTES` late expires instead.
- **"Sent" is not "read".** Telegram gives bots no delivery receipts; a sent message cannot be
  recalled, and a timed-out send is marked `unknown` and never resent.
- **Agent turns run inside the request**, including the Telegram webhook, bounded by
  `AGENT_TURN_TIMEOUT_SECONDS` and `maxDuration` 300 s. No streaming; a second message to a
  busy conversation fails with `409 conversation_busy`.
- **Approval results are not fed back into the conversation**, and approve returns `200`
  even when the action fails (check `status`).
- **Google Testing mode** expires refresh tokens after 7 days, so you reconnect weekly
  (`409 reauthorization_required`). Gmail and Classroom stay read-only; Classroom is a full
  fetch per sync; inferred deadlines are heuristics with a confidence score.
- **Daily report delivery is off by default** (`daily_report_telegram=false`, and the default
  23:30 time falls in the default quiet hours). Briefings skipped for quiet hours or the
  daily cap are not retried that day.
- **Default reminders are created when an item is saved**; an exam confirmed later gets none.
- **Neon compute.** A 15-minute tick wakes the database about 96 times a day; check this
  against your plan.
- **Retention.** `telegram_updates`, `notifications` and `telegram_link_codes` are not purged.
- **Token budgeting is estimated** (about 4 characters per token). The `get_user_profile`
  tool sends the owner's email to Groq.

## Security

- All `/api/v1` routes need `Authorization: Bearer <API_AUTH_SECRET>` (compared in constant
  time), except the Telegram webhook (secret header), the Google OAuth callback
  (single-use state) and the automation tick (`CRON_SECRET` or the pinger secret).
- The admin panel must call NEXUS from its **server**; never ship the secret to a browser.
- Google tokens are encrypted at rest with Fernet (`GOOGLE_TOKEN_ENCRYPTION_KEY`, rotation
  supported); link codes and OAuth state are stored hashed; email bodies are never stored.
- Secrets and connection strings are never logged; audit records are redacted.
- Writes to external systems (Calendar changes, document imports, fixed commitments) need an
  explicit approval.
- `.env` is git-ignored and excluded from Vercel uploads; never commit it.

See [SECURITY.md](SECURITY.md) for reporting vulnerabilities.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

All rights reserved (no license file).
