# Google integration (Calendar, Classroom, Gmail)

NEXUS connects to one Google account with **read-only** access to Google Calendar, Google
Classroom and Gmail. It synchronizes your calendar events, courses, coursework,
announcements and email metadata into its database. It derives deadlines from them, and the
assistant can answer questions about them through read-only tools. By default NEXUS can
never send, modify or delete anything in your Google account: it asks for no write scope.

Phase 6 adds one **opt-in** write capability, `calendar_write` (scope
`calendar.events.owned`): with it, and only after you approve each change, NEXUS can create,
change and delete events on your **primary** Google Calendar (section 12). Gmail and
Classroom stay read-only; no scope to send or modify email, or to submit Classroom work,
is ever requested.

One OAuth connection (an `integrations` row with provider `google`) serves all three
services. The connection uses the standard OAuth 2.0 authorization-code flow with PKCE. It
is started by an authenticated API call from your admin panel's server and finished by
Google's browser redirect to NEXUS.

Status: implemented and covered by mocked tests; verified live (locally, on 2026-12-22, against a real Google account): OAuth connect with account check, a full and an incremental sync of Calendar (7 calendars) and Gmail (100 messages, metadata only), Gmail search, Classroom course listing, the daily context, revoke with purge, and Open-Meteo weather. Not yet exercised live: Classroom coursework/announcements (the test account had no active student courses), deadline extraction from real data, Telegram sync notifications, and the deployed Vercel instance.

Contents:

