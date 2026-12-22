# Durable automation (Phase 6)

NEXUS has no background workers, timers, threads or in-memory queues. All scheduled work runs
inside short HTTP requests ("ticks") to `POST|GET /api/v1/automation/tick`. Each tick reads
durable job rows from PostgreSQL, leases the due ones, runs them within a time budget and
writes the result back. If no tick arrives, nothing runs.

> **Status.** The tick, the job runner and every job handler are implemented and tested
> locally (SQLite and PostgreSQL, including concurrent claiming on PostgreSQL). Scheduled
> automation has **not** been deployed or verified in production. Whether Vercel Schedules
> accepts the `schedules` key, delivers ticks on time and sends the `ce-id` header must be
> checked after deployment (see [integrations/vercel-cron.md](integrations/vercel-cron.md)).

Code: `app/automation/` (`auth.py`, `registry.py`, `schedule.py`, `repository.py`,
`runner.py`, `housekeeping.py`), `app/api/v1/automation.py`, `app/schemas/automation.py`.
Job handlers live in the feature packages (`app/reminders/jobs.py`, `app/briefings/jobs.py`,
`app/monitoring/jobs.py`, `app/planning/jobs.py`, `app/tasks/jobs.py`).

## 1. Where ticks come from

| Source | Configured in | Cadence | Method | Credential | Recorded trigger |
|---|---|---|---|---|---|
| Vercel Schedules (`nexus-tick`) | `vercel.json` `schedules` | `*/15 * * * *` (UTC); Hobby adds up to 15 min of jitter | POST | `Authorization: Bearer $CRON_SECRET` (sent by Vercel) | `vercel_schedule` (request has a `ce-id` header) |
| Vercel Cron safety net | `vercel.json` `crons` | `30 0 * * *` = 00:30 UTC (06:30 Asia/Dhaka); on Hobby anywhere within that hour | GET | `Authorization: Bearer $CRON_SECRET` (sent by Vercel) | `vercel_cron` (user agent starts with `vercel-cron`, no `ce-id`) |
| External pinger (optional, recommended) | e.g. cron-job.org, set up by the owner | every 5 min | POST | `Authorization: Bearer $AUTOMATION_PINGER_SECRET` | `pinger` |
| Opportunistic | Telegram webhook | after each message from the owner | — | — | `opportunistic` |
| Manual | owner API | on request | POST | owner API key | `manual` |

- **Vercel Schedules** is the primary trigger. It is a path target (`"path":
  "/api/v1/automation/tick"`, `"requestMethod": "POST"`). On Hobby the jitter window is always
  15 minutes, so a run lands 0–15 min after each quarter hour; the worst gap between two ticks
  is about 30 min. Path targets are not retried by Vercel and may be delivered more than once;
  the `ce-id` dedupe (§3) absorbs duplicate deliveries.
- **The daily `crons` entry** is an intentional backstop: if Schedules is unavailable, at least
  one tick a day still runs. On Hobby it fires somewhere in 00:00–00:59 UTC. Running both
  against the same path is deliberate; the leases and the tick throttle
  (`AUTOMATION_MAX_TICKS_PER_MINUTE`) make the extra tick harmless.
- **The pinger** is the only way to get reminders within about 5 minutes on Hobby. It uses its
  own secret so it can be rotated or revoked without touching `CRON_SECRET`.
- **Opportunistic dispatch** (`app/telegram/handler.py::_opportunistic_dispatch`): after
  answering a message from the owner, the webhook runs the `reminder_dispatch` job inline
  when it is due and unleased, within `AUTOMATION_OPPORTUNISTIC_BUDGET_SECONDS` (default 5;
  `0` disables it). It never affects the reply. Only reminder dispatch runs this way.
- Static Vercel schedules and crons are active only for **production** deployments. Preview
  deployments do not tick.

## 2. Authentication of the tick

`app/automation/auth.py::verify_tick_request`, run as a route dependency before anything else
(the body is never read):

1. **Secrets in the URL are refused.** Any query parameter named `secret`, `token`, `key`,
   `cron_secret` or `auth` (case-insensitive) → `400 secret_in_query_not_allowed`. The value is
   never read or used as a credential. URLs end up in logs.
