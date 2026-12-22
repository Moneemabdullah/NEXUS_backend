# Planning engine

NEXUS builds daily and weekly plans with a deterministic engine. Given the same inputs it always
produces the same plan. The AI model never places blocks itself. It can suggest priority hints,
and it explains plans using the reason codes the engine stored. It cannot override deadlines,
commitments or capacity.

| Piece | File |
|---|---|
| Pure engine (no I/O, no clock, no randomness) | `app/planning/engine.py` (`build_plan`) |
| Input collection (busy time, tasks, existing blocks) | `app/planning/inputs.py` (`collect`) |
| Service (generate, read, move, pin, carry-over, explain) | `app/planning/service.py` (`PlanningService`) |
| Preferences (load, update, optimistic concurrency) | `app/planning/preferences.py` |
| Reason code text | `app/planning/explain.py` |
| Dirty flag | `app/planning/dirty.py` (`mark_plans_dirty`) |
| Automation job `plan_generation` | `app/planning/jobs.py` |

A plan is one `schedules` row per local date, plus its `plan_blocks`. The engine writes only
`plan_blocks`, `schedules` and two planning counters on `tasks` (`last_planned_at`,
`reschedule_count`). It never changes calendar events, schedule items, class slots, task
status or due dates.

## Guarantees

These are enforced by the engine and covered by tests (`tests/test_planning_engine.py`,
`tests/test_planning_invariants.py`):

1. **No overlap.** No block overlaps busy time, personal time, breaks or blocks the planner
   keeps. Commitments are padded by `buffer_minutes`.
2. **Deadlines.** No block ends after its task's deadline. Overdue tasks are the exception:
   they are placed first, as early as possible.
3. **Dependencies.** A task with prerequisites never starts before the last block of each
   prerequisite ends.
4. **Caps.** Each day stays within its capacity (see below), and one task gets at most
   `max_task_minutes_per_day` on any day.
5. **Determinism.** Identical inputs give identical outputs.
6. **Commitments are never moved.** The engine only proposes plan blocks.

All times are aware UTC instants. A "day" is a local calendar date in the user's timezone
(the profile timezone, else `DEFAULT_TIMEZONE`). Local wall times are converted with
`zoneinfo`, so DST days have 23 or 25 hours. Block boundaries are multiples of 5 minutes. On
today's plan, new blocks start at least 10 minutes after "now", rounded up to 5 minutes.

## Inputs

**Busy time** comes from `app.planning.inputs.busy_intervals`:

- calendar events that are not cancelled and not all-day;
- schedule items that are `tentative` or `confirmed`, timed (`time_known` true and not
  all-day) and have an end time;
- class slots of the active routine, within its term (a routine with no term dates is
  always active).

All-day events and items with an unknown time are listed in the plan, but they are not busy
time. Calendar events, class slots and schedule items are padded by `buffer_minutes`.
Breaks and personal time are not padded.

**Tasks**: pending (`todo`/`in_progress`) tasks that are not templates. A parent task with
pending subtasks is treated as a container: only its subtasks are planned. A blocked task is
not planned; it is reported with the warning `blocked`. At most `PLANNING_MAX_TASKS` tasks are
taken (default 200, sorted by due date, priority and creation time). Above that limit the
warning `too_many_tasks` is added.

**Remaining minutes** for each task (`remaining_minutes` in `inputs.py`):

- with an estimate: `estimated − spent`, capped by reported progress at
  `ceil(estimated × (100 − progress) / 100)`;
- without an estimate: `exam_prep_default_minutes` for `exam_prep` tasks, else
  `default_task_minutes`, scaled by progress. The block then carries the reason
  `estimate_assumed`.

## Deadlines and ordering

- A task's deadline is its `due_at`. A due date with no time means 23:59 local on that date.
- An `exam_prep` task linked to an exam has an earlier deadline:
  - with `exam_prep_exclude_exam_day` (the default): the start of the exam day;
  - otherwise: 2 hours before the exam.

  If the task also has its own due date, the earlier of the two wins.
