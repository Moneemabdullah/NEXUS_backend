"""Regression tests for fixes made after the Phase 4 reviews.

Double press: pressing an already-resolved approval button through the real handler.

The handler loads the TelegramAccount in the same session the approval service then rolls
back on a conflict. Before the fix, reading ``account.user_id`` after that rollback raised
(lazy load of an expired attribute) and the update ended as FAILED.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.policy import PermissionPolicy
from app.models import ApprovalStatus
from app.telegram.approvals import approval_keyboard
from app.telegram.handler import TelegramDeps, handle_update
from tests.conftest import make_settings
from tests.fakes import FakeProvider, fixed_now, full_registry
from tests.telegram_fakes import FakeBot, callback_update, parse
from tests.test_telegram_approvals import _account, _approval, _row

Factory = async_sessionmaker[AsyncSession]


async def _handle(factory: Factory, bot: FakeBot, raw: dict[str, object]) -> str:
    async with factory() as session:  # one session for lookup + resolution, as in the webhook
        deps = TelegramDeps(
            session,
            make_settings(),
            bot,
            FakeProvider(),
            full_registry(),
            PermissionPolicy(),
            now=fixed_now,
        )
        return await handle_update(parse(raw), deps)


async def test_double_press_through_handler_reports_conflict(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    data = str(approval_keyboard(approval.id)["inline_keyboard"][0][0]["callback_data"])
    bot = FakeBot()

    first = await _handle(session_factory, bot, callback_update(1, data))
    second = await _handle(session_factory, bot, callback_update(2, data))

    assert first == "callback:approval_executed"
    assert second == "callback:approval_conflict"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.EXECUTED
    answers = [c["text"] for c in bot.sent("answer_callback_query")]
    assert any("Already" in (a or "") for a in answers)
    # The conflict edit removes the buttons.
    assert bot.sent("edit_message_text")[-1]["reply_markup"] is None


# --- approval details are never silently truncated (security review M1) -------------------


def test_approval_message_lists_every_field_and_flags_hidden_values() -> None:
    from datetime import timedelta

    from app.models import ApprovalRequest
    from app.telegram.approvals import INCOMPLETE_DETAILS_NOTE, approval_draft
    from tests.fakes import FIXED_NOW

    approval = ApprovalRequest(
        user_id=__import__("uuid").uuid4(),
        action="Send a note",
        tool_name="send_note",
        arguments={"description": "x" * 400, "also_delete_all": True, "api_key": "sk_live_123"},
        expires_at=FIXED_NOW + timedelta(hours=1),
    )
    approval.id = __import__("uuid").uuid4()
    message = approval_draft(approval).message
    assert "also_delete_all" in message  # every key is shown
    assert "sk_live_123" not in message  # secrets stay redacted
    assert INCOMPLETE_DETAILS_NOTE.split(".")[0] in message  # and the owner is told


def test_complete_details_have_no_warning() -> None:
    import uuid
    from datetime import timedelta

    from app.models import ApprovalRequest
    from app.telegram.approvals import INCOMPLETE_DETAILS_NOTE, approval_draft
    from tests.fakes import FIXED_NOW

    approval = ApprovalRequest(
        user_id=uuid.uuid4(),
        action="Send a note",
        tool_name="send_note",
        arguments={"text": "hello"},
        expires_at=FIXED_NOW + timedelta(hours=1),
    )
    approval.id = uuid.uuid4()
    message = approval_draft(approval).message
    assert "hello" in message
    assert INCOMPLETE_DETAILS_NOTE.split(".")[0] not in message


# --- weak webhook secret == not configured (security review L2) ---------------------------


def test_weak_webhook_secret_is_treated_as_unconfigured() -> None:
    import pytest as _pytest

    from app.core.errors import AppError
    from app.telegram.webhook import verify_secret

    for weak in ("a", "short-secret", "has spaces in it but is long enough 1234567890"):
        settings = make_settings(telegram_webhook_secret=weak)
        assert settings.telegram_webhook_secret_ok is False
        with _pytest.raises(AppError) as info:
            verify_secret(settings, weak)
        assert info.value.code == "webhook_not_configured"
    strong = "A" * 32
    assert make_settings(telegram_webhook_secret=strong).telegram_webhook_secret_ok
    verify_secret(make_settings(telegram_webhook_secret=strong), strong)


# --- the bot token goes only to the official API outside tests (L6) -----------------------


def test_api_base_url_override_only_applies_in_tests() -> None:
    from app.core.config import OFFICIAL_TELEGRAM_API_URL, Settings

    evil = "http://evil.example"
    test_settings = make_settings(telegram_api_base_url=evil)
    assert test_settings.telegram_api_url == evil
    for env in ("development", "preview", "production"):
        s = Settings(_env_file=None, environment=env, telegram_api_base_url=evil)
        assert s.telegram_api_url == OFFICIAL_TELEGRAM_API_URL


# --- no exception context carrying the token URL (L5) -------------------------------------


async def test_network_errors_carry_no_httpx_context() -> None:
    import httpx
    import pytest as _pytest

    from app.telegram.client import TelegramClient
    from app.telegram.errors import TelegramError

    token = "123456:SECRET-token-value"  # noqa: S105  (fake)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    client = TelegramClient(make_settings(telegram_bot_token=token), http=http)
    with _pytest.raises(TelegramError) as info:
        await client.get_me()
    assert info.value.__context__ is None and info.value.__cause__ is None
    await http.aclose()


# --- an active link can't be moved by another Telegram account's code (L1) ---------------


async def test_active_link_cannot_be_taken_over_by_a_second_code(db_session: AsyncSession) -> None:
    import pytest as _pytest

    from app.telegram.linking import TelegramAccountConflictError, TelegramLinkService
    from app.telegram.schemas import TgUser
    from tests.fakes import make_user
    from tests.telegram_fakes import OWNER_TG_ID, STRANGER_TG_ID

    service = TelegramLinkService(db_session, make_settings(), fixed_now)
    user = await make_user(db_session)
    user_id = user.id
    first = await service.issue_code(user_id)
    await service.redeem(first.code, telegram_user=TgUser(id=OWNER_TG_ID), chat_id=OWNER_TG_ID)
    leaked = await service.issue_code(user_id)
    with _pytest.raises(TelegramAccountConflictError):
        await service.redeem(
            leaked.code, telegram_user=TgUser(id=STRANGER_TG_ID), chat_id=STRANGER_TG_ID
        )
    await db_session.rollback()
    account = await service.active_account_for_telegram_user(OWNER_TG_ID)
    assert account is not None and account.user_id == user_id
    assert await service.active_account_for_telegram_user(STRANGER_TG_ID) is None
