# NEXUS documentation

Start with the [project README](../README.md) for setup, deployment and status.

| Document | Description |
| --- | --- |
| [architecture.md](architecture.md) | System architecture: module layout, request lifecycle, agent loop, automation and serverless constraints. |
| [api.md](api.md) | API contract for the admin panel: authentication, error envelope, pagination and every endpoint. |
| [automation.md](automation.md) | Durable automation: the tick endpoint, jobs, leases, retries, briefings, monitoring, limits and troubleshooting. |
| [planning.md](planning.md) | The deterministic planning engine: guarantees, capacity, preferences, warnings and regeneration. |
| [reminders.md](reminders.md) | Reminders: defaults per kind, timing, delivery states, snooze, cancellation and recurrence. |

## Integrations

| Document | Description |
| --- | --- |
| [integrations/telegram.md](integrations/telegram.md) | Telegram bot: BotFather setup, webhook, account linking, commands, buttons, notifications and troubleshooting. |
| [integrations/google.md](integrations/google.md) | Google Calendar, Classroom and Gmail: Cloud Console setup, OAuth, sync, opt-in Calendar writes, security and troubleshooting. |
| [integrations/weather.md](integrations/weather.md) | Open-Meteo weather: configuration, caching and endpoints. |
| [integrations/vercel-cron.md](integrations/vercel-cron.md) | Vercel Schedules, Vercel Cron and external pinger setup and post-deploy verification. |

## Reference

| Document | Description |
| --- | --- |
| [reference/data-model-v0.prisma](reference/data-model-v0.prisma) | Early data-model draft from the removed prototype; reference only, the SQLAlchemy models in `app/models` are the source of truth. |

## Project files

| Document | Description |
| --- | --- |
| [../CHANGELOG.md](../CHANGELOG.md) | Changes grouped by phase. |
| [../CONTRIBUTING.md](../CONTRIBUTING.md) | Development workflow, checks and commit style. |
| [../SECURITY.md](../SECURITY.md) | Reporting vulnerabilities and how secrets and personal data are handled. |
| [../.env.example](../.env.example) | Every environment variable with defaults and limits. |