2. **No usable secret configured** → `503 automation_not_configured`. A secret counts as
   configured only when it matches `[A-Za-z0-9_-]{32,256}`; a weak or malformed value is
   treated as unset. Vercel itself only requires 16+ characters for `CRON_SECRET`, so a
   secret Vercel accepts can still make **every** tick answer `503`. Changing the secret
   requires a redeploy: Vercel sends the value captured when the deployment went live.
3. Only the `Authorization: Bearer <token>` header is read. The token is compared in constant
   time (`hmac.compare_digest`) with both `CRON_SECRET` and `AUTOMATION_PINGER_SECRET`; both
   comparisons always run. Missing, malformed or wrong → `401 unauthorized`.
4. `API_AUTH_SECRET` (the owner API key) is **never** accepted on the tick.
5. Headers and tokens are never logged. Responses never contain secrets.

After authentication:

- `AUTOMATION_ENABLED=false` → `200 {"ok": true, "disabled": true}` and nothing runs.
- More than `AUTOMATION_MAX_TICKS_PER_MINUTE` (default 6) working ticks started in the last
  60 s → `429 rate_limited`, no work. The throttled tick is recorded with status `throttled`;
  its `ce-id` is not stored, so a later delivery is not blocked.
- A repeated Vercel `ce-id` → `200 {"ok": true, "duplicate": true}`, no work (see below).

Successful response (`TickResponse`, `null` fields omitted):

```json
{
  "ok": true,
  "tick_id": "0b6c…",
  "trigger": "vercel_schedule",
  "jobs_claimed": 3,
  "jobs_succeeded": 2,
  "jobs_failed": 0,
  "jobs_skipped": 1,
  "budget_exhausted": false,
  "runs": [{"job_type": "reminder_dispatch", "status": "succeeded"}]
}
```

`jobs_skipped` counts runs with status `skipped` and jobs released because a precondition was
not met (those have no entry in `runs`).

## 3. Tick ledger and `ce-id` dedupe

Every tick inserts a row into `automation_ticks` (trigger, `external_execution_id`, start and
finish times, counts, `budget_exhausted`, status `running` → `finished`, or `throttled`).

Vercel Schedules sends a `ce-id` execution id that is identical on duplicate deliveries of the
same occurrence. For `vercel_schedule` ticks it is stored in `external_execution_id`; a unique
constraint on `(trigger, external_execution_id)` turns a second delivery into the `duplicate`
response. A `ce-id` that is not 1–128 printable ASCII characters is ignored (not truncated).
Cron and pinger ticks carry no id (NULL), so they are never deduplicated this way; leases make
them safe instead.

## 4. Jobs

There is one `automation_jobs` row per user and job type (unique `(user_id, job_type)`). Rows
are created on demand by `ensure_jobs` (`INSERT … ON CONFLICT DO NOTHING`) at the start of
each tick for **eligible users** — at most 10 active users that have an active Telegram
account, a Google integration or a `planning_preferences` row — and by
`GET /automation/status`.

The catalogue is `app/automation/registry.py::JOB_SPECS`. Lower priority runs first.
Daily times are local wall times in the user's timezone (profile timezone, else
`DEFAULT_TIMEZONE`).

