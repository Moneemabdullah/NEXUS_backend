# Contributing

NEXUS is a personal project; this describes the workflow used in the repository.

## Setup

```bash
uv sync
cp .env.example .env    # local values only; never commit .env
```

See the [README](README.md#quick-start-local-development) for the database and running the API.

## Workflow

1. Branch from `main`: `git switch -c feat/short-description`.
2. Make focused changes. Keep the API contract in [docs/api.md](docs/api.md) and the other
   docs in step with the code.
3. If you change models, add an Alembic migration
   (`uv run alembic revision --autogenerate -m "describe change"`) and review it. Migrations
   are never run automatically.
4. Run the checks below, then open a pull request against `main`.

## Checks

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy app tests
```

Run the PostgreSQL tests too when you touch the database, automation or reminders:

```bash
TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/nexus_test uv run pytest
```

`TEST_DATABASE_URL` must point at a disposable database; the tests create and drop tables.
Tests must not call real external services or use real credentials.

## Commit style

[Conventional Commits](https://www.conventionalcommits.org/), as in the git log:

- `feat(scope): ...` for features, e.g. `feat(telegram): add document intake`
- `test: ...`, `docs: ...`, `build: ...`, `chore: ...`
- one logical change per commit, imperative mood, lower case after the prefix
- no `Co-Authored-By` or other attribution trailers

## Secrets

- Never commit `.env`, `.env.*` (except `.env.example`), tokens, keys or connection strings.
- Use placeholders such as `you@example.com` and `<CRON_SECRET>` in docs and tests.
- Report security problems privately; see [SECURITY.md](SECURITY.md).
