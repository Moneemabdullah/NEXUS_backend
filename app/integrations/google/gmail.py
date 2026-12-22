"""Gmail (read-only): metadata sync into ``external_records``, live search, on-demand message
content for authorized analysis, importance detection. (Workstream E)

Security contract:
- Email content is untrusted input. It is never interpreted, never executed, never used as
  instructions; analysis happens through the existing agent (tools return data only).
- Only metadata + Gmail's snippet are stored (ExternalRecord EMAIL: title = subject or
  "(no subject)", summary = snippet truncated to MAX_SNIPPET_CHARS, author = From header,
  occurs_at = internalDate, parent_external_id = threadId, url =
  https://mail.google.com/mail/u/0/#all/<id>, data {labels, is_unread, is_important,
  needs_response, reasons, to}). Bodies are never stored; ``get_message`` returns
  ``EmailContent`` built in memory.
- Never logged: subjects, snippets, bodies, addresses, search queries.
- No send/modify/trash/label calls exist in this module.

Sync contract: resource "gmail". First sync: messages.list q="newer_than:<GMAIL_SYNC_LOOKBACK_
DAYS>d -in:spam -in:trash" (maxResults <= GMAIL_SYNC_MAX_MESSAGES total, paginated), then
messages.get format=metadata metadataHeaders From,To,Subject,Date for each new id. Cursor =
the newest historyId. Incremental: history.list(startHistoryId=cursor,
historyTypes=messageAdded, labelAdded, labelRemoved) -> fetch added/changed messages; 404 on
history (cursor too old) -> full sync. Respect the monotonic ``deadline``.

``classify`` (pure): is_important if label IMPORTANT or STARRED, or sender/subject match
deadline/university keywords (assignment, deadline, exam, class, quiz, submission, due,
schedule change, cancelled, rescheduled) -> reasons like "gmail_important", "starred",
"mentions_deadline", "university". needs_response: in INBOX and unread and not from a
no-reply sender and (subject starts without "Re:" from automated senders) and the snippet
contains a question mark or a request phrase (please reply, let me know, can you, could you,
confirm, RSVP) -> reason "direct_question"/"request". Automated senders (noreply, no-reply,
notifications@, mailer-daemon) never need a response. Deterministic; no LLM call.

Implementation notes:
- The first-sync cursor is the mailbox ``historyId`` from users.getProfile read *before*
  listing, so changes made while the list is fetched are replayed by the next incremental
  sync (replays are idempotent thanks to ``content_hash``).
- The incremental cursor only advances past history records whose messages were all
  processed. On deadline (outcome "partial") or an upstream failure it is left at the last
  fully processed record.
- A full sync fetches metadata only for ids not stored yet, except after an expired history
  cursor, when every listed message is refreshed.
- Messages that 404, or that moved to SPAM/TRASH, get ``removed_at``. Drafts are ignored.
"""

import base64
import binascii
import codecs
import hashlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from time import monotonic
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.errors import (
    ExternalNotFoundError,
    ExternalRateLimitError,
    ExternalServiceError,
    IntegrationError,
)
from app.integrations.google.http import GoogleApiClient
from app.integrations.sync_state import SyncStateRepository, lease_seconds_for
from app.integrations.types import (
    MAX_BODY_CHARS,
    MAX_SNIPPET_CHARS,
    AttachmentInfo,
    EmailContent,
    EmailItem,
    SyncResult,
)
from app.models import ExternalRecord, IntegrationSyncState
from app.models.enums import DataSource, ExternalRecordType
from app.utils.time import ensure_aware

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
MAX_SEARCH_QUERY_CHARS = 200

RESOURCE = "gmail"
DEFAULT_RATE_LIMIT_RETRY_SECONDS = 60.0
LEASE_LOST = "lease_lost"
RENEW_EVERY_MESSAGES = 50
NO_SUBJECT = "(no subject)"
METADATA_HEADERS = ["From", "To", "Subject", "Date"]
HISTORY_TYPES = ["messageAdded", "labelAdded", "labelRemoved"]
MAX_SEARCH_RESULTS = 25
MAX_LIST_PAGE_SIZE = 500
MAX_LIST_PAGES = 20
MAX_SUBJECT_CHARS = 500
MAX_ADDRESS_CHARS = 320
MAX_ID_CHARS = 255
MAX_QUERY_LIMIT = 100
_REMOVED_LABELS = frozenset({"SPAM", "TRASH"})
# Bounds for walking untrusted MIME trees and HTML.
_MAX_MIME_DEPTH = 30
_MAX_MIME_PARTS = 500
_MAX_HTML_INPUT_CHARS = 500_000

