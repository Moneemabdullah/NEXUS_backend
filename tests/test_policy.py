"""PermissionPolicy: server-side decisions the model cannot influence."""

from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.policy import Decision, PermissionPolicy
from app.agent.tools.base import Access, PermissionLevel, ToolContext, ToolSpec
from app.agent.tools.builtin import build_default_registry
from app.models import AutonomyLevel


class _NoArgs(BaseModel):
    pass


async def _noop(ctx: ToolContext, args: Any) -> dict[str, Any]:
    return {}


def tool(permission: PermissionLevel, *, requires_approval: bool = False) -> ToolSpec:
    access: Access = "read" if permission is PermissionLevel.READ else "write"
    return ToolSpec(
        name="t",
        description="d",
        args_model=_NoArgs,
        handler=_noop,
        permission=permission,
        access=access,
        requires_approval=requires_approval,
    )


ALL_LEVELS = list(AutonomyLevel)
policy = PermissionPolicy()


@pytest.mark.parametrize("autonomy", ALL_LEVELS)
@pytest.mark.parametrize("requires_approval", [False, True])
def test_admin_always_denied(autonomy: AutonomyLevel, requires_approval: bool) -> None:
    decision = policy.evaluate(
        tool(PermissionLevel.ADMIN, requires_approval=requires_approval), autonomy
    )
    assert decision.decision is Decision.DENY
    assert decision.reason


@pytest.mark.parametrize("autonomy", ALL_LEVELS)
def test_sensitive_always_requires_approval(autonomy: AutonomyLevel) -> None:
    decision = policy.evaluate(tool(PermissionLevel.SENSITIVE), autonomy)
    assert decision.decision is Decision.REQUIRE_APPROVAL


@pytest.mark.parametrize("autonomy", ALL_LEVELS)
@pytest.mark.parametrize("permission", [PermissionLevel.READ, PermissionLevel.WRITE])
def test_requires_approval_flag(autonomy: AutonomyLevel, permission: PermissionLevel) -> None:
    decision = policy.evaluate(tool(permission, requires_approval=True), autonomy)
    assert decision.decision is Decision.REQUIRE_APPROVAL


def test_write_with_suggest_only_requires_approval() -> None:
    decision = policy.evaluate(tool(PermissionLevel.WRITE), AutonomyLevel.SUGGEST_ONLY)
    assert decision.decision is Decision.REQUIRE_APPROVAL


@pytest.mark.parametrize("autonomy", [AutonomyLevel.ASK_BEFORE_ACTING, AutonomyLevel.AUTONOMOUS])
def test_write_allowed_otherwise(autonomy: AutonomyLevel) -> None:
    assert policy.evaluate(tool(PermissionLevel.WRITE), autonomy).decision is Decision.ALLOW


@pytest.mark.parametrize("autonomy", ALL_LEVELS)
def test_read_always_allowed(autonomy: AutonomyLevel) -> None:
    assert policy.evaluate(tool(PermissionLevel.READ), autonomy).decision is Decision.ALLOW


def test_builtin_tools_under_default_autonomy() -> None:
    registry = build_default_registry()
    decisions = {
        t.name: policy.evaluate(t, AutonomyLevel.ASK_BEFORE_ACTING).decision
        for t in registry.list_tools()
    }
    # Everything runs at the default level except the tools that always ask (PLAN6 H.0:
    # Calendar writes, fixed commitments, document imports).
    for tool_spec in registry.list_tools():
        always_ask = tool_spec.requires_approval or (
            tool_spec.permission is PermissionLevel.SENSITIVE
        )
        expected = Decision.REQUIRE_APPROVAL if always_ask else Decision.ALLOW
        assert decisions[tool_spec.name] is expected, tool_spec.name
    suggest = {
        t.name: policy.evaluate(t, AutonomyLevel.SUGGEST_ONLY).decision
        for t in registry.list_tools()
    }
    assert suggest["create_task"] is Decision.REQUIRE_APPROVAL
    assert suggest["update_task_status"] is Decision.REQUIRE_APPROVAL
    assert suggest["reschedule_task"] is Decision.REQUIRE_APPROVAL
    assert suggest["list_tasks"] is Decision.ALLOW
    # The read-only integration tools never need approval.
    for name in ("get_upcoming_deadlines", "search_gmail", "get_email", "get_weather"):
        assert suggest[name] is Decision.ALLOW


def test_write_after_untrusted_content_requires_approval_by_default() -> None:
    decision = policy.evaluate(
        tool(PermissionLevel.WRITE), AutonomyLevel.ASK_BEFORE_ACTING, untrusted_content=True
    )
    assert decision.decision is Decision.REQUIRE_APPROVAL


@pytest.mark.parametrize(
    ("autonomy", "permission", "expected"),
    [
        (AutonomyLevel.AUTONOMOUS, PermissionLevel.WRITE, Decision.REQUIRE_APPROVAL),
        (AutonomyLevel.SUGGEST_ONLY, PermissionLevel.WRITE, Decision.REQUIRE_APPROVAL),
        (AutonomyLevel.ASK_BEFORE_ACTING, PermissionLevel.READ, Decision.ALLOW),
        (AutonomyLevel.AUTONOMOUS, PermissionLevel.ADMIN, Decision.DENY),
    ],
)
def test_untrusted_content_gates_writes_at_every_autonomy(
    autonomy: AutonomyLevel, permission: PermissionLevel, expected: Decision
) -> None:
    decision = policy.evaluate(tool(permission), autonomy, untrusted_content=True)
    assert decision.decision is expected
