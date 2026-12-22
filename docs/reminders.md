# Reminders

Reminders are persistent rows in the `reminders` table. They are delivered to Telegram
through the existing `NotificationService`; there is no separate sender. All timing is
computed deterministically in the user's timezone.

| Piece | File |
|---|---|
| Pure timing: offsets, day snapping, defaults, RRULE subset | `app/reminders/timing.py` |
| Service: create, update, cancel, snooze, recompute, dispatch | `app/reminders/service.py` (`ReminderService`) |
| Hook called when a target changes | `app/reminders/hooks.py` (`on_target_changed`) |
| Automation job `reminder_dispatch` (every tick) | `app/reminders/jobs.py` |
| REST API | `app/api/v1/reminders.py` (`/api/v1/reminders`) |
| Agent tools | `app/agent/tools/reminders.py` |

## Targets and the time a reminder counts back from

| `target_type` | Target time | Anchor |
|---|---|---|
| `schedule_item` | `starts_at`; for all-day items or items with no known time, `REMINDER_DEFAULT_HOUR`:00 local (09:00) on that date | start |
| `task` | `due_at`. A task with no due date only accepts an absolute `remind_at` | due |
| `class_slot` | `occurrence_date` + the slot's start time, in the routine's timezone. The date must fall on the slot's weekday and inside the term | start |
| `calendar_event` | `starts_at`; for all-day events, 09:00 local on that date | start |
| `custom` | none: needs `title` and an absolute `remind_at` | start |

## Offsets and limits

- A reminder is either `target time − offset_minutes` or an absolute `remind_at`, never both.
- Offsets:
  - each offset is 0–40320 minutes (28 days);
  - at most 5 distinct offsets per request (the tool accepts a list, the REST API one per
    request).
- **Whole-day offsets snap to a fixed time.** An offset that is at least 1440 minutes and a
  multiple of 1440 snaps to the kind's `day_offset_time` (default `REMINDER_DEFAULT_HOUR`,
  09:00) on the local date `target date − N days`. So "3 days before" a 14:00 exam fires at
  09:00 three local days earlier.
  - If the snapped time is not before the target, the exact offset is used instead.
- **Times in the past.**
  - A computed time up to 5 minutes in the past means "now".
  - Anything older is left out. If every offset is in the past, the request fails with
    `reminder_in_past`.
  - A reminder for a `start`-anchored target must be before the target starts
    (`reminder_after_target`).
- **Absolute times.** The REST API requires a timezone-aware `remind_at`. The agent tool takes
  a local wall time (`remind_at_local`) and resolves it in the user's timezone.
- **DST.** Local times are converted with `zoneinfo`. A local time that does not exist (a DST
  gap) is normalized through UTC, and an ambiguous one takes the first occurrence.

## Defaults per kind

The defaults below are used when the user has no `reminder_preferences` row for the kind. The
user can change them with `PUT /api/v1/reminders/preferences/{kind}`, which takes
`offsets_minutes`, `enabled` and `day_offset_time`. A disabled preference means no
automatic reminders for that kind. Changing a preference does not change existing reminders.

| Kind | Default offsets | Created automatically |
|---|---|---|
| `exam` | 3 days, 1 day, 2 h | yes, when a **confirmed** exam schedule item is saved |
| `assignment` | 1 day, 3 h before due | yes, when an `assignment` task with a due date is created |
| `meeting`, `work_shift` | 30 min | yes, when a confirmed item of that kind is saved through NEXUS |
| `class` | none | no (opt in with a preference) |
| `event` | 60 min | only with an enabled preference row (see the note below) |
| `task`, `preparation` | none | no |
| `custom`, `recurring` | none | no; there are no default offsets for these |

Notes:

- Automatic reminders are created with `origin=default` and are idempotent through their
  dedupe keys. A default that the user cancelled stays cancelled; saving the item again does
  not bring it back.
- Default reminders are applied when an item is **saved** (created or reactivated). An exam
  saved as `tentative` and confirmed later through an update does **not** get default
  reminders automatically. Ask for them explicitly.
- Google Calendar events get no NEXUS reminders by default, because Google already shows its
  own popups.
- The `event` default only applies to fixed-commitment schedule items. In the current code,
  `event` items are not fixed commitments, so the 60-minute event default is never created
  automatically. Create event reminders explicitly.
- If you ask for a reminder without offsets, the kind's defaults (or the user's preference)
  are used. If there are none, the request fails with `no_offsets`: "Say how long before the
  item to remind."