_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")

logger = get_logger(__name__)


# --- Classification ---------------------------------------------------------------------------

_DEADLINE_RE = re.compile(
    r"\b(deadlines?|due|submissions?|submit|assignments?|exams?|quiz(?:zes)?)\b", re.IGNORECASE
)
_UNIVERSITY_RE = re.compile(
    r"\b(class(?:es)?|schedule\s+change[sd]?|cancell?ed|rescheduled|lectures?|midterms?)\b",
    re.IGNORECASE,
)
_UNIVERSITY_DOMAIN_RE = re.compile(r"@[\w.-]*\.(?:edu|ac\.[a-z]{2})$", re.IGNORECASE)
_REQUEST_RE = re.compile(
    r"\b(please\s+reply|please\s+respond|let\s+me\s+know|can\s+you|could\s+you|confirm|rsvp)\b",
    re.IGNORECASE,
)
_AUTOMATED_LOCAL_RE = re.compile(
    r"(no-?reply|do-?not-?reply|notifications?|mailer-daemon|postmaster|bounces?)",
    re.IGNORECASE,
)


def _sender_address(sender: str | None) -> str:
    if not sender:
        return ""
    _, address = parseaddr(sender)
    return (address or sender).strip().lower()


def _is_automated(sender: str | None) -> bool:
    address = _sender_address(sender)
    if not address:
        return False
    local = address.split("@", 1)[0]
    return bool(_AUTOMATED_LOCAL_RE.search(local))


def classify(
    *,
    labels: list[str],
    sender: str | None,
    subject: str | None,
    snippet: str | None,
) -> tuple[bool, bool, list[str]]:
    """(is_important, needs_response, reasons)."""
    label_set = {label.upper() for label in labels}
    reasons: list[str] = []
    if "IMPORTANT" in label_set:
        reasons.append("gmail_important")
    if "STARRED" in label_set:
        reasons.append("starred")
    haystack = " ".join(part for part in (subject, sender) if part)
    if _DEADLINE_RE.search(haystack):
        reasons.append("mentions_deadline")
    if _UNIVERSITY_RE.search(haystack) or _UNIVERSITY_DOMAIN_RE.search(_sender_address(sender)):
        reasons.append("university")
    is_important = bool(reasons)

    needs_response = False
    if "INBOX" in label_set and "UNREAD" in label_set and not _is_automated(sender):
        text = snippet or ""
        if "?" in text:
            reasons.append("direct_question")
            needs_response = True
        if _REQUEST_RE.search(text):
            reasons.append("request")
            needs_response = True
    return is_important, needs_response, reasons


