# Vercel Schedules, Vercel Cron and the external pinger: manual setup

This guide sets up the triggers that call `POST|GET /api/v1/automation/tick`. How ticks are
processed is described in [../automation.md](../automation.md).

> Scheduled automation has been implemented and tested locally only. It has **not** been
> deployed or verified in production. Do the verification steps at the end before relying on
> reminders or briefings.

What the repository already contains (`vercel.json`, which also sets `"framework": "fastapi"`):

```json
"schedules": {
  "nexus-tick": {
    "schedule": "*/15 * * * *",
    "path": "/api/v1/automation/tick",
    "requestMethod": "POST"
  }
},
"crons": [
  { "path": "/api/v1/automation/tick", "schedule": "30 0 * * *" }
]
```

- `nexus-tick` (Vercel Schedules, beta): every 15 minutes in UTC. On the Hobby plan the jitter
  is always 15 minutes, so each run lands 0–15 min after the quarter hour (worst gap about 30
  min). Path targets are not retried by Vercel and may be delivered more than once; NEXUS
  dedupes them by the `ce-id` header. Keep the name `nexus-tick` stable: renaming a schedule deletes
  it and creates a new one.
- The `crons` entry is an intentional daily backstop at 00:30 UTC (06:30 Asia/Dhaka; on Hobby
  it fires somewhere in 00:00–00:59 UTC). It sends GET. Leases and the tick throttle make the
  extra tick harmless.
- Both send `Authorization: Bearer $CRON_SECRET` automatically when `CRON_SECRET` is set in
  the project's environment variables. You do not configure the header yourself.
- Static schedules and crons are active **only for production deployments**. Preview
  deployments never tick.

## Step 0 — Apply the Phase 6 migration (owner action)

Phase 6 adds the automation, planning, reminder and report tables in migration
`3c87e5412575` (`migrations/versions/20261223_3c87e5412575_phase6_planning_automation.py`,
revises `771c97982c18`). Vercel never runs migrations and nothing in NEXUS runs them
automatically. Apply it yourself from your machine or CI **before** deploying the Phase 6 code,
using the Neon **direct** URL (host without `-pooler`):

```bash
DIRECT_URL='postgresql://<user>:<password>@<direct-host>/<db>?sslmode=require' \
  uv run alembic upgrade head
uv run alembic current     # should print 3c87e5412575 (head)
```

(`migrations/env.py` also reads `DIRECT_URL` from a local `.env`; it refuses a pooled
`-pooler` host.) Rollback, if ever needed: `uv run alembic downgrade 771c97982c18` — this drops
the Phase 6 tables and their data, and rewrites rows that use Phase 6 enum values (for example
new notification types become `system`).

## Step 1 — Generate `CRON_SECRET`

```bash
python -c "import secrets;print(secrets.token_urlsafe(48))"
```

This prints 64 characters of `A-Z a-z 0-9 _ -`. NEXUS only accepts a secret matching
`[A-Za-z0-9_-]{32,256}`; anything weaker is treated as unset and the tick answers `503
automation_not_configured`. Vercel only requires 16+ characters, so a secret Vercel accepts
can still be too short for NEXUS: every tick would then answer 503. Use the command above.

## Step 2 — Set it in Vercel (Production)

1. Vercel dashboard → the NEXUS project → **Settings → Environment Variables**.
2. Add `CRON_SECRET` = `<generate-32+-random-chars>` (the value from step 1), environment
   **Production**, type **Sensitive**.
3. Keep `AUTOMATION_ENABLED` unset or `true`.
4. Redeploy production so the new value is used. This is required: Vercel sends the secret
   captured when the deployment went live, so a changed value takes effect only after a
   redeploy. Vercel will now send
   `Authorization: Bearer <CRON_SECRET>` on every schedule and cron invocation.

Or with the CLI: `vercel env add CRON_SECRET production` and paste the value.

Never put the secret in a URL (`?secret=…` is refused with `400 secret_in_query_not_allowed`)
or in the repository.

## Step 3 (optional, recommended) — External pinger for ~5 minute precision