| Job | Cadence | Priority | Min budget / max run (s) | Lateness rule | Enabled by | Handler |
|---|---|---|---|---|---|---|
| `reminder_dispatch` | every tick (interval 1 min) | 10 | 5 / 20 | none (per-reminder lateness) | always | `app.reminders.jobs:run` |
| `google_sync` | every `GOOGLE_SYNC_STALE_MINUTES` (default 30) | 20 | 20 / 120 | none | precondition: Google connected | `app.monitoring.jobs:run_google_sync` |
| `morning_briefing` | daily at `morning_briefing_time` (default 07:30) | 30 | 15 / 60 | missed if > 180 min late | `morning_briefing_enabled` | `app.briefings.jobs:run_morning` |
| `evening_checkin` | daily at `evening_checkin_time` (default 21:00) | 30 | 10 / 30 | missed if > 180 min late or after 02:00 the next day | `evening_checkin_enabled` | `app.briefings.jobs:run_checkin` |
| `plan_generation` | daily 05:00, plus pulled forward when a plan has been dirty ≥ 5 min | 40 | 8 / 30 | missed if > 24 h late | always | `app.planning.jobs:run` |
| `monitor` | every 60 min | 50 | 8 / 30 | none | `monitoring_enabled` | `app.monitoring.jobs:run_scan` |
| `weather_refresh` | every 180 min | 60 | 10 / 30 | none | precondition: `WEATHER_DEFAULT_LOCATION` set | `app.monitoring.jobs:run_weather` |
| `daily_report` | daily at `daily_report_time` (default 23:30) | 70 | 8 / 30 | missed if > 18 h late; Telegram only if ≤ 120 min late | always | `app.briefings.jobs:run_report` |
| `task_maintenance` | daily 04:00 | 80 | 8 / 30 | missed if > 24 h late | always | `app.tasks.jobs:run` |
| `housekeeping` | daily 03:30 | 90 | 5 / 30 | missed if > 24 h late | always | `app.automation.housekeeping:run` |

What each job does:

- **`reminder_dispatch`** — turns due reminders into REMINDER notifications and sends them
  (at most `REMINDER_DISPATCH_BATCH`, default 25, per run), retries queued deliveries
  (`NotificationService.deliver_due`), mirrors notification states onto reminders, and
  re-injects SENT proactive messages of the last 24 h that are missing from the Telegram
  conversation history. A full batch reports `partial`. See [reminders.md](reminders.md).
- **`google_sync`** — `SyncCoordinator.sync(notify=False)` with budget
  `min(remaining − 10 s, GOOGLE_SYNC_BUDGET_SECONDS)` (skipped with `budget_exhausted` below
  5 s), then `MonitoringService.observe_sync` records changes and `notify_pending` sends them.
  Skipped with `not_connected` or the reauthorization code when Google needs reconnecting.
- **`morning_briefing`** — builds the briefing from verified data (daily context, today's
  plan, tasks, reminders, agenda, pending monitored changes, failing automation jobs as a
  note), optionally with a short AI focus note (`BRIEFING_AI_SUMMARY`, needs Groq), and
  sends it to Telegram with dedupe key `briefing:morning:<date>`. When it is not sent (missed,
  Telegram not linked, quiet hours, proactive cap) the day's plan is still regenerated.
- **`evening_checkin`** — lists today's unfinished plan blocks and tasks due today (with
  ✅/½/➡ buttons) and sends it with dedupe key `checkin:<date>`. With
  `checkin_only_when_items` (default true) and nothing to ask about, it is `skipped/no_items`.
- **`plan_generation`** — on the 05:00 occurrence, a manual run, or a day without a plan:
  generates today plus `planning_horizon_days`. On every run: regenerates plans marked dirty
  more than 5 min ago. Unchanged inputs write nothing. See [planning.md](planning.md).
- **`monitor`** — hourly scan: overdue tasks, high/urgent tasks due within 24 h, overlapping
  commitments in the next 7 days, pinned plan blocks that overlap a commitment; then
  `notify_pending` (also delivers changes held during quiet hours).
- **`weather_refresh`** — refreshes the forecast and records a weather change when rain
  probability reaches ≥ 60 % for today or tomorrow and there are outdoor plans; then
  `notify_pending`.
- **`daily_report`** — upserts the day's `daily_reports` row (revision + 1). Sending it to
  Telegram is opt-in (see §9).
- **`task_maintenance`** — materializes recurring task instances through the planning
  horizon, creates assignment tasks for Classroom coursework and counts overdue tasks.
- **`housekeeping`** — see §8.

## 5. Claiming and leases

A tick (`app/automation/runner.py::run_tick`):

1. records the tick (throttle and `ce-id` checks), marks `running` runs older than 330 s
   `abandoned`, runs `ensure_jobs` for eligible users;