- Tasks are ordered topologically by their dependencies (Kahn's algorithm). Among the tasks
  that are ready, the planner sorts by this key:

  ```
  (band, latest_start, −(priority + hint boost), due, created_at, id)
  band 0: overdue, or due within the horizon
  band 1: exam prep whose exam is within horizon + exam_prep_lead_days
  band 2: other tasks with a due date
  band 3: no due date
  latest_start = last local day before the deadline − ceil(remaining / max_task_minutes_per_day)
  priority: urgent 3, high 2, medium 1, low 0
  ```

- A dependency cycle is reported as unscheduled with the reason `dependency_cycle`.

**Exam preparation** is spread over the last `exam_prep_lead_days` days before the deadline,
counting from today at the earliest. Each day's quota is
`min(ceil_to_15(remaining / lead_days), max_task_minutes_per_day)`. If time is still left
over and the lead days fall inside the horizon, the rest goes into any earlier free day. If
the lead days reach past the horizon, the rest is left for later plans and reported as
`beyond_horizon`. Other tasks are front-loaded: the earliest free time first, up to
`max_task_minutes_per_day` per day.

## Capacity formula

This is the exact computation from `_build_days` in `engine.py`:

```
window(d)    = weekday override for d, else focus_start..focus_end (local)
               override null → no planning that day (capacity 0)
               today: window start = max(window start, now)
cuts(d)      = busy time overlapping the window (commitments padded by buffer_minutes)
               + breaks + personal time (for that weekday)
               + kept blocks (pinned, confirmed, in progress, done, partial, skipped, or already started)
free(d)      = window − cuts, keeping only segments ≥ min_block_minutes
kept(d)      = minutes of kept task blocks that are open (proposed/confirmed/in progress)
               or reported (done/partial)

cap(d) = max(0, min( max_focus_minutes_per_day − kept(d),
                     floor(free_minutes(d) × max_utilization_percent / 100),
                     capacity_override(d) − kept(d)      # only when an override is set
                   ))
```

New task minutes placed on day `d` never exceed `cap(d)`. The utilization cap (default 75%)
is what keeps the planner from filling all free time.

`capacity_override` is set with `PlanningService.set_capacity` (0–720 minutes; past days are
refused). It covers requests like "I only have two hours tomorrow", and it marks the plan
dirty.

Each block is at most `max_block_minutes` long and at least `min_block_minutes` long (or the
remaining minutes, when fewer are left). A continuous run of focus blocks never exceeds
`max_continuous_focus_minutes`. When two blocks are separated by a gap of 1–2 ×
`break_minutes` and the run around that gap would be too long, a `break` block (reason
`focus_break`) is added.

## Overload and warnings

For each day `d`:

```
demand_cum(d) = Σ remaining minutes of tasks whose deadline is before the end of d
cap_cum(d)    = Σ cap of the plan's days up to d
deficit       = demand_cum − cap_cum
```

If the deficit is positive and something is due that day, the warning `overloaded` is added
with `deficit_minutes`, `demand_minutes`, `capacity_minutes` and `task_count`. The plan also
suggests dropping a low or medium priority task (`drop_low_priority`).

The day is a `heavy_day` when fixed commitment minutes plus planned minutes exceed 600.

Work that has a deadline inside the horizon and could not be placed gives the warning
`deadline_risk`, together with the suggestion `extend_due`. A pinned block that now conflicts
with a commitment gives `pinned_conflict`, together with the suggestion `unpin_block`.

Suggestions (at most 5) are returned as `requires_confirmation`. The planner never applies
them itself; the assistant asks the user.

**Unscheduled reasons** are:

- `past_due`
- `no_capacity_before_due`
- `no_free_window`
- `dependency_unmet`
- `dependency_cycle`
- `beyond_horizon`
- `blocked`

Other warnings are `exam_past` (the exam already happened, so no preparation is planned) and
`past_due`.

## Preferences

Preferences are stored in `planning_preferences`, one row per user. A missing row means the
code defaults apply, with the profile's workday seeding the focus window. The row is created
on the first update.

- API: `GET /api/v1/planning/preferences` and `PUT /api/v1/planning/preferences`. The PUT
  body includes the `revision` that was read. A stale revision gives
  409 `revision_conflict`. The tool path skips this check.
- Each update increments `revision` and marks the user's plans dirty.
- Validation errors give 422 `invalid_preferences`. Cross-field checks: `focus_end` must be
  after `focus_start`, and `max_block_minutes` must be at least `min_block_minutes`.

| Field | Default | Bounds |
|---|---|---|
| `focus_start` / `focus_end` | 09:00 / 21:00 (or the profile workday) | end > start |
| `weekday_overrides` | `{}` | `{"0".."6": {start,end} or null}`; 0 = Monday; null = no planning |
| `wake_time` / `sleep_time` | 07:00 / 23:30 | |
| `breaks` | Lunch 13:00–14:00, every day | ≤ 10 windows `{start,end,label?,weekdays?}` |
| `personal_time` | `[]` | ≤ 10 windows; never planned over |
| `buffer_minutes` | 10 | 0–60 |
| `break_minutes` | 15 | 5–60 |
| `max_continuous_focus_minutes` | 90 | 30–240 |
| `min_block_minutes` | 30 | 15–120 |
| `max_block_minutes` | 90 | 15–240 |
| `max_focus_minutes_per_day` | 360 | 60–720 |
| `max_task_minutes_per_day` | 180 | 15–720 |
| `max_utilization_percent` | 75 | 30–100 |
| `planning_horizon_days` | 7 | 1–14 |
| `default_task_minutes` | 60 | 5–720 |
| `exam_prep_default_minutes` | 360 | 15–6000 |
| `exam_prep_lead_days` | 5 | 1–21 |
| `exam_prep_exclude_exam_day` | true | |
| `morning_briefing_enabled` / `_time` | true / 07:30 | |
| `evening_checkin_enabled` / `_time` | true / 21:00 | |
| `checkin_only_when_items` | true | |
| `daily_report_time` | 23:30 | |
| `daily_report_telegram` | **false** | |
| `monitoring_enabled` / `monitoring_min_importance` | true / `normal` | |
| `quiet_hours_start` / `_end` | 23:00 / 07:00 | |
| `max_proactive_per_day` | 12 | 0–50 |
| `auto_track_classroom_assignments` | true | |

The last nine rows (briefing, check-in, report, monitoring, quiet hours and proactive limits)
do not shape plans and are left out of the inputs hash. With the defaults, the daily report
time (23:30) falls inside quiet hours (23:00–07:00), and `daily_report_telegram` is false, so
the report is stored but not sent to Telegram.

## Stability: what moves and what stays

Existing blocks are handled like this:

- **Kept as they are:**
  - pinned blocks;
  - blocks that are `confirmed`, `in_progress`, `done`, `partial` or `skipped`;
  - blocks that already started.
- **A confirmed block** that now overlaps a commitment becomes movable. Its replacement
  carries `moved_due_to_conflict`.
- **A pinned block** is never moved. If it now conflicts with a commitment, the plan reports
  `pinned_conflict` instead.
- **Sticky pass.** Each future `proposed` block of a pending task is kept, with the reason
  `kept_from_previous_plan`, if all of these still hold:
  - it fits the free time;
  - it ends before the deadline;
  - the task still needs that many minutes;
  - its prerequisites are placed before it;
  - the day's caps allow it.

  Otherwise it becomes `moved`. With `force_reshuffle` the sticky pass is skipped.
- Each move increments the block's `move_count`.

A block moves only for one of these reasons:

- a conflict with new busy time;
- the task finished, or its remaining time shrank;
- the block is now past the deadline;
- a prerequisite now ends later;
- a carry-over or a `force_reshuffle` was requested.

Past days are never regenerated. On today's plan, blocks that already started are kept.

**Manual changes:**

- `move_block` with `to=exact` moves a block to an exact time and pins it. If the time
  overlaps a commitment or another block, it is refused with `BlockConflictError`.
- `to=next_free` and `to=tomorrow` find a slot with the same rules the engine uses.
- Each manual move increments the task's `reschedule_count`.
- Only `proposed` and `confirmed` task blocks can be moved.

## Carry-over

`PlanningService.carry_over_unfinished(from_day, to="tomorrow"|"next_free")` is used by the
evening check-in and by "move my unfinished tasks to tomorrow". It:

1. marks the day's open task blocks (`proposed`, `confirmed` or `in_progress`) of pending
   tasks as `moved`, and increments their `move_count`;
2. increments `reschedule_count` on each carried task;
3. regenerates from tomorrow (or from today, for `next_free`) over `planning_horizon_days`.

**Due dates are never changed.** A carried task gets the reason `carried_over`. Once its
`reschedule_count` or the block's `move_count` reaches 3, it also gets `moved_often`: "This
task has been moved N times; consider reducing scope or re-estimating."

## Explanations

Each block stores `reason_codes`, and an `explanation` of at most 500 characters rendered by
`app/planning/explain.py`. This module is the only place where codes become English text.
The text is deterministic and built only from server-computed values: local due and exam
times, minutes, counts and priority.

- `GET /api/v1/planning/blocks/{id}/explanation` and the `explain_plan_block` tool return
  `[{code, text}]`.
- The assistant is instructed to explain plans only from this output.

The codes, in display order:

- `user_pinned`
- `user_confirmed`
- `kept_from_previous_plan`
- `overdue`
- `due_soon` (within 48 h)
- `exam_prep_for`
- `priority` (high or urgent)
- `after_dependency`
- `spread_across_days`
- `daily_task_cap`
- `capacity_override`
- `estimate_assumed`
- `carried_over`
- `moved_due_to_conflict`
- `moved_often`
- `focus_break`
- `earliest_free_slot`

## AI hints

`generate_plan` accepts `hints=[{task_id, boost: -1|0|1, reason ≤ 120 chars}]`, at most 10,
for the user's own pending tasks.

- The boost is added to the task's priority in the sort key, after `band` and
  `latest_start`. It can reorder tasks inside a band, but it never overrides deadlines,
  commitments or caps.
- Hints are stored with the plan (`schedules.meta.hints`). Later regenerations reuse them
  unless new hints are passed; an empty list clears them.

## Regeneration and the dirty flag

`mark_plans_dirty(session, user_id, from_day, now)` sets `needs_regeneration = true` on the
user's existing plans dated `from_day` or later.

- `from_day=None` means the UTC date of `now` minus one day.
- `dirty_since` keeps the first time the plan became dirty, so a stream of continuous changes
  cannot postpone regeneration forever.
- Plans that do not exist yet are not created.

It is called by:

- task changes;
- schedule item and routine changes;
- monitoring (`observe_sync`);
- check-in updates;
- block status changes;
- preference updates.

`set_capacity` marks its own plan dirty.

Plans are regenerated by:

1. an explicit `POST /api/v1/planning/plans/generate` or `/plans/{date}/regenerate`, or the
   `generate_plan` tool;
2. the morning briefing and check-in carry-over;
3. the `plan_generation` automation job (`app/planning/jobs.py`). Its daily occurrence runs at
   05:00 local, or on a forced run, or when today has no plan yet, and generates today plus
   the horizon. **Every tick** it also calls `regenerate_dirty`, which rebuilds plans that
   have been dirty for at least 5 minutes (the debounce), in one engine run over their span
   (capped at 14 days). Dirty plans for past dates are only cleared.

## The stable-hash no-op

Each generation computes `inputs_hash`, the SHA-256 of a canonical JSON of the inputs:

- the engine version, timezone, today's local date, start date and number of days;
- the plan-shaping preferences;
- busy intervals;
- tasks (including whether each deadline has already passed);
- capacity overrides, hints and `force_reshuffle`;
- existing blocks that are inputs rather than earlier output. These are pinned blocks and
  blocks whose status was changed. Unpinned `proposed` blocks are left out, so a plan does not
  change its own hash.

`now` is reduced to today's date and to which deadlines have passed. Running again later on
the same day, with nothing else changed, gives the same hash.

If every plan in the range has the same hash, is not dirty and has been generated before,
`generate` writes nothing and returns `changed: false`. A `force_reshuffle` always writes.
Otherwise blocks are replaced inside one transaction, and `schedules.revision` grows by one.

On PostgreSQL, `generate` first upserts the range's `schedules` rows
(`ON CONFLICT DO NOTHING`), then locks them `FOR UPDATE` in date order. Concurrent
generations of the same days are therefore serialized. On SQLite there is only one writer at
a time.

## Limits

- Plans cover at most 14 days per request (`days` 1–14). The weekly view is the same engine
  over 7 days.
- Plans are only as good as their inputs. Untracked commitments, wrong estimates or a stale
  Google sync give a plan that looks valid but is wrong.
- The engine does not model travel time between places, energy levels or task context
  switching.
- Automatic regeneration needs automation ticks (see `docs/automation.md`). Without ticks,
  plans are regenerated only when you ask for one, or through the morning briefing and
  check-in paths when those run.