Vercel Schedules on Hobby gives a tick roughly every 15–30 minutes. For reminders within about
5 minutes, add a free external pinger. It has its own secret, so you can revoke it without
touching `CRON_SECRET`.

1. Generate a second, different secret with the same command as step 1.
2. Set `AUTOMATION_PINGER_SECRET` = `<generate-32+-random-chars>` in Vercel (Production,
   Sensitive) and redeploy.
3. On [cron-job.org](https://cron-job.org) create a cron job:
   - **URL**: `https://nexxusagent.asf.run/api/v1/automation/tick`
   - **Schedule**: every 5 minutes
   - **Request method** (Advanced): `POST`
   - **Headers** (Advanced): `Authorization` = `Bearer <AUTOMATION_PINGER_SECRET>`
   - **Request timeout**: the maximum allowed. NEXUS finishes its work even if the client
     disconnects, but a longer timeout gives cleaner history.
   - Leave the body empty (it is ignored). Do not add query parameters.
4. Save, then use "Test run": expect HTTP 200 with `"trigger": "pinger"`.

Do not ping more often than `AUTOMATION_MAX_TICKS_PER_MINUTE` (default 6) ticks a minute
across all sources, or extra ticks get `429 rate_limited`.

## Step 4 — Verify after deploying

1. Check the deployment is the current **production** deployment, and that the project's
   **Schedules** page lists `nexus-tick` (and **Cron Jobs** lists the daily path). If the build
   rejected the `schedules` key, note it: the daily cron alone means reminders and briefings
   are effectively broken, and the pinger becomes required.
2. Manually call the tick once (replace the placeholder; keep the secret out of shell history
   if you can):

   ```bash
   curl -sS -X POST https://nexxusagent.asf.run/api/v1/automation/tick \
     -H "Authorization: Bearer <CRON_SECRET>"
   ```

   Expected: `200` with `ok`, `tick_id`, `trigger` (`pinger`, because a manual curl has no
   `ce-id`), job counts and `runs`.
3. Check health with the owner API key:

   ```bash
   curl -sS https://nexxusagent.asf.run/api/v1/automation/status \
     -H "Authorization: Bearer <API_AUTH_SECRET>"
   ```

   - `health.configured`, `health.cron_secret_configured` (and `pinger_secret_configured`
     if you set it) must be `true`;
   - after an hour, `health.last_tick_at` should be recent, `ticks_last_24h` should grow, and
     `last_tick_trigger` should show `vercel_schedule` (Schedules sends `ce-id`),
     `vercel_cron` or `pinger`;
   - `health.p90_gap_minutes` (after ≥ 3 ticks) is the real precision: about 5 with the
     pinger, up to about 30 with Schedules alone;
   - `jobs[]` lists the ten jobs with `next_run_at`, `last_status` and `last_error`.
4. `GET /api/v1/automation/runs` shows run history; `GET /api/v1/automation/failures` shows
   failing jobs.
5. In the Vercel dashboard, the Schedules execution history should show `200` responses.
   A `401` means the secret in Vercel differs from the one the deployment reads; a `503` means
   it is missing or too weak.

Until steps 4.1–4.3 have been seen working in production, treat scheduled automation as
unverified.

## Neon compute cost

Every tick wakes the Neon compute if it has auto-suspended (default after 5 idle minutes). A
tick every 15 minutes means roughly 96 wakes and about 8 hours of active compute per day; a
5-minute pinger keeps the compute awake almost all day. Check this against your Neon plan's
compute hours. If it is too much, widen the `nexus-tick` cadence in `vercel.json` (and/or the
pinger interval), at the cost of later reminders.

## Rotating secrets

Generate a new value, update it in Vercel, redeploy. For the pinger, update the header in
cron-job.org at the same time. Old values stop working immediately after the redeploy.

## Turning automation off

Set `AUTOMATION_ENABLED=false` and redeploy (ticks still authenticate and then answer
`{"ok": true, "disabled": true}`), or disable single jobs with
`PATCH /api/v1/automation/jobs/{job_type}` and `{"enabled": false}`.