# --- Parsing ----------------------------------------------------------------------------------

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_SPACES_RE = re.compile(r"[^\S\n]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _one_line(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(_CONTROL_RE.sub(" ", value).split())
    return text[:limit] or None


def _headers(raw: dict[str, Any]) -> dict[str, str]:
    payload = raw.get("payload")
    result: dict[str, str] = {}
    if not isinstance(payload, dict):
        return result
    headers = payload.get("headers")
    if not isinstance(headers, list):
        return result
    for header in headers:
        if not isinstance(header, dict):
            continue
        name, value = header.get("name"), header.get("value")
        if isinstance(name, str) and isinstance(value, str):
            result.setdefault(name.lower(), value)
    return result


def _format_sender(value: str | None) -> str | None:
    if not value:
        return None
    clean = _one_line(value, 2000)
    if not clean:
        return None
    name, address = parseaddr(clean)
    name = name.strip()
    if address and name:
        text = f"{name} <{address}>"
    elif address:
        text = address
    else:
        text = clean
    return text[:MAX_ADDRESS_CHARS]


def _received_at(raw: dict[str, Any], date_header: str | None) -> datetime | None:
    internal = raw.get("internalDate")
    if isinstance(internal, (str, int)) and not isinstance(internal, bool):
        try:
            millis = int(internal)
            if millis > 0:
                return datetime.fromtimestamp(millis / 1000, tz=UTC)
        except (ValueError, OverflowError, OSError):
            pass
    if date_header:
        try:
            parsed = parsedate_to_datetime(date_header)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        return ensure_aware(parsed).astimezone(UTC)
    return None


def parse_message(raw: dict[str, Any]) -> EmailItem:
    """Gmail ``Message`` (format metadata or full) -> EmailItem. Tolerates missing headers,
    missing internalDate and malformed values (never raises for a well-typed dict with an
    ``id``); ValueError when ``id`` is missing."""
    message_id = raw.get("id")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ValueError("Gmail message without an id")
    message_id = message_id.strip()[:MAX_ID_CHARS]
    headers = _headers(raw)
    thread_id = raw.get("threadId")
    raw_labels = raw.get("labelIds")
    labels = (
        [label for label in raw_labels if isinstance(label, str)]
        if isinstance(raw_labels, list)
        else []
    )
    sender = _format_sender(headers.get("from"))
    subject = _one_line(headers.get("subject"), MAX_SUBJECT_CHARS)
    raw_snippet = raw.get("snippet")
    snippet = (
        _one_line(unescape(raw_snippet), MAX_SNIPPET_CHARS)
        if isinstance(raw_snippet, str)
        else None
    )
    is_important, needs_response, reasons = classify(
        labels=labels, sender=sender, subject=subject, snippet=snippet
    )
    return EmailItem(
        message_id=message_id,
        thread_id=thread_id[:MAX_ID_CHARS] if isinstance(thread_id, str) and thread_id else None,
        sender=sender,
        subject=subject,
        snippet=snippet,
        received_at=_received_at(raw, headers.get("date")),
        labels=labels,
        is_unread="UNREAD" in labels,
        is_important=is_important,
        needs_response=needs_response,
        reasons=reasons,
        url=f"https://mail.google.com/mail/u/0/#all/{quote(message_id, safe='')}",
    )


# --- Bodies -----------------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """Collects visible text. Never resolves URLs, loads resources or runs anything."""

    _SKIP = frozenset({"script", "style", "noscript", "template", "head", "title", "svg"})
    _BLOCK = frozenset(
        {
            "br", "p", "div", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6",
            "blockquote", "pre", "hr", "section", "article", "ul", "ol",
        }
    )  # fmt: skip

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self.skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    # Malformed untrusted markup: keep whatever was parsed before the error.
    with suppress(Exception):
        parser.feed(html[:_MAX_HTML_INPUT_CHARS])
        parser.close()
    return unescape("".join(parser.parts))


def _normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = _CONTROL_RE.sub(" ", text)
    lines = [_SPACES_RE.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()


def _decode_data(data: str, charset: str | None) -> str:
    padded = data.strip() + "=" * (-len(data.strip()) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=False)
    except (binascii.Error, ValueError):
        return ""
    encoding = "utf-8"
    if charset:
        try:
            encoding = codecs.lookup(charset.strip().strip('"').strip("'")).name
        except (LookupError, ValueError):
            encoding = "utf-8"
    try:
        return raw.decode(encoding, errors="replace")
    except (LookupError, ValueError):
        return raw.decode("utf-8", errors="replace")


_CHARSET_RE = re.compile(r"charset\s*=\s*\"?([^\";\s]+)", re.IGNORECASE)


@dataclass
class _BodyParts:
    plain: list[str] = field(default_factory=list)
    html: list[str] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    visited: int = 0


def _walk(part: Any, depth: int, acc: _BodyParts) -> None:
    if not isinstance(part, dict) or depth > _MAX_MIME_DEPTH or acc.visited >= _MAX_MIME_PARTS:
        return
    acc.visited += 1
    mime = part.get("mimeType")
    mime_type = mime.lower() if isinstance(mime, str) else ""
    raw_body = part.get("body")
    body: dict[str, Any] = raw_body if isinstance(raw_body, dict) else {}
    filename = part.get("filename")
    headers = _headers({"payload": part})
    disposition = headers.get("content-disposition", "").lower()

    if (isinstance(filename, str) and filename) or disposition.startswith("attachment"):
        size = body.get("size")
        acc.attachments.append(
            {
                "filename": _one_line(filename, 255) if isinstance(filename, str) else None,
                "mime_type": mime_type[:255] or None,
                "size": size if isinstance(size, int) and not isinstance(size, bool) else None,
            }
        )
    elif mime_type in ("text/plain", "text/html"):
        data = body.get("data")
        if isinstance(data, str) and data:
            match = _CHARSET_RE.search(headers.get("content-type", ""))
            text = _decode_data(data, match.group(1) if match else None)
            (acc.plain if mime_type == "text/plain" else acc.html).append(text)

    children = part.get("parts")
    if isinstance(children, list):
        for child in children:
            _walk(child, depth + 1, acc)


def extract_body(raw: dict[str, Any]) -> tuple[str, bool, list[dict[str, Any]]]:
    """(plain text, truncated, attachments metadata) from a format=full message: prefers
    text/plain parts, falls back to text/html stripped to text (scripts/styles removed),
    base64url-decoded with errors replaced; at most MAX_BODY_CHARS. Attachments: filename,
    mimeType, size only (never downloaded)."""
    acc = _BodyParts()
    _walk(raw.get("payload"), 0, acc)
    texts = [_normalize_text(t) for t in acc.plain]
    if not any(texts):
        texts = [_normalize_text(html_to_text(t)) for t in acc.html]
    text = "\n\n".join(t for t in texts if t)
    truncated = len(text) > MAX_BODY_CHARS
    return text[:MAX_BODY_CHARS], truncated, acc.attachments


# --- Service ----------------------------------------------------------------------------------


def _content_hash(content: dict[str, Any]) -> str:
    encoded = json.dumps(content, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _history_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


class _DeadlineReached(Exception):
    pass


class _LeaseLost(Exception):
    """The sync state's lease expired and may now be held by another request."""


Renew = Callable[[], Awaitable[None]]


async def _no_renew() -> None:
    return None


@dataclass
class _Run:
    """Per-sync counters (local to one call; nothing module-level)."""

    new_ids: list[uuid.UUID] = field(default_factory=list)
    changed_ids: list[uuid.UUID] = field(default_factory=list)
    removed: int = 0
    processed: int = 0
    # Last point every earlier change was processed: what a failed run may persist.
    cursor: str | None = None
    fetched: set[str] = field(default_factory=set)


class GmailService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now

    # --- sync ---------------------------------------------------------------------------------

    async def sync(self, client: GoogleApiClient, *, deadline: float) -> list[SyncResult]:
        """Never raises for upstream errors, including a revoked token (a failed result with
        error_code "reauthorization_required"). Busy lease -> "skipped" + "sync_in_progress";
        rate-limit backoff still running -> "skipped" + "external_rate_limited". The lease is
        renewed between pages; when it was lost the run stops ("partial"/"skipped" with
        error_code "lease_lost") without writing the sync state. Commits."""
        integration = await client.integration()
        integration_id = integration.id
        repo = SyncStateRepository(self.session, self.now)
        # The real clock (not the patchable ``monotonic`` the deadline checks use).
        lease = lease_seconds_for(self.settings, remaining_budget=deadline - time.monotonic())
        state = await repo.acquire(integration, RESOURCE, lease_seconds=lease)
        if state is None:
            existing = await repo.get(integration_id, RESOURCE)
            if existing is not None and existing.retry_after is not None:
                remaining = (ensure_aware(existing.retry_after) - self.now()).total_seconds()
                if remaining > 0:
                    logger.info("gmail_sync_skipped", reason="backoff")
                    return [
                        self._result(
                            "skipped",
                            error_code=ExternalRateLimitError.code,
                            retry_after_seconds=remaining,
                        )
                    ]
            logger.info("gmail_sync_skipped", reason="locked")
            return [self._result("skipped", error_code="sync_in_progress")]
        held = state

        async def renew() -> None:
            remaining = deadline - time.monotonic()
            lease = lease_seconds_for(self.settings, remaining_budget=remaining)
            if not await repo.renew(held, lease_seconds=lease):
                raise _LeaseLost

        start_cursor = state.cursor
        run = _Run(cursor=start_cursor)
        incremental = start_cursor is not None
        safe_cursor = start_cursor
        try:
            if start_cursor is not None:
                try:
                    safe_cursor, complete = await self._incremental(
                        client, integration_id, start_cursor, deadline, run, renew
                    )
                except ExternalNotFoundError:
                    complete, safe_cursor = await self._history_expired(
                        client, integration_id, state, deadline, run, renew
                    )
                    incremental = False
                except ExternalServiceError as exc:
                    if exc.code != "sync_token_expired":
                        raise
                    complete, safe_cursor = await self._history_expired(
                        client, integration_id, state, deadline, run, renew
                    )
                    incremental = False
            else:
                complete, safe_cursor = await self._full(
                    client, integration_id, deadline, run, refresh_all=False, renew=renew
                )
        except _LeaseLost:
            # Another request may hold the lease now: never write its state. Records stored
            # so far are committed; re-applying them later is idempotent.
            await self.session.commit()
            logger.warning("gmail_sync_lease_lost")
            outcome = "partial" if run.processed else "skipped"
            return [self._result(outcome, run, error_code=LEASE_LOST, incremental=incremental)]
        except ExternalRateLimitError as exc:
            retry = exc.retry_after or DEFAULT_RATE_LIMIT_RETRY_SECONDS
            state.cursor = run.cursor
            await repo.fail(state, error_code=exc.code, retry_after_seconds=retry)
            logger.warning("gmail_sync_failed", error_code=exc.code)
            return [
                self._result(
                    "failed",
                    run,
                    error_code=exc.code,
                    retry_after_seconds=retry,
                    incremental=incremental,
                )
            ]
        except IntegrationError as exc:
            # Includes ReauthorizationRequiredError: returned as a failed result, never raised.
            state.cursor = run.cursor
            await repo.fail(state, error_code=exc.code)
            logger.warning("gmail_sync_failed", error_code=exc.code)
            return [self._result("failed", run, error_code=exc.code, incremental=incremental)]
        except BaseException:
            # Cancelled (tool or turn timeout) or an unexpected error: free the lease now
            # instead of leaving it held until it expires. Progress since the last commit is
            # dropped; re-applying it on the next run is idempotent.
            await self.session.rollback()
            reloaded = await repo.get(integration_id, RESOURCE)
            if reloaded is not None:
                await repo.release(reloaded)
            raise

        if complete:
            await repo.succeed(state, cursor=safe_cursor, items=run.processed)
            outcome = "succeeded"
        else:
            state.cursor = safe_cursor
            state.items_synced = run.processed
            await repo.release(state)
            outcome = "partial"
        logger.info(
            "gmail_sync_finished",
            outcome=outcome,
            incremental=incremental,
            processed=run.processed,
            new=len(run.new_ids),
            changed=len(run.changed_ids),
            removed=run.removed,
        )
        return [self._result(outcome, run, incremental=incremental)]

    def _result(
        self,
        outcome: Any,
        run: _Run | None = None,
        *,
        error_code: str | None = None,
        retry_after_seconds: float | None = None,
        incremental: bool = False,
    ) -> SyncResult:
        run = run or _Run()
        return SyncResult(
            source="gmail",
            resource=RESOURCE,
            outcome=outcome,
            items_upserted=len(run.new_ids) + len(run.changed_ids),
            items_removed=run.removed,
            new_item_ids=run.new_ids,
            changed_item_ids=run.changed_ids,
            error_code=error_code,
            retry_after_seconds=retry_after_seconds,
            incremental=incremental,
            finished_at=self.now(),
        )

    async def _history_expired(
        self,
        client: GoogleApiClient,
        integration_id: uuid.UUID,
        state: IntegrationSyncState,
        deadline: float,
        run: _Run,
        renew: Renew = _no_renew,
    ) -> tuple[bool, str | None]:
        """The stored historyId is too old: drop it and resync everything in the window."""
        logger.info("gmail_history_expired")
        state.cursor = None
        run.cursor = None
        await self.session.commit()
        return await self._full(
            client, integration_id, deadline, run, refresh_all=True, renew=renew
        )

    async def _full(
        self,
        client: GoogleApiClient,
        integration_id: uuid.UUID,
        deadline: float,
        run: _Run,
        *,
        refresh_all: bool,
        renew: Renew = _no_renew,
    ) -> tuple[bool, str | None]:
        """(complete, cursor). The cursor is None unless every listed message was stored.
        ``renew`` (lease renewal) runs between list pages and every RENEW_EVERY_MESSAGES
        message fetches."""
        _check_deadline(deadline)
        profile = await client.get_json(GMAIL_API + "/profile")
        cursor = _history_int(profile.get("historyId"))

        limit = self.settings.gmail_sync_max_messages
        query = f"newer_than:{self.settings.gmail_sync_lookback_days}d -in:spam -in:trash"
        ids: list[str] = []
        newest_seen: int | None = None
        pages: AsyncIterator[dict[str, Any]] = client.pages(
            GMAIL_API + "/messages",
            {"q": query, "maxResults": min(limit, MAX_LIST_PAGE_SIZE)},
            max_pages=MAX_LIST_PAGES,  # pages may hold fewer than maxResults ids
        )
        try:
            async with aclosing(pages) as stream:  # type: ignore[type-var]
                async for page in stream:
                    for entry in page.get("messages") or []:
                        message_id = entry.get("id") if isinstance(entry, dict) else None
                        if isinstance(message_id, str) and message_id and message_id not in ids:
                            ids.append(message_id)
                    if len(ids) >= limit:
                        break
                    _check_deadline(deadline)
                    if page.get("nextPageToken"):
                        await renew()
            ids = ids[:limit]
            known = set() if refresh_all else await self._active_ids(ids)
            fetched = 0
            for message_id in ids:
                if message_id in known:
                    continue
                _check_deadline(deadline)
                if fetched and fetched % RENEW_EVERY_MESSAGES == 0:
                    await self.session.commit()
                    await renew()
                fetched += 1
                history_id = await self._fetch_and_store(client, integration_id, message_id, run)
                if history_id is not None:
                    newest_seen = max(newest_seen or 0, history_id)
        except _DeadlineReached:
            await self.session.commit()
            return False, None
        await self.session.commit()
        if cursor is None:
            cursor = newest_seen
        return True, str(cursor) if cursor is not None else None

    async def _incremental(
        self,
        client: GoogleApiClient,
        integration_id: uuid.UUID,
        start_cursor: str,
        deadline: float,
        run: _Run,
        renew: Renew = _no_renew,
    ) -> tuple[str, bool]:
        """(cursor, complete). The cursor never passes a history record whose messages were
        not all processed."""
        safe_cursor = start_cursor
        last_page: dict[str, Any] | None = None
        pages: AsyncIterator[dict[str, Any]] = client.pages(
            GMAIL_API + "/history",
            {
                "startHistoryId": start_cursor,
                "historyTypes": HISTORY_TYPES,
                "maxResults": MAX_LIST_PAGE_SIZE,
            },
        )
        try:
            _check_deadline(deadline)
            async with aclosing(pages) as stream:  # type: ignore[type-var]
                async for page in stream:
                    last_page = page
                    for record in page.get("history") or []:
                        if not isinstance(record, dict):
                            continue
                        for message_id in _history_message_ids(record):
                            if message_id in run.fetched:
                                continue
                            _check_deadline(deadline)
                            await self._fetch_and_store(client, integration_id, message_id, run)
                        record_id = _history_int(record.get("id"))
                        if record_id is not None and record_id > (_history_int(safe_cursor) or 0):
                            safe_cursor = str(record_id)
                            run.cursor = safe_cursor
                    if page.get("nextPageToken"):
                        await self.session.commit()
                        await renew()
        except _DeadlineReached:
            await self.session.commit()
            return safe_cursor, False
        await self.session.commit()
        if last_page is not None and last_page.get("nextPageToken"):
            return safe_cursor, False  # page limit reached; continue next time
        newest = _history_int(last_page.get("historyId")) if last_page else None
        if newest is not None and newest > (_history_int(safe_cursor) or 0):
            safe_cursor = str(newest)
        return safe_cursor, True

    async def _active_ids(self, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        rows = await self.session.scalars(
            select(ExternalRecord.external_id).where(
                ExternalRecord.user_id == self.user_id,
                ExternalRecord.source == DataSource.GMAIL,
                ExternalRecord.record_type == ExternalRecordType.EMAIL,
                ExternalRecord.external_id.in_(ids),
                ExternalRecord.removed_at.is_(None),
            )
        )
        return set(rows.all())

    async def _stored(self, message_id: str) -> ExternalRecord | None:
        return await self.session.scalar(
            select(ExternalRecord).where(
                ExternalRecord.user_id == self.user_id,
                ExternalRecord.source == DataSource.GMAIL,
                ExternalRecord.record_type == ExternalRecordType.EMAIL,
                ExternalRecord.external_id == message_id,
            )
        )

    async def _fetch_and_store(
        self, client: GoogleApiClient, integration_id: uuid.UUID, message_id: str, run: _Run
    ) -> int | None:
        """Fetch one message's metadata and upsert it. Returns its historyId."""
        run.fetched.add(message_id)
        if not _MESSAGE_ID_RE.match(message_id):
            return None
        try:
            raw = await client.get_json(
                f"{GMAIL_API}/messages/{quote(message_id, safe='')}",
                {"format": "metadata", "metadataHeaders": METADATA_HEADERS},
            )
        except ExternalNotFoundError:
            await self._mark_removed(message_id, run)
            run.processed += 1
            return None
        run.processed += 1
        try:
            item = parse_message(raw)
        except ValueError:
            return None
        labels = set(item.labels)
        if "DRAFT" in labels:
            return _history_int(raw.get("historyId"))
        if labels & _REMOVED_LABELS:
            await self._mark_removed(item.message_id, run)
            return _history_int(raw.get("historyId"))
        headers = _headers(raw)
        await self._upsert(integration_id, item, _one_line(headers.get("to"), 1000), run)
        return _history_int(raw.get("historyId"))

    async def _mark_removed(self, message_id: str, run: _Run) -> None:
        record = await self._stored(message_id)
        if record is not None and record.removed_at is None:
            record.removed_at = self.now()
            run.removed += 1

    async def _upsert(
        self, integration_id: uuid.UUID, item: EmailItem, to: str | None, run: _Run
    ) -> None:
        now = self.now()
        occurs_at = item.received_at.astimezone(UTC) if item.received_at else None
        data: dict[str, Any] = {
            "labels": item.labels,
            "is_unread": item.is_unread,
            "is_important": item.is_important,
            "needs_response": item.needs_response,
            "reasons": item.reasons,
            "to": to,
        }
        fields: dict[str, Any] = {
            "title": item.subject or NO_SUBJECT,
            "summary": item.snippet,
            "author": item.sender,
            "occurs_at": occurs_at,
            "parent_external_id": item.thread_id,
            "url": item.url,
            "data": data,
        }
        digest = _content_hash(
            {**fields, "occurs_at": occurs_at.isoformat() if occurs_at else None}
        )
        record = await self._stored(item.message_id)
        if record is None:
            record = ExternalRecord(
                user_id=self.user_id,
                integration_id=integration_id,
                source=DataSource.GMAIL,
                record_type=ExternalRecordType.EMAIL,
                external_id=item.message_id,
                content_hash=digest,
                first_seen_at=now,
                last_seen_at=now,
                **fields,
            )
            self.session.add(record)
            await self.session.flush()
            run.new_ids.append(record.id)
            return
        record.last_seen_at = now
        record.integration_id = integration_id
        if record.content_hash == digest and record.removed_at is None:
            return
        for key, value in fields.items():
            setattr(record, key, value)
        record.content_hash = digest
        record.removed_at = None
        await self.session.flush()
        if record.id not in run.changed_ids:
            run.changed_ids.append(record.id)

    # --- live reads ---------------------------------------------------------------------------

    async def search(
        self, client: GoogleApiClient, query: str, *, max_results: int = 10
    ) -> list[EmailItem]:
        """Live Gmail search (Gmail query syntax), metadata only, newest first. ``query`` is
        stripped and limited to MAX_SEARCH_QUERY_CHARS (ValueError if empty/too long, or if
        Gmail rejects it with HTTP 400); max_results 1..25. Not stored."""
        query = (query or "").strip()
        if not query:
            raise ValueError("Search query is empty")
        if len(query) > MAX_SEARCH_QUERY_CHARS:
            raise ValueError(f"Search query is longer than {MAX_SEARCH_QUERY_CHARS} characters")
        if isinstance(max_results, bool) or not 1 <= max_results <= MAX_SEARCH_RESULTS:
            raise ValueError(f"max_results must be between 1 and {MAX_SEARCH_RESULTS}")
        await client.require_service("gmail")
        try:
            listing = await client.get_json(
                GMAIL_API + "/messages", {"q": query, "maxResults": max_results}
            )
        except ExternalServiceError as exc:
            # Gmail answers 400 for a query it cannot parse: the caller's input, not an outage.
            if isinstance(exc.details, dict) and exc.details.get("status") == 400:
                raise ValueError("Gmail did not accept the search query") from None
            raise
        ids: list[str] = []
        for entry in listing.get("messages") or []:
            message_id = entry.get("id") if isinstance(entry, dict) else None
            if isinstance(message_id, str) and _MESSAGE_ID_RE.match(message_id):
                if message_id not in ids:
                    ids.append(message_id)
        items: list[EmailItem] = []
        for message_id in ids[:max_results]:
            try:
                raw = await client.get_json(
                    f"{GMAIL_API}/messages/{message_id}",
                    {"format": "metadata", "metadataHeaders": METADATA_HEADERS},
                )
                items.append(parse_message(raw))
            except (ExternalNotFoundError, ValueError):
                continue  # deleted between list and get, or malformed
        stored = await self._record_ids([item.message_id for item in items])
        for item in items:
            item.id = stored.get(item.message_id)
        logger.info("gmail_search", results=len(items))
        return _newest_first(items)

    async def get_message(self, client: GoogleApiClient, message_id: str) -> EmailContent:
        """Live fetch (format=full) of one message for analysis. ExternalNotFoundError when
        missing. Not stored."""
        message_id = (message_id or "").strip()
        if not _MESSAGE_ID_RE.match(message_id):
            raise ValueError("Invalid Gmail message id")
        await client.require_service("gmail")
        raw = await client.get_json(f"{GMAIL_API}/messages/{message_id}", {"format": "full"})
        item = parse_message(raw)
        item.id = (await self._record_ids([item.message_id])).get(item.message_id)
        body, truncated, attachments = extract_body(raw)
        logger.info("gmail_message_read", truncated=truncated, attachments=len(attachments))
        return EmailContent(
            message=item,
            body_text=body,
            truncated=truncated,
            attachments=[AttachmentInfo(**attachment) for attachment in attachments],
        )

    async def _record_ids(self, message_ids: list[str]) -> dict[str, uuid.UUID]:
        if not message_ids:
            return {}
        rows = await self.session.execute(
            select(ExternalRecord.external_id, ExternalRecord.id).where(
                ExternalRecord.user_id == self.user_id,
                ExternalRecord.source == DataSource.GMAIL,
                ExternalRecord.record_type == ExternalRecordType.EMAIL,
                ExternalRecord.external_id.in_(message_ids),
            )
        )
        return {external_id: record_id for external_id, record_id in rows.all()}

    # --- stored reads -------------------------------------------------------------------------

    async def important(
        self, *, since: datetime | None = None, unread_only: bool = False, limit: int = 20
    ) -> list[EmailItem]:
        """Stored messages flagged important or needing a response, newest first."""

        def keep(record: ExternalRecord) -> bool:
            data = record.data or {}
            if unread_only and not data.get("is_unread"):
                return False
            return bool(data.get("is_important") or data.get("needs_response"))

        return await self._stored_items(since=since, limit=limit, keep=keep)

    async def recent(self, *, since: datetime | None = None, limit: int = 20) -> list[EmailItem]:
        return await self._stored_items(since=since, limit=limit, keep=lambda _record: True)

    async def _stored_items(
        self,
        *,
        since: datetime | None,
        limit: int,
        keep: Callable[[ExternalRecord], bool],
    ) -> list[EmailItem]:
        limit = max(1, min(int(limit), MAX_QUERY_LIMIT))
        query = select(ExternalRecord).where(
            ExternalRecord.user_id == self.user_id,
            ExternalRecord.source == DataSource.GMAIL,
            ExternalRecord.record_type == ExternalRecordType.EMAIL,
            ExternalRecord.removed_at.is_(None),
        )
        if since is not None:
            query = query.where(ExternalRecord.occurs_at >= ensure_aware(since).astimezone(UTC))
        query = query.order_by(
            ExternalRecord.occurs_at.desc().nulls_last(),
            ExternalRecord.first_seen_at.desc(),
            ExternalRecord.id,
        )
        batch = 200
        items: list[EmailItem] = []
        offset = 0
        while len(items) < limit and offset < 5000:
            rows = list((await self.session.scalars(query.offset(offset).limit(batch))).all())
            for record in rows:
                if keep(record):
                    items.append(_record_item(record))
                    if len(items) >= limit:
                        break
            if len(rows) < batch:
                break
            offset += batch
        return items


def _check_deadline(deadline: float) -> None:
    if monotonic() >= deadline:
        raise _DeadlineReached


def _history_message_ids(record: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for key in ("messagesAdded", "labelsAdded", "labelsRemoved", "messages"):
        entries = record.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            message = entry.get("message", entry) if key != "messages" else entry
            message_id = message.get("id") if isinstance(message, dict) else None
            if isinstance(message_id, str) and message_id and message_id not in ids:
                ids.append(message_id)
    return ids


def _newest_first(items: list[EmailItem]) -> list[EmailItem]:
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(items, key=lambda item: item.received_at or oldest, reverse=True)


def _record_item(record: ExternalRecord) -> EmailItem:
    data = record.data or {}
    labels = data.get("labels")
    reasons = data.get("reasons")
    return EmailItem(
        id=record.id,
        message_id=record.external_id,
        thread_id=record.parent_external_id,
        sender=record.author,
        subject=record.title,
        snippet=record.summary,
        received_at=ensure_aware(record.occurs_at) if record.occurs_at else None,
        labels=[x for x in labels if isinstance(x, str)] if isinstance(labels, list) else [],
        is_unread=bool(data.get("is_unread")),
        is_important=bool(data.get("is_important")),
        needs_response=bool(data.get("needs_response")),
        reasons=[x for x in reasons if isinstance(x, str)] if isinstance(reasons, list) else [],
        url=record.url,
    )


__all__ = [
    "GMAIL_API",
    "MAX_SEARCH_QUERY_CHARS",
    "GmailService",
    "classify",
    "extract_body",
    "html_to_text",
    "parse_message",
]