1. [Scopes](#1-scopes)
2. [Google Cloud Console setup](#2-google-cloud-console-setup)
3. [Configure the environment](#3-configure-the-environment)
4. [Encryption key](#4-encryption-key)
5. [Connect your Google account](#5-connect-your-google-account)
6. [Status, disconnect and revoke](#6-status-disconnect-and-revoke)
7. [Synchronization](#7-synchronization)
8. [What is stored](#8-what-is-stored)
9. [Security model](#9-security-model)
10. [Testing each integration](#10-testing-each-integration)
11. [Troubleshooting](#11-troubleshooting)
12. [Calendar changes (Phase 6, opt-in)](#12-calendar-changes-phase-6-opt-in)

All values below (`<...>`, `your-nexus-domain`) are placeholders. Never paste a real client
secret, token or encryption key into documentation, issues, chats or commits.

## 1. Scopes

NEXUS requests exactly these scopes (`app/integrations/google/scopes.py`) and nothing else.
The callback rejects (and revokes) a grant that contains any other scope (`unexpected_scope`).

| Scope | Service | Why |
| --- | --- | --- |
| `openid` | identity | Identifies the Google account (`sub`), to label the connection. |
| `https://www.googleapis.com/auth/userinfo.email` | identity | The account's email, shown as `account_label` in the status. |
| `https://www.googleapis.com/auth/calendar.readonly` | Calendar | Calendar list and events. `calendar.events.readonly` cannot list calendars. |
| `https://www.googleapis.com/auth/classroom.courses.readonly` | Classroom | The courses you are enrolled in. |
| `https://www.googleapis.com/auth/classroom.coursework.me.readonly` | Classroom | Your own coursework, due dates and your own submission state. |
| `https://www.googleapis.com/auth/classroom.announcements.readonly` | Classroom | Course announcements. |
| `https://www.googleapis.com/auth/gmail.readonly` | Gmail | Search and message content for analysis. `gmail.metadata` would forbid search queries and message bodies. |
| `https://www.googleapis.com/auth/calendar.events.owned` | capability `calendar_write` (opt-in, Phase 6) | Create, change and delete events on calendars you own. Requested **only** when `/authorize` is called with `"capabilities": ["calendar_write"]` (section 12). Sensitive, not restricted. |

Never requested: any Gmail send/modify/compose/delete scope, any Classroom write scope,
Classroom rosters or guardians, and Drive.

Google's token response can name two of these scopes differently: `email` for
`userinfo.email`, and the legacy `classroom.student-submissions.me.readonly` for
`classroom.coursework.me.readonly`. Both were seen in live responses. NEXUS maps them to the
full names (`SCOPE_ALIASES`) before checking the grant, so they are not unexpected scopes.

`POST /integrations/google/authorize` may request a subset of services
(`{"services": ["calendar"]}`). The identity scopes are always included. A service counts
as granted only when **all** of its scopes were granted. If you clear a checkbox on
Google's consent screen, that service shows up in `missing_services`, and its syncs and
tools answer `insufficient_scope`.

## 2. Google Cloud Console setup

Do this once, in the [Google Cloud Console](https://console.cloud.google.com/).

### 2.1 Project

1. Create a project (e.g. `nexus-personal`) or select an existing one (top bar → project
   picker).

### 2.2 Enable the APIs

**APIs & Services → Library**, then search for and **Enable** each of:

- **Google Calendar API**
- **Google Classroom API**
- **Gmail API**

The userinfo endpoint that the identity scopes use needs no extra API.

### 2.3 OAuth consent screen

In **APIs & Services → OAuth consent screen** (called **Google Auth Platform → Branding /
Audience / Data access** in newer consoles):

1. **User type: External.** Use Internal only if your account belongs to a Workspace
   organization that you administer.
2. **App information:** app name (e.g. `NEXUS`), user support email, developer contact
   email. A logo is optional; adding one can trigger brand verification.
3. **Scopes (Data access):** add the seven read scopes from section 1, plus
   `calendar.events.owned` if you want Calendar changes (section 12). They must match what
   NEXUS requests, character for character.
4. **Publishing status: Testing.** Under **Test users**, add the Google account you will
   connect. In Testing mode, only listed test users can authorize the app.

#### Sensitive and restricted scopes

- `calendar.readonly` and the three `classroom.*.readonly` scopes are **sensitive**.
  `gmail.readonly` is **restricted**.
- In **Testing** mode no verification is needed, but:
  - Only the listed test users can connect. Google shows an "unverified app" warning; as
    the owner and test user you can continue past it (**Advanced → Go to NEXUS
    (unsafe)**).
  - **Google expires the refresh tokens of Testing-mode apps after 7 days.** After that,
    every Google call fails with `invalid_grant`. NEXUS marks the connection
    `reauthorization_required`, and you must reconnect (section 5). Expect to reconnect
    **once a week**.
- Removing the 7-day limit requires **publishing** the app (In production) and passing
  Google's verification. With a restricted scope (`gmail.readonly`) that includes a
  third-party **security assessment**, which is usually not worth it for a single-owner
  tool. One alternative is to connect without Gmail (`{"services": ["calendar",
  "classroom"]}`), but a published app that keeps only sensitive scopes still needs
  verification.

#### Google Workspace for Education accounts

If the account you connect is a university (Workspace for Education) account, its admin
controls third-party access:

- The admin may **block unconfigured third-party apps**, or allow only trusted ones. You
  then see "Access blocked: … has not been approved by your organization" or
  `access_denied`. Ask the admin to trust the OAuth client ID (Admin console → Security →
  API controls → App access control).
- The admin may disable **Classroom API access** for students. Classroom calls then fail
  with HTTP 403 (see section 11), while Calendar and Gmail may still work.
- Use the same account for Classroom that you use in Classroom itself. A personal Gmail
  account sees only the classes it has joined.

### 2.4 OAuth client ID

**APIs & Services → Credentials → Create credentials → OAuth client ID**:

1. **Application type: Web application.** Name: e.g. `NEXUS backend`.
2. **Authorized redirect URIs:** add
   `https://your-nexus-domain/api/v1/integrations/google/callback`.
   - It must **exactly** match `GOOGLE_REDIRECT_URI` (scheme, host, path, no trailing
     slash).
   - Use your stable production domain, not a per-deployment preview URL.
   - For local development, also add
     `http://localhost:8000/api/v1/integrations/google/callback`. NEXUS accepts an `http`
     redirect URI only for `localhost` / `127.0.0.1` and only outside `production`.
3. **Authorized JavaScript origins:** none needed (no browser JavaScript is involved).
4. Create, then copy the **Client ID** and **Client secret**. The secret is shown again
   later in the console. Treat it like a password.

## 3. Configure the environment

All settings are environment variables (see `.env.example`, "Phase 5" blocks). Blank values
count as unset. The app always starts without them; Google endpoints then answer
`503 integration_not_configured`, with the names (never the values) of the missing or
invalid variables in `details.missing` / `details.invalid`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `GOOGLE_CLIENT_ID` | unset | OAuth client ID (section 2.4). |
| `GOOGLE_CLIENT_SECRET` | unset | OAuth client secret. `SecretStr`, never logged or returned. |
| `GOOGLE_REDIRECT_URI` | unset | `https://your-nexus-domain/api/v1/integrations/google/callback`; must exactly match an authorized redirect URI. It must be `https` with a host, or `http://localhost` / `http://127.0.0.1` outside production; anything else counts as invalid. |
| `GOOGLE_TOKEN_ENCRYPTION_KEY` | unset | One or more comma-separated Fernet keys (section 4). The first encrypts; all decrypt. |
| `GOOGLE_OAUTH_RETURN_URL` | unset | Where the browser is sent after the callback (e.g. your admin panel's integrations page). It receives `?google=connected` or `?google=error&reason=<code>`. Unset → the callback answers with a small JSON document. It must be `https` with a host, or `http://localhost` / `http://127.0.0.1` outside production, and must not contain `user:password@`. An invalid value counts as invalid configuration (`/authorize` answers `503`) and is never redirected to. |
| `GOOGLE_ALLOWED_ACCOUNT_EMAILS` | unset | Comma-separated Google account emails allowed to connect (case-insensitive). Unset → `OWNER_EMAIL`. In production, with neither set, the flow refuses to start (`503`, `details.missing: ["GOOGLE_ALLOWED_ACCOUNT_EMAILS"]`). With exactly one address, the consent URL carries it as `login_hint`. |
| `GOOGLE_OAUTH_STATE_TTL_MINUTES` | `10` | Lifetime of an authorization URL (1–60). |
| `GOOGLE_API_TIMEOUT_SECONDS` | `15` | Total timeout per Google HTTP call, enforced as a hard limit on the whole request (max 60; connect ≤ 5 s). |
| `GOOGLE_SYNC_BUDGET_SECONDS` | `60` | Time budget of one `POST /integrations/google/sync` (max 200). Startup also requires `GOOGLE_SYNC_BUDGET_SECONDS + 2 × GOOGLE_API_TIMEOUT_SECONDS + 20 ≤ 280`, so a sync ends well inside Vercel's 300 s limit. |
| `GOOGLE_SYNC_STALE_MINUTES` | `30` | A source whose last successful sync is older than this is `stale`; tools and `?refresh=true` re-sync it. |
| `GMAIL_SYNC_MAX_MESSAGES` | `100` | Messages listed by a full Gmail sync (1–500). |
| `GMAIL_SYNC_LOOKBACK_DAYS` | `14` | Age window of a full Gmail sync (1–90). |
| `CALENDAR_SYNC_PAST_DAYS` | `7` | Past window of a full Calendar sync (0–90). |
| `CALENDAR_SYNC_FUTURE_DAYS` | `60` | Future window of a full Calendar sync (1–365). |

The usual settings are needed too: `DATABASE_URL`, `API_AUTH_SECRET` and `OWNER_EMAIL`.
Notifications from a sync also need the Telegram settings (see
[telegram.md](telegram.md)). Apply migration `771c97982c18` first:

```bash
uv run alembic upgrade head
uv run alembic current        # 771c97982c18 (head)
```

**Local `.env`:** set the variables above, with
`GOOGLE_REDIRECT_URI=http://localhost:8000/api/v1/integrations/google/callback` (registered
in section 2.4).

**Vercel:** Project Settings → Environment Variables. Add `GOOGLE_CLIENT_SECRET` and
`GOOGLE_TOKEN_ENCRYPTION_KEY` as **Sensitive** variables. Set them per environment
(Production, Preview) with **different encryption keys**. Redeploy after changing a
variable: running deployments keep the old values.

## 4. Encryption key

Google access and refresh tokens are stored only as Fernet ciphertext (AES-128-CBC +
HMAC-SHA256) in `integrations.encrypted_credentials`. The PKCE verifier of a pending
authorization is encrypted the same way.

**Generate** a key:

```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

**Store** it as `GOOGLE_TOKEN_ENCRYPTION_KEY`: in `.env` locally, and as a Sensitive Vercel
variable per environment (never shared between production and preview). Do not commit it
or put it in the admin panel. An invalid key counts as not configured (`503
integration_not_configured`, `details.invalid: ["GOOGLE_TOKEN_ENCRYPTION_KEY"]`).

**Rotate** it:

1. Generate a new key. Set `GOOGLE_TOKEN_ENCRYPTION_KEY=<new key>,<old key>` (new first)
   and redeploy. New writes use the new key; both keys decrypt.
2. Stored credentials are re-encrypted with the new key whenever they are written again:
   on the next token refresh (when the access token is within 2 minutes of expiry, i.e.
   about hourly while NEXUS is used) or on reconnect. To be sure, reconnect Google (section
   5) after deploying, or wait until `token_expires_at` in `GET
   /integrations/google/status` is later than your deployment time plus one hour.
3. Remove the old key (`GOOGLE_TOKEN_ENCRYPTION_KEY=<new key>`) and redeploy.

**Losing the key** (or removing it too early) makes stored credentials undecryptable. The
API then answers `502 credential_decryption_failed`. Disconnect (`POST
/integrations/google/disconnect`) and reconnect. Synced data stays usable; only the tokens
are lost.

## 5. Connect your Google account

The bearer secret must never reach a browser, so the flow is split. Your admin panel's
**server** starts it, and your **browser** completes the consent at Google:

1. The admin panel server calls:

   ```bash
   curl -sS -X POST "$NEXUS/api/v1/integrations/google/authorize" \
     -H "Authorization: Bearer $API_AUTH_SECRET" \
     -H "Content-Type: application/json" \
     -d '{"services": ["calendar", "classroom", "gmail"]}'
   ```

   The body is optional (omitted = all three services). Response `201 Created`:

   ```json
   {
     "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?response_type=code&...",
     "expires_at": "2026-12-22T14:13:11Z",
     "scopes": ["openid", "https://www.googleapis.com/auth/userinfo.email", "..."]
   }
   ```

2. Open `authorization_url` in your browser (the admin panel can redirect to it). It is
   single use and expires after `GOOGLE_OAUTH_STATE_TTL_MINUTES`. Starting a new
   authorization invalidates the previous URL.
3. Pick the account (a listed test user that is also allowed by
   `GOOGLE_ALLOWED_ACCOUNT_EMAILS` / `OWNER_EMAIL`), accept the "unverified app" warning if
   shown, and grant the permissions.
4. Google redirects the browser to `GET /api/v1/integrations/google/callback?code=…&state=…`.
   NEXUS validates the state, exchanges the code (with the PKCE verifier), checks the
   granted scopes, reads the account email from Google's userinfo endpoint, checks it
   against the allowed accounts (it must also be verified by Google), and stores the
   encrypted tokens. A wrong or unverified account is rejected and its token revoked
   (`google_account_not_allowed`; the email is never echoed).
5. The browser lands on `GOOGLE_OAUTH_RETURN_URL?google=connected`, or on
   `GOOGLE_OAUTH_RETURN_URL?google=error&reason=<code>`. `reason` is one of
   `invalid_oauth_state`, `access_denied`, `oauth_failed`, `unexpected_scope`,
   `google_account_not_allowed` and `integration_not_configured`. Without a return URL, the
   callback answers JSON: `{"status": "connected", "account": "<email>", "services": [...]}`,
   or the error envelope. Being public, the callback never names settings: when not
   configured it says only "Google integration is not available." (the authenticated
   `/authorize` names the problem).
6. Run a first sync (section 7).

The flow requests `access_type=offline` and `prompt=consent`, so Google issues a refresh
token each time. Reconnecting replaces the stored tokens:

- If Google omits a refresh token, the stored one is kept, but only when the same Google
  account (same `sub`) reconnects.
- A replaced refresh token is revoked at Google, best effort, after the new connection is
  committed (a failure is only logged).
- Connecting a **different** Google account deletes the previous account's sync states and
  Google-derived data (as `purge_data` does, below) in the same transaction, so the two
  accounts' data never mix.

## 6. Status, disconnect and revoke

```bash
curl -sS "$NEXUS/api/v1/integrations/google/status" -H "Authorization: Bearer $API_AUTH_SECRET"
```

```json
{
  "configured": {"oauth": true, "encryption": true},
  "connected": true,
  "status": "connected",
  "account_label": "<your google email>",
  "granted_services": ["calendar", "classroom", "gmail"],
  "missing_services": [],
  "capabilities": {"calendar_write": false},
  "missing_capabilities": ["calendar_write"],
  "scopes": ["openid", "..."],
  "token_expires_at": "2026-12-22T15:03:11Z",
  "last_synced_at": "2026-12-22T14:05:00Z",
  "last_error": null,
  "connected_at": "2026-12-22T14:03:11Z"
}
```

- `status`: `not_connected`, `connected` or `error`. With `error`, `last_error` is
  `reauthorization_required` when the refresh token was revoked or expired; reconnect.
  `connected` stays `true` in the `error` state (the credentials are still stored), so
  check both fields.
- `last_error` is an error code only, never a message.
- `capabilities` maps each optional write capability (today only `calendar_write`) to
  whether **all** of its scopes are in the stored grant; `missing_capabilities` lists the
  ones that are not. Both are empty/false when not connected.

**Disconnect** (`POST /integrations/google/disconnect`) deletes the stored tokens, the sync
state and any pending (unused) authorization URL locally, so a flow started before the
disconnect cannot complete. Google still lists NEXUS as having access until you remove it at
<https://myaccount.google.com/permissions>. **Revoke** (`POST
/integrations/google/revoke`) first revokes the grant at Google, then does the same local
cleanup. A failed revocation still clears the local tokens and is reported in
`revoke_error`.

Both take an optional body `{"purge_data": true}`. It also deletes the synced Google data:
`external_records`, `extracted_deadlines` from Google sources, the `calendar_events` synced
from Google, and the notifications built from them (`assignment`, `email`, `deadline`,
`calendar_change`). Without it, the synced data stays readable.

```bash
curl -sS -X POST "$NEXUS/api/v1/integrations/google/revoke" \
  -H "Authorization: Bearer $API_AUTH_SECRET" -H "Content-Type: application/json" \
  -d '{"purge_data": false}'
# {"disconnected": true, "revoked": true, "revoke_error": null, "data_purged": false}
```

## 7. Synchronization

There is **no background worker** (NEXUS runs on Vercel serverless functions). Data is
synced only when a request asks for it:

- **Explicit:** `POST /api/v1/integrations/google/sync` (body optional:
  `{"services": ["gmail"], "notify": true}`). It syncs the requested services that were
  granted (all granted services by default), within `GOOGLE_SYNC_BUDGET_SECONDS`.
- **On demand:** agent tools and data endpoints called with `?refresh=true` first sync a
  source whose data is `stale` or `never_synced`, using a small budget: 15 s per service,
  or 10 s per stale service for `GET /context/daily?refresh=true`, which syncs all stale
  services in a single run. A failure never fails the read: the stored data is returned
  with `source_status` describing the problem. While the connection needs reauthorization,
  this check returns `reauthorization_required` at once, without calling Google.
- **Scheduled (Phase 6):** the `google_sync` automation job syncs every
  `GOOGLE_SYNC_STALE_MINUTES` (default 30) when an authenticated automation tick arrives
  (Vercel Schedules, the daily cron or an external pinger). Without ticks nothing syncs on
  its own. See [../automation.md](../automation.md) and [vercel-cron.md](vercel-cron.md).

The response is a report with one result per resource:

```json
{
  "started_at": "...", "finished_at": "...", "notifications_sent": 0,
  "results": [
    {"source": "google_calendar", "resource": "calendar:primary", "outcome": "succeeded",
     "items_upserted": 12, "items_removed": 0, "new_item_ids": [], "changed_item_ids": [],
     "error_code": null, "retry_after_seconds": null, "incremental": true, "finished_at": "..."},
    {"source": "gmail", "resource": "gmail", "outcome": "skipped",
     "error_code": "insufficient_scope", "...": "..."}
  ]
}
```

`outcome` is `succeeded`, `partial` (cut short by the budget, a per-course failure or a lost
lease; the stored data is still valid), `failed` or `skipped` (`insufficient_scope`,
`budget_exhausted`, `reauthorization_required`, `sync_in_progress`, or
`external_rate_limited` with the remaining `retry_after_seconds` while a rate-limit backoff
is running). Every service reports a busy or backed-off resource the same way.

A revoked token never raises inside a service: it returns `failed` /
`reauthorization_required`, and the remaining services are `skipped` with the same code (the
token endpoint is not called again). The route answers `409 reauthorization_required` only
when no service succeeded, fully or partially; otherwise it returns the report.

How each source syncs:

| Source | Resource | First sync | Later syncs |
| --- | --- | --- | --- |
| Calendar | `calendar:<calendar id>`, one per selected (or primary) calendar | `events.list` from `now − CALENDAR_SYNC_PAST_DAYS` to `now + CALENDAR_SYNC_FUTURE_DAYS`, recurring events expanded, deleted ones included; stores `nextSyncToken` | **incremental** with the `syncToken`; HTTP 410 (token expired) → cursor reset and full sync |
| Classroom | `classroom` | active courses, then per course: coursework, your own submissions, announcements (last 60 days) | **full fetch** every time (Classroom has no incremental API); changes detected with `updateTime` + a content hash, so unchanged items are not rewritten or re-notified. A run cut short stores the cursor `course:<id>` (the last course handled) and the next run continues after it |
| Gmail | `gmail` | `newer_than:<GMAIL_SYNC_LOOKBACK_DAYS>d -in:spam -in:trash`, at most `GMAIL_SYNC_MAX_MESSAGES` messages, metadata only; cursor = mailbox `historyId` | **incremental** with `history.list` (message added, labels changed); an expired history id → full sync |

Mechanics:

- **Leases.** Each resource has a row in `integration_sync_states`. A sync takes its lease
  with a conditional UPDATE, so two concurrent requests never sync the same resource. The
  second one gets `skipped` / `sync_in_progress`. The lease lasts the remaining budget +
  2 × `GOOGLE_API_TIMEOUT_SECONDS` + 30 s and is renewed between pages or courses. If it was
  lost (expired and taken by another request), the run stops without writing the sync
  state (`lease_lost`).
- **Cursors** (Calendar sync token, Gmail history id) advance only past fully processed
  data. A partial run resumes where it stopped.
- **Budgets.** A monotonic deadline is checked between Google calls, and page iteration
  stops once it has passed. Each HTTP call is bounded as a whole by
  `GOOGLE_API_TIMEOUT_SECONDS`. Services left over are `skipped` / `budget_exhausted`, and
  the next sync continues. `budget_exhausted` and `course_list_truncated` recorded by a
  partial run are informational: they do not make the source `error`.
- **Rate limits.** A Google 429 (or 403 `rateLimitExceeded` / `userRateLimitExceeded` /
  `quotaExceeded`) stores `retry_after` (from `Retry-After`, else 60 s) on the sync state.
  Syncs of that resource are skipped until then. Nothing retries in a loop.
- **Token refresh.** The access token is refreshed when it expires within 2 minutes, or
  once after a 401. The integration row is locked during the refresh, so concurrent
  requests don't refresh twice.
- **After a sync,** deadlines are re-derived (see "Deadline intelligence" in
  [architecture.md](../architecture.md)) from coursework, emails within
  `GMAIL_SYNC_LOOKBACK_DAYS` and events from the last 30 days. The same step deletes email
  records older than the lookback + 7 days (unless a deadline derived from them is still in
  the future) and `weather_cache` rows expired more than a day ago. `last_synced_at` is set
  when at least one service succeeded fully or partially.

**Notifications** (`"notify": true`, Telegram linked): new coursework, important new
emails (sender and subject only, never the body), changed or cancelled events in the next 7
days, and new deadlines due within 3 days (verified, or inferred with confidence ≥ 0.6). At
most 10 messages per sync; the rest are summarized in one message. Each message has a
dedupe key, so a retried sync never repeats a message.

`GET /integrations/google/sync/status` shows each resource's lease and cursor state.
`GET /context/sync-status` shows each source's freshness (`fresh`, `stale`,
`never_synced`, `not_connected`, `missing_scope`, `error`).

## 8. What is stored

| Stored | Where |
| --- | --- |
| Encrypted access/refresh tokens; granted scopes; token expiry; account email and Google `sub`; per-calendar categories | `integrations` |
| Pending authorization: SHA-256 of the state, encrypted PKCE verifier, requested scopes, expiry (single use) | `oauth_states` |
| Sync bookkeeping: cursor, lease, last attempt/success, short redacted error, failure count, `retry_after` | `integration_sync_states` |
| Calendar events: title, description (truncated to 1000 chars), location, times, all-day flag, status, category, calendar id, link | `calendar_events` (`source = google_calendar`) |
| Classroom courses, coursework (title, truncated description, due date, your submission state, points), announcements (truncated text) | `external_records` |
| Gmail message **metadata**: subject, Gmail's snippet (≤ 300 chars), From and To, received time, labels, importance flags and reasons | `external_records` (`record_type = email`) |
| Deadlines derived from the above | `extracted_deadlines` |

**Not stored:** email bodies (`GET /gmail/messages/{id}` and the `get_email` tool fetch
them live and return them without saving them), attachments (listed by name, type and size
only, never downloaded), search results of `GET /gmail/search`, rosters, other students'
data, and Drive files.

Removed upstream items are not deleted: they get `removed_at` and are excluded from
queries. Deleted Classroom coursework, events cancelled in Calendar (`status: cancelled`)
and messages moved to Spam or Trash are handled this way.

## 9. Security model

- **Read-only by default.** Only the scopes in section 1. Without the opt-in
  `calendar_write` capability no code path can write to Google. With it, the only Google
  write endpoints called are Calendar event insert, patch and delete on the primary
  calendar, from the three approval-gated Calendar tools and from approved document
  imports (section 12). Gmail and Classroom tools are all `read` permission.
- **Encryption at rest.** Tokens are stored only as Fernet ciphertext. They exist in
  plaintext only in memory during a request. `GoogleCredentials` never prints tokens.
- **OAuth hardening.** PKCE (S256) and a 256-bit random `state`. Only its SHA-256 is
  stored. The state is single use (marked used and committed **before** the code
  exchange), expires after `GOOGLE_OAUTH_STATE_TTL_MINUTES`, and is the **only** source of
  the user identity in the callback. Nothing in the callback query can choose the user.
  `include_granted_scopes=false`; unexpected granted scopes are revoked and rejected.
  Only an allowed, Google-verified account email can connect (required in production).
  Google's raw `error` value is never reflected; only fixed reason codes are.
- **Callback responses** carry `Cache-Control: no-store` and `Referrer-Policy: no-referrer`
  and never contain the code or state.
- **No secrets in logs or responses.** Tokens, authorization codes, the client secret and
  `Authorization` headers are never logged or returned. Google is called with the token
  only in the `Authorization` header (never in URLs). Logs carry event names, status codes,
  Google error reasons and counts. Paths are logged without queries, with
  email-address-like segments redacted.
- **Email privacy.** Subjects, snippets, bodies, addresses and Gmail search queries are
  never logged.
- **Untrusted content.** Email text, Classroom descriptions/announcements and event
  descriptions are external data. They are truncated, returned as data (`EmailContent` has
  `untrusted: true` and a `notice`), and the system prompt tells the model never to follow
  instructions found in them. Integration tool results reach the model in the current turn
  only: stored conversation messages and `agent_activities` keep a stub (counts, ids,
  freshness), and the `search_gmail` query is stored as `"[omitted]"`. Gmail and
  Classroom tools are read-only, so a prompt injection in an email cannot make NEXUS send
  email or change Classroom. Once a turn has read untrusted content, every `write` tool in
  that turn needs approval, even at autonomy levels that would otherwise run it
  (`app/agent/policy.py`, rule 5); Calendar writes need approval in every case.
- **User isolation.** Every query is scoped by the authenticated user's id. Tools take no
  user id. Credentials are loaded only for the requesting user.
- **Personal data is not cached:** every Phase 5 data endpoint answers
  `Cache-Control: no-store`.

## 10. Testing each integration

Use these calls from a terminal or the admin panel **server**, never from a browser:

```bash
export NEXUS=https://your-nexus-domain        # or http://localhost:8000
export API_AUTH_SECRET=<your secret>          # server-side only
AUTH=(-H "Authorization: Bearer $API_AUTH_SECRET")
```

1. **Configuration and connection:**
   `curl -sS "${AUTH[@]}" "$NEXUS/api/v1/integrations/google/status"`. Expect
   `configured.oauth` and `configured.encryption` to be `true`, then connect (section 5).
2. **Calendar:**

   ```bash
   curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
     -d '{"services": ["calendar"]}' "$NEXUS/api/v1/integrations/google/sync"
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/calendar/calendars"            # live calendar list
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/calendar/events/upcoming?days=7"
   curl -sS -G "${AUTH[@]}" "$NEXUS/api/v1/calendar/conflicts" \
     --data-urlencode "start=2026-12-22T00:00:00+06:00" \
     --data-urlencode "end=2026-12-29T00:00:00+06:00"
   ```

3. **Classroom:**

   ```bash
   curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
     -d '{"services": ["classroom"]}' "$NEXUS/api/v1/integrations/google/sync"
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/classroom/courses"
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/classroom/assignments?status=upcoming"
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/classroom/announcements?days=14"
   ```

4. **Gmail:**

   ```bash
   curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
     -d '{"services": ["gmail"]}' "$NEXUS/api/v1/integrations/google/sync"
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/gmail/important?days=7"
   curl -sS -G "${AUTH[@]}" "$NEXUS/api/v1/gmail/search" --data-urlencode "q=newer_than:2d"
   curl -sS "${AUTH[@]}" "$NEXUS/api/v1/gmail/messages/<message_id>"   # live, not stored
   ```

5. **Combined:** `curl -sS "${AUTH[@]}" "$NEXUS/api/v1/context/daily?refresh=true"`,
   `.../context/deadlines`, `.../context/sync-status`.
6. **Through the assistant:** send "What's due this week?" to
   `POST /api/v1/conversations` (or in Telegram) and check `GET /api/v1/agent/activity`
   for `tool.get_upcoming_deadlines`.

Automated tests (`tests/test_google_*.py`, `tests/test_gmail.py`, `tests/test_sync_*.py`,
`tests/test_api_google_integration.py`, `tests/test_api_integrations.py`, …) mock every
Google call with `tests/google_fakes.py` and never touch the network.

## 11. Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `503 integration_not_configured` | A variable is missing or invalid; `details.missing` / `details.invalid` name it. A common cause is an `http://` redirect URI in production, or a malformed Fernet key. |
| Google shows `Error 400: redirect_uri_mismatch` | `GOOGLE_REDIRECT_URI` differs from the client's authorized redirect URIs (scheme, host, port, path, trailing slash). Fix either side; console changes can take a few minutes. |
| Google shows "Access blocked: … has not completed the Google verification process" | The account is not a test user. Add it under OAuth consent screen → Test users. |
| Redirect with `reason=access_denied` | You cancelled consent, or a Workspace (school) admin blocks the app. See section 2.3. |
| Redirect with `reason=invalid_oauth_state` | The URL expired (`GOOGLE_OAUTH_STATE_TTL_MINUTES`), was already used, or was replaced by a newer `authorize` call. Start again. |
| Redirect with `reason=oauth_failed` | The code exchange failed (wrong client secret, code reused, or the redirect URI differs from the one used at authorize time). Check the client ID/secret pair. |
| Redirect with `reason=unexpected_scope` | Google returned a scope NEXUS never requests; the grant was revoked. Check the consent screen's scope list. (`email` and `classroom.student-submissions.me.readonly` in a token response are known aliases and accepted; see section 1.) |
| Redirect with `reason=google_account_not_allowed` | The chosen account is not in `GOOGLE_ALLOWED_ACCOUNT_EMAILS` (or `OWNER_EMAIL`), or Google has not verified its email. The grant was revoked. Connect the allowed account, or fix the setting. |
| `503 integration_not_configured` with `GOOGLE_ALLOWED_ACCOUNT_EMAILS` or `GOOGLE_OAUTH_RETURN_URL` | Production needs an allow-list (`GOOGLE_ALLOWED_ACCOUNT_EMAILS` or `OWNER_EMAIL`); the return URL must be `https` (local `http` only outside production) without `user:password@`. |
| `409 reauthorization_required` (or status `error` / `last_error: reauthorization_required`) about 7 days after connecting | `invalid_grant`: Testing-mode refresh tokens expire after 7 days, or access was revoked or the password was changed. Reconnect (section 5). |
| `409 integration_not_connected` | Never connected, or disconnected. Connect (section 5). |
| `403 insufficient_scope`, or sync results `skipped` / `insufficient_scope` | A permission was unchecked at consent. `missing_services` in the status lists it. Reconnect and grant it. |
| `403 google_access_denied`, or results `failed` / `partial` with `google_access_denied` | Most often the API is not enabled in your Cloud project (Google reports `accessNotConfigured` / `SERVICE_DISABLED`; seen in live testing). Enable the Calendar, Classroom or Gmail API in **APIs & Services → Library**; it can take a few minutes to take effect. For Classroom it can also mean the school admin disabled API access; ask the admin. |
| `503 external_rate_limited`, or `skipped` / `external_rate_limited` | Google quota or rate limit. Wait for `retry_after_seconds`; syncs of that resource are paused until then. |
| `504 external_timeout` / `502 external_service_error` | Google was slow or unavailable. Retry later; stored data stays readable. |
| `502 credential_decryption_failed` | The encryption key changed or was lost (section 4). Disconnect and reconnect. |
| The callback on a preview deployment returns a Vercel login page | Vercel Deployment Protection blocks Google's redirect. Use the production domain for `GOOGLE_REDIRECT_URI`. |
| Data looks old | Check `GET /context/sync-status`; call `POST /integrations/google/sync` or use `?refresh=true`. Check `GET /automation/status`: scheduled sync runs only when ticks arrive. |

## 12. Calendar changes (Phase 6, opt-in)

Status: implemented and covered by mocked tests (`tests/test_google_calendar_write.py`,
`tests/test_documents_tools.py`). Not yet verified against a real Google account or on the
deployed instance.

### 12.1 Enable it (re-consent)

Calendar writes need the `calendar_write` capability, scope
`https://www.googleapis.com/auth/calendar.events.owned` ("see, create, change and delete
events on Google calendars you own"). It is never requested unless you ask for it, and it
does not replace `calendar.readonly` (reading and sync keep using the read scope).

1. In the Google Cloud console, add `calendar.events.owned` to the consent screen's data
   access (section 2.3). It is a sensitive scope; in Testing mode no verification is needed.
2. Reconnect with the capability. Your admin panel's server calls:

   ```bash
   curl -sS -X POST "$NEXUS/api/v1/integrations/google/authorize" \
     -H "Authorization: Bearer $API_AUTH_SECRET" \
     -H "Content-Type: application/json" \
     -d '{"capabilities": ["calendar_write"]}'
   ```

   `capabilities` accepts exactly one value, `calendar_write`; `services` may be given as
   well. With an existing connection, the services and capabilities already granted are
   requested again too, so adding `calendar_write` never drops read access. The returned
   `scopes` include `calendar.events.owned`.
3. Open `authorization_url` and allow the Calendar permission on Google's consent screen
   (granular consent lets you untick it; then the capability is simply not granted).
4. Check `GET /api/v1/integrations/google/status`: `capabilities.calendar_write` is `true`
   and `missing_capabilities` is `[]`.

Removing the capability: a later `/authorize` call re-requests what is already granted, so
the capability is not dropped by reconnecting. Disconnect or revoke (section 6) and connect
again without `capabilities`, or remove NEXUS's access at
<https://myaccount.google.com/permissions>.

Every write first checks that both the `calendar` read service and `calendar_write` are in
the stored grant; otherwise the tool refuses with `insufficient_scope` and tells you to
reconnect with `capabilities ["calendar_write"]`. This check runs when the approval is
proposed (no doomed approval is created) and again when it executes.

### 12.2 What the tools can do

Three agent tools (`app/agent/tools/calendar_write.py`), all on the **primary** calendar:

| Tool | Permission | What it does |
| --- | --- | --- |
| `create_calendar_event` | `write`, always requires approval | New event: title (≤ 200), local date and start time plus `end_time` or `duration_minutes` (never guessed), or `all_day` (optionally `end_date`); optional timezone (IANA, default your zone), location (≤ 300), description (≤ 2000), popup reminders, and a NEXUS `schedule_item_id` to link. |
| `update_calendar_event` | `write`, always requires approval | Changes title, date, times, duration, location, description or reminders of an event by its NEXUS `event_id`. An all-day event can only have its date moved. `""` clears location or description. |
| `delete_calendar_event` | `sensitive`, always requires approval | Deletes an event by its NEXUS `event_id`. Approval is needed even at the most autonomous level. |

Approved document imports (`import_document_items` with "add to Google", see
`docs/integrations/telegram.md` section 10.3) can also create up to 20 events, with weekly
classes as recurring events (`FREQ=WEEKLY;BYDAY=..;UNTIL=<term end>`); they need the same
capability and the same approval.

Every Calendar write needs your approval: nothing changes until you press Approve in
Telegram or call `POST /api/v1/approvals/{id}/approve`. Before the approval is created the
server computes a preview (never written by the model): local times with weekday and time
zone, before → after for updates, conflicts with other commitments (stored events, plus
Google's freeBusy beyond the synced window), the target calendar, the reminders, and for
updates and deletes the event's `etag`.

Limits and safeguards:

- **Only events you organize.** Update and delete refuse events stored only in NEXUS,
  events already cancelled, events whose organizer is someone else or unknown, and events
  without a known Google id.
- **No attendees, invitations, meeting links or recurrence** in the tool schemas. Every
  request sends `sendUpdates=none`, so Google sends no emails. The request body is built
  only from validated fields plus a private `nexus_key` extended property.
- **Reminders:** at most 5 popup overrides, each 0 to 40320 minutes (four weeks). Omit to
  keep the calendar's defaults; `[]` for none.
- **No silent overwrite.** Update and delete send `If-Match: <etag>` with the etag you
  approved. If the event changed at Google after approval, Google answers 412 and the tool
  fails with `event_changed` instead of overwriting. Deleting an already deleted event
  counts as done.
- **Idempotent create.** The Google event id is derived from a stable seed (the approval
  id, or the import item), so a retried or ambiguous insert (timeout, 5xx) never creates a
  second event: NEXUS looks the id up and reports `already_existed` or re-confirms it.
- **No retries** beyond the one resend after a token refresh. A timeout reports that the
  change could not be confirmed; check the calendar before asking again.
- Results are stored in `calendar_events` right away (deleted events marked `cancelled`); a
  new recurring series appears after the next sync.
- Results and previews may quote event titles from Google, which are untrusted:
  `persist_output=False` keeps only ids, statuses and times in stored history, and Telegram
  escapes previews when it renders them.
- Fixed commitments (exams, classes, confirmed meetings) are never moved automatically; the
  planner works around them and any change to them goes through these approval tools.