2. loops while more than 3 s of the budget (`AUTOMATION_TICK_BUDGET_SECONDS`, default 25 s)
   remain: claims the next job, runs it, records the result;
3. stops when no due job fits, and records `budget_exhausted = true` if due jobs remain.

**Claiming** (`AutomationRepository.claim_next`):

- candidates: enabled, `next_run_at <= now`, lease free or expired, not yet attempted in this
  tick, and whose minimum budget fits what is left; ordered by priority, `next_run_at`, id;
  at most 5. On PostgreSQL the SELECT uses `FOR UPDATE SKIP LOCKED`, so concurrent ticks
  never wait on each other.
- the claim itself is a conditional `UPDATE … SET lease_owner, lease_expires_at WHERE id = …
  AND (lease_expires_at IS NULL OR lease_expires_at <= now)`; only `rowcount == 1` wins. This
  is what makes claiming correct on every database. It commits immediately.
- lease length = `min(remaining, max_seconds) + 2 × GOOGLE_API_TIMEOUT_SECONDS + 30 s`,
  capped at 330 s — longer than Vercel's `maxDuration` (300 s), so a lease expires only after
  the request that held it is dead.
- taking over an expired lease marks that job's leftover `running` runs `abandoned`.
- `finish` writes the result with `WHERE lease_owner = <this tick>`: a tick whose lease
  expired and was taken over cannot overwrite the new holder's state.

Each handler runs in its own database session under `asyncio.timeout(min(remaining,
max_seconds))`. An exception or timeout fails only that run (`failed` with error code
`exception` and the exception class name only, or `timed_out`); the tick continues. Every
step commits, so a request killed mid-way leaves at most one lease behind.

Run history is in `automation_runs`: status `running`, `succeeded`, `partial`, `skipped`,
`failed`, `timed_out` or `abandoned`; `attempt`, `run_key`, `scheduled_for`, `items`,
`error_code`, `error_summary` (redacted, ≤ 300 chars) and `details` (counts and short codes
only).

## 6. Scheduling, missed runs, retries

Pure arithmetic in `app/automation/schedule.py`:

- **Daily jobs** run at a local wall time. Their `run_key` is the local ISO date. After a
  success (or `skipped`), `last_completed_key` is set and the next run is the next day's
  occurrence. Nonexistent local times (DST gap) are normalized; ambiguous ones use the first
  occurrence.
- **Late ticks.** A late tick runs only the latest due occurrence, once; it never runs two
  occurrences. If that occurrence is later than the job's lateness rule, a `skipped` run with
  `error_code = "missed"` is recorded, the key is marked handled, and the job moves to its
  next occurrence.
- **Interval jobs** run `interval` minutes after the previous run and never backfill missed
  intervals.
- **Preference changes.** When `planning_preferences.revision` changes, `ensure_jobs`
  recomputes `next_run_at` of daily jobs and re-applies the preference-linked `enabled` flags
  (`morning_briefing_enabled`, `evening_checkin_enabled`, `monitoring_enabled`).
- **Dirty plans.** When a plan has been marked for regeneration for ≥ 5 min, `ensure_jobs`
  pulls `plan_generation` forward to now (once per dirty episode).
- **Failures** (`failed`, `timed_out`): `consecutive_failures += 1` and `next_run_at = now +
  min(AUTOMATION_RETRY_BASE_SECONDS × 2^(n−1), AUTOMATION_RETRY_MAX_SECONDS)` (defaults 60 s
  and 3600 s). A `retry_after_seconds` returned by the handler wins (bounded to
  [1 s, max]). A daily job retried past its lateness window is recorded missed when next
  claimed. A success resets the counter.
- After `AUTOMATION_MAX_JOB_ATTEMPTS` (default 5) consecutive failures the job stays enabled
  and keeps retrying with backoff, but appears in `GET /automation/failures` with
  `attempts_exceeded: true` and as a note in the next morning briefing.
- **Preconditions.** `google_sync` needs a connected Google integration and `weather_refresh`
  needs `WEATHER_DEFAULT_LOCATION`. When unmet, the job is pushed to its next interval with
  no run row and `last_error = "precondition:google_connected"` or
  `"precondition:weather_location"`, `last_status = "skipped"`. Manual runs skip the
  precondition check.
