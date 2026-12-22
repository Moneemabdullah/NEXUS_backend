# Telegram integration

Telegram is the official NEXUS messaging channel. Through a Telegram bot the owner can chat
with the NEXUS assistant from a phone, run quick commands (`/tasks`, `/today`, `/briefing`),
approve or reject held actions with buttons, and receive notifications.

The bot talks to NEXUS through a **webhook**: Telegram sends every update as an HTTPS `POST`
to `/api/v1/webhooks/telegram` on your NEXUS deployment. There is no polling process and no
background worker (NEXUS runs on Vercel serverless functions).

Contents:

1. [Create the bot with @BotFather](#1-create-the-bot-with-botfather)
2. [Configure the environment](#2-configure-the-environment)
3. [Register the webhook](#3-register-the-webhook)
4. [Link your Telegram account](#4-link-your-telegram-account)
5. [Local development](#5-local-development)
6. [Production on Vercel](#6-production-on-vercel)
7. [Commands](#7-commands)
8. [Approvals in Telegram](#8-approvals-in-telegram)
9. [Notifications](#9-notifications)
10. [Security model](#10-security-model)
11. [Troubleshooting](#11-troubleshooting)

All values below (`<...>`) are placeholders. Never paste a real bot token or secret into
documentation, issues, chats or commits.

## 1. Create the bot with @BotFather

1. In Telegram, open a chat with [@BotFather](https://t.me/BotFather) (check the blue
   verification mark).
2. Send `/newbot`, then choose a display name (e.g. `NEXUS`) and a username that ends in
   `bot` (e.g. `my_nexus_bot`). The username becomes the deep-link host:
   `https://t.me/<bot_username>`.
3. BotFather replies with the **bot token** (`123456789:AA...`). It is the bot's password:
   anyone holding it can act as the bot. Put it only in `.env` / Vercel environment
   variables as `TELEGRAM_BOT_TOKEN`. If it leaks, send `/revoke` to BotFather and update the
   variable.
4. Optional but recommended:
   - `/setdescription` — e.g. "Private assistant for the NEXUS owner. Not a public bot."
   - `/setabouttext` — a one-line summary shown on the bot's profile.
   - `/setcommands` — select the bot and paste this list (one command per line):

     ```
     start - Link your account or show the welcome message
     help - What this bot can do
     status - Link and assistant status
     tasks - Your open tasks
     today - Today's tasks at a glance
     briefing - A short briefing from the assistant
     new - Start a new conversation
     link - How to link this Telegram account
     unlink - Unlink this Telegram account
     ```

5. **Privacy mode:** leave it **enabled** (BotFather default, `/setprivacy` → Enable). NEXUS
   handles **private chats only** and ignores groups, so the bot never needs to read group
   messages. Do not add the bot to groups.

## 2. Configure the environment

All Telegram settings are environment variables (see `.env.example`). Blank values count as
unset; the app always starts without them and Telegram features fail per request instead.

| Variable | Default | Purpose |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | unset | Bot token from BotFather. Never logged or returned. Unset → `503 telegram_not_configured` on endpoints that call Telegram. |
| `TELEGRAM_WEBHOOK_SECRET` | unset | Shared secret Telegram sends in `X-Telegram-Bot-Api-Secret-Token`; 32–256 chars of `A-Z a-z 0-9 _ -`. Unset or invalid → the webhook answers every request with `503 webhook_not_configured`. |
| `TELEGRAM_WEBHOOK_URL` | unset | Public HTTPS URL of the webhook, used by `POST /integrations/telegram/webhook/register`. |
| `TELEGRAM_API_TIMEOUT_SECONDS` | `10` | Total per-call timeout for Bot API requests (max 60; connect ≤ 5 s). |
| `TELEGRAM_LINK_CODE_TTL_MINUTES` | `10` | How long a link code stays valid (1–60). |
| `TELEGRAM_MAX_UPDATES_PER_MINUTE` | `20` | Updates processed per minute per Telegram user. |
| `TELEGRAM_MAX_UNLINKED_UPDATES_PER_HOUR` | `10` | Updates per hour from a sender that is not linked (throttles link-code guessing). |
| `NOTIFICATION_MAX_ATTEMPTS` | `3` | Delivery attempts per notification before it fails. |
| `NOTIFICATION_MAX_INLINE_RETRY_SECONDS` | `3` | Longest Telegram `retry_after` waited for inside a request. |

`TELEGRAM_API_BASE_URL` is for tests only: it is honoured only when `ENVIRONMENT=test`;
otherwise the official `https://api.telegram.org` is always used.

Bot API calls time out after `TELEGRAM_API_TIMEOUT_SECONDS` in total, with at most 5 s to
connect.

The usual NEXUS settings are needed too: `DATABASE_URL` (Telegram state lives in Postgres),
`GROQ_API_KEY` (for chat), `API_AUTH_SECRET` and `OWNER_EMAIL` (for the management
endpoints). Apply migration `915d319284b0` before using Telegram:

```bash
uv run alembic upgrade head
uv run alembic current        # 915d319284b0 (head)
```

### Generate the webhook secret

```bash
openssl rand -hex 32
```

NEXUS requires **32–256 characters** of `A-Z`, `a-z`, `0-9`, `_` and `-` (Telegram's own
charset, with a stricter minimum length). `openssl rand -hex 32` gives 64 valid characters.
(Do not use `openssl rand -base64`: `+`, `/` and `=` are not allowed.) A shorter secret or
one with other characters counts as **not configured**: the webhook answers `503
webhook_not_configured` and `webhook/register` answers `503 telegram_not_configured` with
`details.invalid: ["TELEGRAM_WEBHOOK_SECRET"]`. Store it as `TELEGRAM_WEBHOOK_SECRET`. It is independent of `API_AUTH_SECRET`;
never reuse one for the other.

### Set the webhook URL

```
TELEGRAM_WEBHOOK_URL=https://<your-vercel-domain>/api/v1/webhooks/telegram
```

It must be `https://` and publicly reachable (Telegram supports ports 443, 80, 88 and 8443).
Use your stable production domain, not a per-deployment preview URL that changes with each
deploy.

## 3. Register the webhook

### Option A: through NEXUS (recommended)

With `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` and `TELEGRAM_WEBHOOK_URL` set on the
deployment:

```bash
curl -X POST https://<your-vercel-domain>/api/v1/integrations/telegram/webhook/register \
  -H "Authorization: Bearer <API_AUTH_SECRET>"
```

Response `200`:
`{"registered": true, "url": "https://<your-vercel-domain>/api/v1/webhooks/telegram", "commands_registered": true}`.

Registration also sets the bot's command menu (the "/" Menu button next to the message box)
via `setMyCommands`: `/tasks`, `/today`, `/briefing`, `/new`, `/status`, `/help` and
`/unlink` (defined in `app/telegram/menu.py`). This is best-effort: if Telegram rejects it,
the webhook is still registered and `commands_registered` is `false`; call the endpoint again
to retry. No BotFather `/setcommands` step is needed. Telegram clients may cache the menu
for a short while; reopen the chat to see changes.

NEXUS calls `setWebhook` with the **configured** `TELEGRAM_WEBHOOK_URL` (never a URL derived
from the request), the secret as `secret_token` and `allowed_updates` limited to `message`
and `callback_query`. The secret never appears in the response. An optional body
`{"drop_pending_updates": true}` discards updates Telegram queued while no webhook worked.

Errors: `503 telegram_not_configured` when any of the three variables is missing
(`details.missing` lists which) or the secret is too weak (`details.invalid`), `400 invalid_webhook_url` (not `https`, relative, or with
credentials, a query string or a fragment), `502 telegram_api_error` (Telegram refused, e.g.
the URL is unreachable; `details.error_code` is Telegram's numeric code).

To remove it: `DELETE /api/v1/integrations/telegram/webhook` (optional
`?drop_pending_updates=true`).

### Option B: manually with setWebhook

```bash
curl -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d '{
        "url": "https://<your-vercel-domain>/api/v1/webhooks/telegram",
        "secret_token": "<TELEGRAM_WEBHOOK_SECRET>",
        "allowed_updates": ["message", "callback_query"]
      }'
```

Use the **same** secret as `TELEGRAM_WEBHOOK_SECRET`, otherwise every update is rejected with
401. Commands typed in a shell end up in your shell history; clear it if needed.

### Check the status

```bash
curl https://<your-vercel-domain>/api/v1/integrations/telegram/webhook/status \
  -H "Authorization: Bearer <API_AUTH_SECRET>"
```

```json
{
  "configured_url": "https://<your-vercel-domain>/api/v1/webhooks/telegram",
  "registered_url": "https://<your-vercel-domain>/api/v1/webhooks/telegram",
  "matches": true,
  "pending_update_count": 0,
  "last_error_at": null,
  "last_error_message": null
}
```

`last_error_at` / `last_error_message` are Telegram's own record of the last failed delivery
to the webhook (secrets redacted). `matches: false` means the webhook Telegram has differs
from `TELEGRAM_WEBHOOK_URL`: register again. The manual equivalent is
`https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo`.

`GET /api/v1/integrations/telegram/status` shows the overall state: which variables are
configured, the bot username (from `getMe`), and whether your account is linked.

## 4. Link your Telegram account

Linking proves that a Telegram account belongs to the NEXUS owner. Until it is linked, the
bot only answers with linking instructions: no assistant, no tools, no data.

1. **Get a code** (authenticated, from the admin panel's server or curl):

   ```bash
   curl -X POST https://<your-vercel-domain>/api/v1/integrations/telegram/link-code \
     -H "Authorization: Bearer <API_AUTH_SECRET>"
   ```

   Response `201` (sent with `Cache-Control: no-store`):

   ```json
   {
     "code": "<one-time code>",
     "expires_at": "2026-12-22T14:13:11Z",
     "command": "/start <one-time code>",
     "deep_link": "https://t.me/<bot_username>?start=<one-time code>"
   }
   ```

   `deep_link` is `null` when the bot username cannot be read (token unset or Telegram
   unreachable); use `command` then.

2. **Send it to the bot** within `TELEGRAM_LINK_CODE_TTL_MINUTES` (10 min): open the
   `deep_link` on your phone and press **Start**, or send the `command` text to the bot.
3. The bot confirms the link. From now on your messages go to the assistant.

Rules:

- Codes are random (`secrets.token_urlsafe(24)`), single-use and short-lived. Only their
  SHA-256 hash is stored; the plain code is shown once, in the API response.
- Requesting a new code revokes your older unused codes. At most 5 codes can be issued per
  10 minutes (`429 rate_limited` beyond that).
- Identity is the **numeric Telegram user id**, never the username (usernames can change or
  be taken over).
- One Telegram account per NEXUS user and one NEXUS user per Telegram account. A Telegram
  account already linked to another user cannot be linked (`telegram_account_conflict`).
- **Switching accounts:** while your link is active, redeeming a code from a **different**
  Telegram account is refused (`telegram_account_conflict`). Unlink first (admin API
  `POST /api/v1/integrations/telegram/unlink`, or `/unlink` in the linked chat), then link the
  new account with a new code.
- Wrong, expired, used or revoked codes all get the same generic answer.
- **Unlink** with `POST /api/v1/integrations/telegram/unlink` or `/unlink` in the bot (it asks
  for confirmation with a button). Relinking always needs a new code.
- The `integrations` row with provider `telegram` mirrors the link status.

## 5. Local development

Telegram can only deliver webhooks to a public HTTPS URL, so expose your local server with a
tunnel.

1. Create a **separate test bot** with BotFather. A bot has exactly one webhook, so pointing
   your production bot at your laptop would take production offline.
2. Start NEXUS:

   ```bash
   uv run uvicorn app.main:app --reload --port 8000
   ```

3. Start a tunnel to `localhost:8000`, either

   ```bash
   ngrok http 8000
   # or
   cloudflared tunnel --url http://localhost:8000
   ```

   and note the `https://...` URL it prints.
4. In `.env`, set `TELEGRAM_BOT_TOKEN` (test bot), `TELEGRAM_WEBHOOK_SECRET` (`openssl rand
   -hex 32`) and `TELEGRAM_WEBHOOK_URL=https://<tunnel-host>/api/v1/webhooks/telegram`, then
   restart uvicorn.
5. Register the webhook (Option A with `http://localhost:8000` as the base URL and the dev
   header or bearer auth, or Option B).
6. Check it:

   ```bash
   curl "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo"
   ```

7. Link your account (section 4) and send the bot a message.

Free tunnel URLs change on each restart: re-register the webhook each time. To revert to no
webhook:

```bash
curl -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/deleteWebhook"
```

## 6. Production on Vercel

1. In Vercel → Project Settings → Environment Variables (Production), add
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` and `TELEGRAM_WEBHOOK_URL` (and optionally
   the tuning values). Mark the token and secret as sensitive.
2. Apply migration `915d319284b0` from your machine or CI (`DIRECT_URL` set), then deploy.
3. Register the webhook (section 3) and check `webhook/status`.
4. Link your account (section 4).

**Function duration.** An ordinary message runs a full assistant turn **inside the webhook
request** (bounded by `AGENT_TURN_TIMEOUT_SECONDS`, default 90 s, plus Telegram API calls).
The Vercel function's maximum duration must exceed that, or Vercel kills the request
mid-turn. Telegram itself waits for the response and retries an update that fails or times
out. `vercel.json` pins `maxDuration` to 300 s, and the update ledger (section 10) is built
around it: a redelivery while the first request is still running gets `503
update_in_progress` (Telegram retries later), and an update is only reclaimed once its
`processing` row is older than 330 s, i.e. after its request must have ended. Keep
`AGENT_TURN_TIMEOUT_SECONDS` comfortably below the function limit.

## 7. Commands

Commands work only in a private chat with the bot. Everything except `/start`, `/help` and
`/link` needs a linked account.

| Command | What it does |
| --- | --- |
| `/start` | Welcome message; `/start <code>` links the account (section 4). |
| `/help` | Lists the commands. |
| `/status` | Who you are linked as, whether the AI provider is configured, the environment and the current conversation. |
| `/tasks` | Pending tasks (`todo`, `in_progress`, `blocked`; up to 25 shown). One `list_tasks` call with `pending=true`, through the permission policy and tool executor, so it is audited. |
| `/today` | Overdue and due-today tasks plus today's schedule, read directly from the database (no AI call). |
| `/briefing` | A short daily briefing written by the assistant (a normal assistant turn in your Telegram conversation). |
| `/new` | Starts a new Telegram conversation with your next message; the previous one stays in the history. |
| `/link` | Unlinked: how to link. Linked: how to switch accounts (unlink first, then a new code). |
| `/unlink` | Asks for confirmation (Unlink / Cancel buttons), then unlinks this Telegram account. |

Unlinked senders get linking instructions for `/start`, `/help` and `/link`, and a one-line
"link your account first" reply to anything else.

Any other text is sent to the assistant, in the same way as
`POST /api/v1/conversations/{id}/messages`. Telegram messages continue one per-account
conversation (channel `telegram`), visible in the admin panel's conversation list. Replies
are rendered as safe Telegram HTML and split into several messages when longer than 4096
characters. Messages longer than 4000 characters are refused with a short reply. Non-text
messages (photos, stickers, voice) get "I can only read text messages for now"; edited
messages and other update types are ignored. If the assistant fails (busy conversation,
timeout, AI rate limit, AI not configured), you get a short explanation instead of a reply.

### Buttons

- **Command menu**: the "/" Menu button next to the text box lists the commands. It is set
  with `setMyCommands` when the webhook is registered.
- **Quick-reply keyboard**: after linking, `/start` and `/help`, a persistent keyboard under
  the text box offers 📋 Tasks · 📅 Today · 📰 Briefing · ❓ Help. A tap sends the label, which
  a linked owner's chat maps to the command; from anyone else it is ordinary unlinked text.
  It is removed when you unlink from Telegram.
- **Task buttons**: `/tasks` numbers the first 8 tasks and adds ✅ (mark done) and ⏰
  Tomorrow (due tomorrow at the same local time, or 09:00 if it had no due date). A press
  runs `update_task_status` / `reschedule_task` through the permission policy and the audited
  executor, scoped to the linked owner, then refreshes the list in place. Under the
  `suggest_only` autonomy level the buttons refuse and point you to the chat, where the
  change goes through the normal approval flow.
- **View buttons**: 🔄 Refresh / 📅 Today / 📋 Tasks under `/tasks` and `/today` edit the
  message in place; 📋 Tasks / 📅 Today under the `/briefing` reply send a new message.

Callback data never carries anything but an action and an id; the sender, the chat and the
task's owner are checked on every press.

## 8. Approvals in Telegram

When the assistant wants to run an action that needs approval, it does not run it. After
the turn, NEXUS sends an approval notification (type `approval_request`) with **Approve** and
**Reject** buttons to your linked Telegram chat. This happens for turns sent in Telegram
**and** for turns sent through the HTTP API (`POST /api/v1/conversations…`). It is best
effort: skipped when `TELEGRAM_BOT_TOKEN` is unset or your account is not linked, and the
whole sending loop is limited to 20 s (`APPROVAL_NOTIFY_BUDGET_SECONDS`); a notification cut
off by that limit stays `queued`. Either way the approval can be resolved through
`/api/v1/approvals/{id}/approve|reject` **or** the Telegram buttons; both go through the same
`ApprovalService`.

The message shows the action, the tool, the expiry and **every argument key** (at most 12
fields, each value capped at 200 characters). If anything was shortened, redacted or left
out, it adds: "Some details are shortened or hidden here. Review the full request in NEXUS
before approving."

- The button only carries a pointer (`apr:a:<id>` / `apr:r:<id>`). Pressing it runs the same
  `ApprovalService` as `POST /api/v1/approvals/{id}/approve|reject`, scoped to the linked
  user: only the linked Telegram account, in the linked chat, can resolve it.
- The message is then edited to show the **real** result from the database (`executed`,
  `failed` or `rejected`), and the buttons are removed.
- If the request was already resolved elsewhere or has expired, the message is edited to say
  so and the buttons are removed.
- Typing "approve" or "yes" in the chat is **never** an approval; only the button (or the API)
  resolves a request.

## 9. Notifications

Notifications are messages NEXUS sends to you on its own initiative (approval requests,
results, a test message). Each is stored in the `notifications` table and can be inspected
with `GET /api/v1/notifications`. Send a test with `POST /api/v1/notifications/test`.

| Status | Meaning |
| --- | --- |
| `queued` | Stored, not yet sent, or waiting for a retry at `next_attempt_at`. |
| `sending` | One request has claimed it and is sending it right now. |
| `sent` | Telegram **accepted** the message. It does not mean it was read or delivered to the phone. |
| `failed` | Permanently failed (e.g. `chat_unreachable`: you blocked the bot) or retries exhausted. |
| `unknown` | The send timed out; Telegram may or may not have delivered it. NEXUS never re-sends these automatically, to avoid duplicates. |

- **Idempotent:** a notification with a `dedupe_key` is created once per user; repeating the
  request returns the existing one.
- **No double sends:** delivery first claims the row (`queued` → `sending`) with a
  conditional update, so two concurrent requests cannot both send it.
- **Delivered inline:** delivery happens inside the request that created the notification,
  with at most 2 inline retries:
  - Telegram `429`: a `retry_after` of at most `NOTIFICATION_MAX_INLINE_RETRY_SECONDS` is
    waited for and retried; a longer one leaves the notification `queued` with
    `next_attempt_at = now + retry_after`.
  - Telegram 5xx or network errors: retried after 0.5 s and 1 s, then left `queued` with a
    backoff (`next_attempt_at`, 30 s doubling, max 15 min).
  - Once `attempts` reaches `NOTIFICATION_MAX_ATTEMPTS`, it becomes `failed`
    (`retries_exhausted`).
  - `403` (bot blocked) → `failed` with `chat_unreachable`; other `400`s → `failed`
    (`bad_request`); no linked account → `failed` (`telegram_not_linked`).
- **`error_summary`** holds a short code plus Telegram's redacted description, never the
  message text.
- **`delivered_at` stays empty:** Telegram gives bots no delivery or read receipts.
- **No scheduler yet:** there is no cron that retries queued notifications. A
  `deliver_due()` service method exists for the scheduled-automation phase (Phase 8); it
  first moves `sending` rows older than 10 minutes (a request died mid-send) to `unknown`
  with `error_summary` `stuck_sending` (never resent), then delivers due `queued` rows.

## 10. Security model

- **Webhook authentication.** Every webhook call must carry
  `X-Telegram-Bot-Api-Secret-Token` equal to `TELEGRAM_WEBHOOK_SECRET`, compared in constant
  time. Wrong or missing → `401`; secret not configured → `503` (fail closed). No bearer
  token is used on the webhook.
- **Bounded input.** Bodies over 256 KB → `413`; payloads that are not a valid Telegram
  update → `400`.
- **Durable update ledger.** Each update is recorded in `telegram_updates` (unique
  `update_id`) and committed **before** it is processed. If it cannot be recorded, NEXUS
  answers `503` so Telegram retries. Redeliveries:
  - already finished (`processed`, `ignored`, `failed`) → `200` duplicate, not re-processed;
  - still `processing` and younger than 330 s (its request may still be running) → `503
    update_in_progress`, so Telegram retries later;
  - still `processing` and older than 330 s (its request died) → reclaimed. A reclaimed
    **plain text message is not re-run**, because the dead attempt may already have
    committed tool side effects: it is marked `failed` (`failed:abandoned`) and you get
    "Sorry, I was interrupted before I could finish your last message, so I didn't act on
    it. Please send it again." Reclaimed commands and button presses are re-run (they are
    safe: a second approve just reports that the request is already resolved).
  - If the rate-limit check fails (database error) after the update was recorded, the
    record is deleted again and `503` is returned, so Telegram's retry is processed normally.
- **Failures don't leak.** An unexpected error while handling an update is stored as
  `failed` with only the exception class name, you get a generic apology, and Telegram gets
  `200` (so it does not retry a poisoned update forever).
- **Rate limits** are counted from the ledger (no in-memory state): at most
  `TELEGRAM_MAX_UPDATES_PER_MINUTE` per Telegram user and
  `TELEGRAM_MAX_UNLINKED_UPDATES_PER_HOUR` for senders that are not linked. Rate-limited
  updates get no reply.
- **Identity.** Only the numeric Telegram user id, proven by a single-use hashed link code,
  identifies you. Private chats only. Unlinked senders get linking instructions only: no
  assistant, no tools, no data.
- **Approvals** only through the buttons (or the API), checked against the linked account and
  chat, and scoped by user in `ApprovalService`.
- **Secrets.** The bot token and webhook secret are `SecretStr`, never logged and never
  returned by the API. The Telegram client never logs request URLs (the token is part of
  them), request bodies or message text, and the `httpx`/`httpcore` loggers are held at
  `WARNING` because they would log those URLs.
- **Message text** is not written to logs or to the update ledger; it is stored only as
  conversation messages, like any other chat.

## 11. Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `webhook/status` shows `last_error_message: "Wrong response from the webhook: 401 Unauthorized"` | The `secret_token` registered with Telegram differs from `TELEGRAM_WEBHOOK_SECRET`. Re-register (Option A always uses the configured secret). |
| Webhook answers `503 webhook_not_configured` | `TELEGRAM_WEBHOOK_SECRET` is not set on the deployment, or is shorter than 32 characters / uses other characters than `A-Z a-z 0-9 _ -`. |
| Webhook answers `503 service_unavailable` | The database is unreachable (the update could not be recorded). Telegram retries automatically. |
| Webhook answers `503 update_in_progress` | Telegram redelivered an update that is still being processed (usually a slow agent turn). Normal; Telegram retries later. |
| "I was interrupted… please send it again" | The request handling your message died (e.g. hit the function limit) and Telegram redelivered it; NEXUS does not re-run the turn. Resend the message, after checking whether the action already happened. |
| `last_error_message` mentions timeouts or 5xx | The turn took longer than the function limit, or the app crashed. Check Vercel logs (search for the request id) and section 6. |
| The bot doesn't answer at all | Check `GET /integrations/telegram/webhook/status`: no URL registered, wrong URL, or `pending_update_count` growing. Check that the migration is applied and `TELEGRAM_BOT_TOKEN` is set (replies need it). |
| The bot only sends linking instructions | Your account is not linked (or was unlinked). Request a new code (section 4). |
| "Still working on your previous message" / `conversation_busy` | A previous message in the same conversation is still being answered (one turn at a time). Wait and resend. |
| No reply after many quick messages | You hit `TELEGRAM_MAX_UPDATES_PER_MINUTE` (or the unlinked hourly limit); rate-limited updates are dropped silently. Wait a minute. |
| Notifications are `failed` with `chat_unreachable` | You blocked the bot or deleted the chat. Unblock it and press Start; new notifications will be delivered. |
| Notifications stay `queued` | Telegram asked to retry later (`429`) or was unavailable; there is no scheduler yet to retry them (section 9). |
| `502 telegram_api_error` from a management endpoint | Telegram rejected the call or was unreachable. `details.error_code` is Telegram's numeric code and `details.retryable` says whether retrying may help; Telegram's text is not echoed. |
| `503 telegram_not_configured` | `TELEGRAM_BOT_TOKEN` (or, for `webhook/register`, `TELEGRAM_WEBHOOK_SECRET` / `TELEGRAM_WEBHOOK_URL`) is not set on this deployment; `details.missing` names them. |
| `409 telegram_not_linked` from `POST /notifications/test` | No active linked Telegram account; link first (section 4). |
