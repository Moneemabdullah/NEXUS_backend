# Changelog

All notable changes, grouped by delivery phase. Version `0.1.0` (see `pyproject.toml`);
nothing has been tagged yet.

## Unreleased

- Documentation: GitHub landing README, documentation index, contributing and security
  guides, issue and pull request templates, this changelog.

## Phase 6: Autonomous planning and daily life management

Implemented and tested locally; not yet verified on a deployment.

- build: add pypdf and Pillow for document extraction
- feat(db): Phase 6 models and migration `3c87e5412575` for planning, reminders and automation
- feat(core): Phase 6 settings, domain contracts and shared dedupe keys
- feat(agent): approval previews, untrusted-context tracking and structured extraction
- feat(google): approval-gated Calendar writes and change hooks
- feat(scheduling): date resolution, conflicts, free slots and schedule items
- feat(documents): document and image routine import with preview and confirm
- feat(tasks): task service with dependencies, recurrence and Classroom tracking
- feat(planning): deterministic planning engine, service and tools
- feat(reminders): reminder engine with honest delivery tracking
- feat(briefings): morning briefing, evening check-in and daily report
- feat(monitoring): proactive change monitoring with quiet hours and caps
- feat(automation): secured tick endpoint, job runner and Vercel schedules
- feat(telegram): document intake, reply binding and plan/reminder views
- test: Phase 6 unit, integration, concurrency and isolation tests
- docs: Phase 6 planning, reminders, automation and setup

## Phase 5: Google integrations and weather

- build: add cryptography for encrypted Google credentials
- feat(db): Phase 5 models and migration `771c97982c18` for Google integrations and weather
- feat(core): integration settings, app factory and credential encryption
- feat(google): read-only OAuth with PKCE, account allow-list and API client
- feat(google): Calendar, Classroom and Gmail sync services
- feat(weather): Open-Meteo weather service with database cache
- feat(context): deadline extraction, daily context and sync coordinator
- feat(agent): read-only integration tools and untrusted-content safeguards
- feat(api): Google integration, calendar, classroom, gmail, weather and context endpoints
- test: Phase 5 integration, OAuth, sync, tool and API tests
- docs: Phase 5 Google integrations and weather

## Phase 4: Telegram integration and messaging agent

- feat(db): Telegram and notification models, channel enums and migration `915d319284b0`
- feat(core): Telegram settings, conversation channel and pending task filter
- feat(telegram): Bot API client, schemas and formatting helpers
- feat(telegram): secure account linking and integration admin endpoints
- feat(telegram): ledger-first webhook with dedup, reclaim and rate limits
- feat(telegram): message handler, commands, rendering and approval buttons
- feat(notifications): channel-independent notification service and API
- test: Phase 4 Telegram, webhook, approval and notification tests
- docs: Phase 4 Telegram integration, notifications and BotFather setup
- feat(agent): `reschedule_task` tool
- feat(telegram): bot command menu with `setMyCommands`
- feat(telegram): quick-reply keyboard, task buttons and view buttons

## Phase 3: AI core

- build: add Groq SDK dependency
- feat(core): API authentication, AI settings and redaction utilities
- feat(db): conversation, message and approval models with migration `2a37b101d4a5`
- feat(ai): LLM provider interface and Groq provider
- feat(agent): tool registry, permission policy, approvals and orchestrator
- feat(api): conversation, agent and approval endpoints
- test: Phase 3 AI core, agent and API tests
- docs: Phase 3 AI core, auth and endpoints
- chore: raise function `maxDuration` and enable greenlet-aware coverage

## Phase 2: Database

- build: add SQLAlchemy, psycopg and Alembic dependencies
- feat(db): async engine, session dependency and database settings
- feat(db): initial data models
- feat(db): Alembic migrations with initial schema
- feat(db): Neon connection verification script
- test(db): database, session and migration tests
- build: exclude migrations and scripts from the Vercel bundle
- docs: README, API contract and architecture docs

## Phase 1: Foundation

- chore: remove the Next.js frontend scaffold
- build: set up the Python project with uv
- feat: FastAPI foundation with health endpoint
- test: foundation test suite
- build: Vercel Python Function configuration