- **`skipped` results of daily jobs are final for the day.** For example a morning briefing
  scheduled inside quiet hours returns `skipped/quiet_hours`; the runner does not retry a
  daily job after a skip, so that day's briefing is not sent later.

## 7. Idempotency and duplicate prevention

Every job is safe to run more than once:

- leases stop two ticks from running the same job at once;
- daily jobs use `run_key` / `last_completed_key` so one occurrence runs once;
- notifications use deterministic dedupe keys (unique per user): `briefing:morning:<date>`,
  `checkin:<date>`, `report:<date>`, reminder keys, monitoring keys (§10). A second run finds
  the existing notification and returns `skipped/already_sent` instead of sending again;
- monitored changes are inserted with `ON CONFLICT DO NOTHING` on `(user_id, entity_key,
  change_kind, fingerprint)`;
- plan generation is a no-op when the input hash is unchanged.

## 8. Housekeeping

Daily at 03:30 local (`app/automation/housekeeping.py`), one bounded statement each:

- `running` runs older than 330 s → `abandoned`;
- this user's finished runs and all ticks older than `AUTOMATION_RUN_RETENTION_DAYS`
  (default 30) are deleted;
- this user's `external_changes` older than 60 days are deleted;
- this user's document imports past `expires_at` that are not imported, discarded or
  expired → `expired`;
- this user's pending approvals past their TTL → `expired`.

The run's `details` hold the counts (`runs_abandoned`, `runs_pruned`, `ticks_pruned`,
`changes_pruned`, `imports_expired`).

## 9. Morning briefing, evening check-in and daily report

Common gates (`app/briefings/jobs.py`), applied unless the run is a manual (`force`) run:

- **lateness**: briefing and check-in more than 180 min late → `skipped/missed`; the check-in
  is also missed at or after 02:00 local the next day;
- **Telegram not linked** → `skipped/telegram_not_linked`;
- **quiet hours** (`quiet_hours_start`–`quiet_hours_end`, default 23:00–07:00, may cross
  midnight) → `skipped/quiet_hours`;
- **proactive cap**: at least `max_proactive_per_day` (default 12) proactive notifications
  already created today → `skipped/proactive_cap`. Reminders do not count.

A SENT briefing or check-in is appended to the owner's Telegram conversation as an assistant
message with numbered refs, so replies such as "only the first two" resolve to ids.

**Daily report.** The report row is always generated (an upsert). Telegram delivery happens
only when `daily_report_telegram` is true — and it is **false by default**, so with the default
settings the report is **not sent to Telegram**; read it with
`GET /api/v1/reports/daily/{date}`. Even after enabling `daily_report_telegram`, the default
report time 23:30 falls inside the default quiet hours (23:00–07:00): the gate returns
`quiet_hours`, the run is recorded `succeeded` with `details.telegram = "quiet_hours"`, and the
report is not sent later that night or the next morning. To receive it in Telegram, set
`daily_report_telegram: true` **and** move `daily_report_time` before `quiet_hours_start` (for
example 22:30) or move the quiet hours, through `PUT /api/v1/planning/preferences`. Other
`details.telegram` values: `too_late` (more than 120 min late), `not_linked`,
`proactive_cap`.

## 10. Monitoring notifications and the digest

`MonitoringService.notify_pending` (`app/monitoring/service.py`), run by `google_sync`,
`monitor` and `weather_refresh`:

- only changes with importance ≥ `monitoring_min_importance` (default `normal`) are notified;
  lower ones are recorded as `ignored`;
- during quiet hours everything below `critical` stays `pending` (sent by the first run after
  quiet hours, or folded into the morning briefing as `digested`); pending changes older than
  24 h become `suppressed`;
- at most `MONITOR_MAX_NOTIFICATIONS_PER_RUN` (default 5) individual messages per run; the
  rest go into **one digest** message;
