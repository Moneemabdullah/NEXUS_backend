"""ToolRegistry: registration rules, lookups, JSON schema definitions and argument validation."""

from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

from app.agent.tools.base import PermissionLevel, ToolContext, ToolSpec
from app.agent.tools.builtin import BUILTIN_TOOLS, build_default_registry
from app.agent.tools.integrations import INTEGRATION_TOOLS
from app.agent.tools.registry import ArgumentValidationError, ToolRegistry, ToolRegistryError


class EchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    count: int = 1


async def _echo(ctx: ToolContext, args: Any) -> dict[str, Any]:
    return {"text": args.text}


def make_tool(name: str = "echo", description: str = "Echo text back.") -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        args_model=EchoArgs,
        handler=_echo,
        permission=PermissionLevel.READ,
        access="read",
    )


def test_register_and_lookup() -> None:
    tool = make_tool()
    registry = ToolRegistry([tool])
    assert registry.get("echo") is tool
    assert "echo" in registry
    assert "missing" not in registry
    assert registry.get("missing") is None


def test_list_tools_sorted_by_name() -> None:
    registry = ToolRegistry([make_tool("zeta"), make_tool("alpha"), make_tool("mid")])
    assert [t.name for t in registry.list_tools()] == ["alpha", "mid", "zeta"]


def test_definitions_are_json_schema() -> None:
    registry = ToolRegistry([make_tool("b_tool"), make_tool("a_tool")])
    defs = registry.definitions()
    assert [d.name for d in defs] == ["a_tool", "b_tool"]
    schema = defs[0].parameters
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"text", "count"}
    assert schema["required"] == ["text"]
    assert schema["additionalProperties"] is False
    assert defs[0].description == "Echo text back."


@pytest.mark.parametrize(
    "name", ["", "Echo", "1tool", "has-dash", "has space", "a" * 65, "tool!", "_private"]
)
def test_invalid_names_rejected(name: str) -> None:
    with pytest.raises(ToolRegistryError, match="Invalid tool name"):
        ToolRegistry([make_tool(name)])


def test_max_length_name_accepted() -> None:
    registry = ToolRegistry([make_tool("a" * 64)])
    assert ("a" * 64) in registry


def test_duplicate_rejected() -> None:
    registry = ToolRegistry([make_tool()])
    with pytest.raises(ToolRegistryError, match="already registered"):
        registry.register(make_tool())


@pytest.mark.parametrize("description", ["", "   ", "\n\t"])
def test_empty_description_rejected(description: str) -> None:
    with pytest.raises(ToolRegistryError, match="needs a description"):
        ToolRegistry([make_tool(description=description)])


def test_validate_arguments_from_json_and_dict() -> None:
    tool = make_tool()
    parsed = ToolRegistry.validate_arguments(tool, '{"text": "hi", "count": 2}')
    assert isinstance(parsed, EchoArgs)
    assert (parsed.text, parsed.count) == ("hi", 2)
    parsed = ToolRegistry.validate_arguments(tool, {"text": "yo"})
    assert isinstance(parsed, EchoArgs)
    assert parsed.count == 1


def test_empty_string_means_no_arguments() -> None:
    tool = make_tool()
    with pytest.raises(ArgumentValidationError) as info:
        ToolRegistry.validate_arguments(tool, "")
    assert info.value.issues[0]["loc"] == ["text"]
    assert info.value.issues[0]["type"] == "missing"


def test_bad_json_rejected() -> None:
    with pytest.raises(ArgumentValidationError) as info:
        ToolRegistry.validate_arguments(make_tool(), '{"text": "secret-value",')
    assert info.value.issues
    assert info.value.issues[0]["type"] == "json_invalid"
    assert "secret-value" not in repr(info.value.issues)


def test_wrong_types_rejected_without_echoing_input() -> None:
    with pytest.raises(ArgumentValidationError) as info:
        ToolRegistry.validate_arguments(make_tool(), {"text": "ok", "count": "SECRET-INPUT-xyz"})
    issues = info.value.issues
    assert [i["loc"] for i in issues] == [["count"]]
    assert issues[0]["type"] == "int_parsing"
    assert set(issues[0]) == {"loc", "message", "type"}
    assert "SECRET-INPUT-xyz" not in repr(issues)
    assert str(info.value) == "Invalid tool arguments"


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ArgumentValidationError) as info:
        ToolRegistry.validate_arguments(make_tool(), '{"text": "ok", "user_id": "someone-else"}')
    (issue,) = info.value.issues
    assert issue["loc"] == ["user_id"]
    assert issue["type"] == "extra_forbidden"
    assert "someone-else" not in repr(info.value.issues)


def test_default_registry_has_builtin_tools() -> None:
    registry = build_default_registry()
    assert [t.name for t in registry.list_tools()] == sorted(
        t.name for t in (*BUILTIN_TOOLS, *INTEGRATION_TOOLS)
    )
    assert {t.name for t in registry.list_tools()} == {
        "create_task",
        "get_calendar_events",
        "get_classroom_announcements",
        "get_classroom_assignments",
        "get_classroom_courses",
        "get_current_datetime",
        "get_daily_context",
        "get_email",
        "get_important_emails",
        "get_upcoming_calendar_events",
        "get_upcoming_deadlines",
        "get_user_profile",
        "get_weather",
        "list_tasks",
        "reschedule_task",
        "search_gmail",
        "update_task_status",
    }
    for definition in registry.definitions():
        assert definition.parameters["type"] == "object"
        assert definition.parameters.get("additionalProperties") is False
    for tool in registry.list_tools():
        assert tool.permission in (PermissionLevel.READ, PermissionLevel.WRITE)
        assert tool.action_label