## Dedupe and idempotency

- **Reminder key.** `rem:<target_type>:<target_id or custom-<hash>>:<offset or at:<UTC minute>>`.
  - Class slots add `@<occurrence date>`.
  - Custom reminders hash their title and rule, so two different custom reminders at the
    same minute stay separate.
- **Asking twice** ("remind me 3 days before", twice) returns the existing reminder with
  `duplicate: true`.
- **Re-creating** a cancelled, expired or skipped reminder reactivates it, unless it is a
  default.
- **Notification key.** `reminder:<id>:<epoch of remind_at>`. Each reminder time produces at
  most one notification, even with concurrent dispatchers.

## Lifecycle and delivery

```
scheduled ──(due, dispatched)──> queued ──> sent      (Telegram accepted the message)
    │                                  ├──> failed    (retries exhausted)
    │                                  └──> unknown   (timed out: may have arrived; never resent)
    ├──> cancelled   (user, or the target was cancelled or done)
    ├──> expired     (too late, or the target already started)
    └──> skipped     (target gone, cancelled or done at dispatch time)
```

The `reminder_dispatch` job runs on every automation tick. It also runs opportunistically
after the owner sends a Telegram message, within `AUTOMATION_OPPORTUNISTIC_BUDGET_SECONDS`.
Each run:

1. Selects up to `REMINDER_DISPATCH_BATCH` (default 25) due `scheduled` reminders, ordered by
   `remind_at`. On PostgreSQL it uses `FOR UPDATE SKIP LOCKED`.
2. Marks a reminder `skipped` (`last_error=target_inactive`) if its target is gone, cancelled
   or done.
3. Marks a reminder `expired` if it is more than `REMINDER_MAX_LATENESS_MINUTES` late
   (default 720; `last_error=too_late`), or if its start-anchored target has already started
   (`target_started`).
4. Otherwise:
   - creates a `REMINDER` notification;
   - moves the reminder from `scheduled` to `queued` with a conditional UPDATE (only one
     dispatcher can win);
   - delivers the notification.
5. Retries due notifications (`NotificationService.deliver_due`, 20 at a time) and copies
   notification states onto the reminders:
   - `SENT` → `sent`, with `sent_at`;
   - `FAILED` → `failed`, with `last_error` set to the error code;
   - `UNKNOWN` → `unknown`;
   - a notification waiting for a retry keeps its reminder `queued`.
6. If the batch was full, the job reports `partial`, because more reminders may be due.

**Retries and failures** belong to `NotificationService`, not to the reminder:

- up to `NOTIFICATION_MAX_ATTEMPTS` attempts (default 3);
- short inline retries first;
- after that, a deferred backoff of 30 s × 2^(n−1), capped at 15 minutes, picked up by later
  ticks.

A timed-out send becomes `unknown` and is never resent, because resending could duplicate the
message. The reminder itself is never materialized twice.

### The message

The message reads `<b>Exam</b>: <title>` and then `starts Tue 2026-12-24 14:00 (in 2 d 3 h)`.
Task reminders say `due …` instead, and show `overdue` once the due time has passed.
Custom reminders show their title.

User-written and imported titles are HTML-escaped.

### Late prefix

When a reminder is sent more than 10 minutes after its `remind_at`, the message starts with
*(late — was due HH:MM)*, in local time. Lateness comes from the gaps between ticks (see
below).

### Buttons

- `⏰ 1 h` (`rm:s:<reminder hex>`) snoozes the reminder for 60 minutes.
- `✅ Done` (`rm:d:<reminder hex>`) appears only on task reminders and marks the task done.
- The `/reminders` Telegram view also uses `rm:c:<hex>` to cancel a reminder.

## Snooze

`snooze(reminder_id, minutes=60)` creates a new reminder `minutes` from now for the same
target, with the dedupe key `snooze:<parent id>:<minutes>`. Pressing the button again returns
the same snooze instead of creating another one.

- Allowed range: 1 minute to 24 hours.
- A cancelled parent is refused (409 `cancelled`). So is a target that is already done or
  cancelled (409 `target_inactive`).
- A snooze that would land after a start-anchored target begins is refused
  (`snooze_after_target`).

## Recurrence (custom reminders only)

Only `target_type=custom` reminders can repeat. Any other target gives
`recurrence_custom_only`. The rule supports a subset of RRULE (`timing.parse_rule`); an
optional `RRULE:` prefix is accepted:

- `FREQ=DAILY` or `FREQ=WEEKLY` (required);
- `INTERVAL=1..30`;
- `BYDAY=MO,TU,…`, only with `FREQ=WEEKLY` and `INTERVAL=1`;
- `UNTIL=YYYYMMDD`, a local date, inclusive.

Any other part, including **`COUNT`**, is refused with `invalid_recurrence_rule`, as are
repeated parts.

Each occurrence is a separate row. When an occurrence is queued, or expires, the next one is
created at the same local wall time, skipping occurrences that are already in the past. After
`UNTIL`, nothing more is created.

## Changes to the target

`on_target_changed` is called by:

- schedule item changes (reschedule, cancel, done);
- task changes (due date change, done, cancel);
- monitoring (calendar events that changed or were cancelled);
- `update_calendar_event`.

For the target's `scheduled` reminders:

- **Target cancelled or done.** They are cancelled. When a task is marked done, its pending
  reminders are cancelled.
- **Target time moved.**
  - Offset reminders get a new `remind_at`; the dedupe key stays the same.
  - If the new time is more than 5 minutes in the past, the reminder becomes `expired`
    (`target_moved`).
  - Absolute reminders keep their time; only their target snapshot is updated.
- **Target time removed.** If a task loses its due date, its offset reminders are cancelled
  (`target_time_removed`).
- **Sent reminders** are never touched, and no new reminders are created here.

## Cancelling: a sent reminder cannot be recalled

`POST /api/v1/reminders/{id}/cancel` (or the `cancel_reminder` tool) cancels a `scheduled`
reminder. Cancelling one that is already cancelled, expired or skipped is a no-op. Once a
reminder is `queued`, `sent`, `failed` or `unknown`, it has been handed to Telegram, and
**nothing can recall it**: the request fails with 409 `already_dispatched`.

To change a reminder's time, use `PATCH /api/v1/reminders/{id}` with exactly one of
`offset_minutes` or `remind_at`. Only `scheduled` reminders can be changed (409
`not_scheduled`). Moving a reminder onto the key of another reminder gives 409 `duplicate`.

## Delivery labels: what "scheduled" really means

Each reminder response includes `delivery`, plus `expected_delay_minutes` when it is known.
The assistant is told to state this label honestly.

| `delivery` | When | Meaning |
|---|---|---|
| `in_app_only` | No active Telegram account is linked | Nothing is sent. The reminder is only visible in NEXUS (API and agent). |
| `automation_not_configured` | `AUTOMATION_ENABLED` is false, **or** neither `CRON_SECRET` nor `AUTOMATION_PINGER_SECRET` is usable (32–256 chars of `[A-Za-z0-9_-]`), **or** there was no automation tick in the last 24 h | Saved, but it will **not** be sent on time. It goes out only when automation next runs, or after the user's next Telegram message (opportunistic dispatch). |
| `telegram_scheduled` | Telegram is linked, automation is configured, and at least one tick ran in the last 24 h | NEXUS automation sends it to Telegram around the reminder time. `expected_delay_minutes` is the p90 gap between ticks over the last 24 h (null with fewer than 3 ticks). |
| `google_popup` | Rows with `channel=google_popup` | Google Calendar shows the popup itself. |

`delivery_status` describes the row's state:

- `scheduled`
- `queued_for_telegram`
- `sent_to_telegram`
- `failed`
- `delivery_unknown`
- `cancelled`
- `expired`
- `skipped`

**"Sent" never means "read".** `sent_to_telegram` means only that the Telegram Bot API
accepted the message. Bots get no read receipts.

## Precision and limitations

- **Late by up to one tick gap.** A reminder fires on the first automation tick at or after
  its `remind_at`. With Vercel Schedules every 15 minutes (with jitter), it can be late by
  that much. An external pinger every 5 minutes narrows the gap. If no tick arrives at all,
  nothing is sent, apart from the opportunistic dispatch after a Telegram message. See
  `docs/automation.md`.
- **Quiet hours.** Reminders do **not** follow quiet hours: a reminder at 23:30 is sent at
  23:30. Quiet hours apply to briefings, check-ins and monitoring notices, not to reminders.
- **Expiry.** Reminders more than 12 hours late (by default), or whose target has already
  started, are expired, not sent.
- **No recall.** A sent reminder cannot be recalled.
