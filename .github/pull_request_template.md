## Summary

<!-- What does this change and why? -->

## Changes

-

## Checks

- [ ] `uv run pytest` (and with `TEST_DATABASE_URL` if the database, automation or reminders changed)
- [ ] `uv run ruff check .` and `uv run ruff format --check .`
- [ ] `uv run mypy app tests`
- [ ] New migration reviewed (if models changed)
- [ ] Docs updated (`docs/api.md`, README, `.env.example`) where behaviour or settings changed
- [ ] No secrets, `.env` files or personal data included