- at most `max_proactive_per_day` proactive messages a day; critical changes are exempt from
  this daily cap (not from the per-run limit). When the cap leaves no room, one slot is freed
  for the digest by folding the last non-critical message into it; if there is still no room,
  the rest is `suppressed` and shown in the next briefing.

Dedupe keys of monitoring notifications (shared with the manual Google sync, so a change is
never notified twice by both paths):

| Change | Notification dedupe key |
|---|---|
| new Classroom coursework | `assignment:<record id>` |
| new important email | `email:<record id>` |
| new extracted deadline | `deadline:<deadline id>` |
| updated or cancelled Calendar event | `calendar:<event id>:<sha256[:16] of start, end, status>` |
| anything else | `change:<external_change id>` |
| digest | `digest:<first 16 hex chars of sha256 over the covered keys joined by "\|">` |

The digest lists the keys it covers in its payload under `covered_dedupe_keys`; a change whose
key is already used by a notification, or covered by a digest or sync summary in the last 30
days, is marked notified/digested without sending. Digest rows are claimed with a conditional
UPDATE, so concurrent runs cannot send the same rows twice. A digest shows at most 10 lines
("…and N more").

## 11. Owner endpoints

All use the owner API key (`Authorization: Bearer <API_AUTH_SECRET>`), return
`Cache-Control: no-store`, and report configuration only as booleans.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/automation/status` | `health` (enabled, `cron_secret_configured`, `pinger_secret_configured`, `configured`, `last_tick_at`, `last_tick_trigger`, `ticks_last_24h`, `p90_gap_minutes`) and this user's `jobs` (creates missing job rows) |
| GET | `/api/v1/automation/runs` | run history, newest first; filters `job_type`, `status`; `limit`/`offset` paging |
| GET | `/api/v1/automation/failures` | jobs with `consecutive_failures > 0` (`attempts_exceeded` when ≥ `AUTOMATION_MAX_JOB_ATTEMPTS`) and failed/timed-out/abandoned runs of the last 7 days |
| POST | `/api/v1/automation/jobs/{job_type}/run` | run one job now, synchronously, budget 60 s; `409 job_running` while leased. Daily jobs run for today with `force` (bypasses lateness, quiet hours, the cap and `last_completed_key`, not notification dedupe — a second briefing for the same day is never sent). Does not change the schedule or failure count |
| PATCH | `/api/v1/automation/jobs/{job_type}` | `{"enabled": true\|false}`. For preference-linked jobs the preference wins again the next time the preferences change |

`p90_gap_minutes` (p90 of the gaps between ticks in the last 24 h, needs ≥ 3 ticks) is the best
measure of real precision; reminders use it to label their expected delivery.

## 12. Precision and limitations (honest)

- **Nothing runs without a tick.** If Vercel Schedules, the cron and the pinger all stop,
  no reminder, briefing or sync happens, and nothing is caught up beyond the latest daily
  occurrence within its lateness window.
- **Reminders can be late by up to the gap between ticks**: about 5 min with the pinger,
  up to about 30 min with Vercel Schedules alone on Hobby, and up to a day with only the
  daily cron. A reminder more than `REMINDER_MAX_LATENESS_MINUTES` (default 720) late is
  expired instead of sent.
- **"Sent" does not mean "read".** `sent` only means Telegram accepted the message.
- **A sent reminder cannot be recalled.**
- At most 10 users per tick; one tick has a 25 s budget by default. `google_sync` needs 20 s
  of budget left, so on a busy tick it may wait for the next one.
- **Neon compute cost.** A tick every 15 minutes keeps waking the Neon compute (default
  5-minute auto-suspend): roughly 96 wakes and about 8 hours of active compute per day, more
  with a 5-minute pinger (which keeps it awake almost continuously). Check this against your
  Neon plan's compute hours; widen the schedule or drop the pinger if needed.
- Vercel Schedules is beta; the `schedules` key, the `ce-id` header on path targets and the
  real cadence have not been verified in production.

## 13. Troubleshooting

| Symptom | Check |
|---|---|
| Tick answers `503 automation_not_configured` | Neither secret is set or strong enough (`[A-Za-z0-9_-]{32,256}`). `GET /automation/status` shows `cron_secret_configured` / `pinger_secret_configured`. Redeploy after changing env vars. |
| Tick answers `401` | Wrong or missing `Authorization: Bearer …`. Vercel sends `CRON_SECRET` automatically; the pinger must send `AUTOMATION_PINGER_SECRET`. The owner API key is not accepted. |
| Tick answers `400 secret_in_query_not_allowed` | Remove `?secret=` / `?token=` / `?key=` / `?auth=` / `?cron_secret=` from the URL; use the header. |
| Tick answers `429 rate_limited` | More than `AUTOMATION_MAX_TICKS_PER_MINUTE` ticks in 60 s; slow the pinger down. |
| `last_tick_at` is old / `ticks_last_24h` is 0 | No ticks arrive. Check the Vercel project's Schedules and Cron Jobs pages (production only), the pinger's history, and that the deployment is the current production one. |
| `p90_gap_minutes` around 30 | Only Vercel Schedules on Hobby is ticking; add the pinger for ~5 min precision. |
| Job `last_error = "precondition:google_connected"` | Google is not connected; connect it or ignore (the job just waits). |
| Job `last_error = "precondition:weather_location"` | Set `WEATHER_DEFAULT_LOCATION`. |
| Run `skipped` with `missed` | The tick came too late for the job's lateness rule. Improve tick frequency. |
| Briefing `skipped/quiet_hours` or `proactive_cap` | Briefing time is inside quiet hours, or the daily cap is reached; adjust preferences. |
| Briefing `skipped/telegram_not_linked` | Link Telegram (`POST /integrations/telegram/link-code`). |
| Daily report never arrives in Telegram | Expected with defaults; see §9. |
| Job keeps failing | `GET /automation/failures`; `error_code` and `error_summary` (class name only) say why. Fix, then `POST /automation/jobs/{job_type}/run`. |
| `budget_exhausted: true` on most ticks | Too much due work for 25 s; raise `AUTOMATION_TICK_BUDGET_SECONDS` (validated: budget + 2 × `GOOGLE_API_TIMEOUT_SECONDS` + 20 ≤ 280) or tick more often. |
| Want to stop all automation | `AUTOMATION_ENABLED=false` (ticks answer `{disabled: true}`), or `PATCH /automation/jobs/{job_type}` with `{"enabled": false}` per job. |

## 14. Settings

| Variable | Default | Meaning |
|---|---|---|
| `CRON_SECRET` | — | Bearer secret Vercel sends to the tick (32–256 chars of `A-Z a-z 0-9 _ -`) |
| `AUTOMATION_PINGER_SECRET` | — | Bearer secret of an external pinger; use a different value |
| `AUTOMATION_ENABLED` | `true` | `false` makes ticks no-ops |
| `AUTOMATION_TICK_BUDGET_SECONDS` | 25 | Time budget of one tick (5–240) |
| `AUTOMATION_MAX_TICKS_PER_MINUTE` | 6 | Throttle |
| `AUTOMATION_MAX_JOB_ATTEMPTS` | 5 | Consecutive failures before a job is flagged |
| `AUTOMATION_RETRY_BASE_SECONDS` / `AUTOMATION_RETRY_MAX_SECONDS` | 60 / 3600 | Backoff |
| `AUTOMATION_OPPORTUNISTIC_BUDGET_SECONDS` | 5 | Inline reminder dispatch after an owner message (0 disables) |
| `AUTOMATION_RUN_RETENTION_DAYS` | 30 | History retention |
| `REMINDER_DISPATCH_BATCH` | 25 | Reminders per dispatch run |
| `MONITOR_MAX_NOTIFICATIONS_PER_RUN` | 5 | Individual monitoring messages per run |
| `BRIEFING_AI_SUMMARY` / `BRIEFING_AI_TIMEOUT_SECONDS` | `true` / 15 | Optional AI focus note |

Per-user times, quiet hours, the proactive cap and the enable flags are planning preferences
(`GET|PUT /api/v1/planning/preferences`), not environment variables.
