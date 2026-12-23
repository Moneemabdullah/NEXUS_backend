"""Tool routing keeps each model request under the provider's size limit."""

import json

from app.agent.tool_router import select_tool_names
from app.agent.tools.builtin import build_default_registry
from app.agent.tools.registry import compact_schema
from app.ai.types import LLMMessage, ToolCall


def _size(registry, names) -> int:
    defs = registry.definitions(names, compact=True)
    return len(json.dumps([d.__dict__ for d in defs])) // 4


def test_selection_stays_within_budget_and_keeps_core() -> None:
    registry = build_default_registry()
    for text in ["hi", "todays next class?", "remind me 10 min before", "find a suitable time"]:
        names = select_tool_names(
            registry, [LLMMessage(role="user", content=text)], budget_tokens=3200
        )
        assert {"get_current_datetime", "create_task", "list_tasks"} <= names
        assert _size(registry, names) < 3600
        assert len(names) < len(registry.list_tools())


def test_keywords_pick_matching_group() -> None:
    registry = build_default_registry()
    names = select_tool_names(
        registry, [LLMMessage(role="user", content="remind me about it")], budget_tokens=3200
    )
    assert "set_reminder" in names
    names = select_tool_names(
        registry, [LLMMessage(role="user", content="any new email?")], budget_tokens=3200
    )
    assert "get_important_emails" in names


def test_recent_tool_keeps_its_group_for_follow_up() -> None:
    registry = build_default_registry()
    history = [
        LLMMessage(role="user", content="check my inbox"),
        LLMMessage(
            role="assistant",
            tool_calls=(ToolCall(id="c1", name="search_gmail", arguments="{}"),),
        ),
        LLMMessage(role="tool", content="{}", tool_call_id="c1", name="search_gmail"),
        LLMMessage(role="assistant", content="Two new emails."),
        LLMMessage(role="user", content="ok, and the second one?"),
    ]
    assert "get_email" in select_tool_names(registry, history, budget_tokens=3200)


def test_compact_schema_inlines_refs_and_drops_titles() -> None:
    registry = build_default_registry()
    tool = registry.get("create_task")
    assert tool is not None
    schema = compact_schema(tool.args_model.model_json_schema())
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text
    assert "title" not in schema["properties"]["priority"]
    assert schema["properties"]["priority"]["enum"] == ["low", "medium", "high", "urgent"]
    assert schema["properties"]["due_at"]["format"] == "date-time"


def test_compact_schema_keeps_every_argument() -> None:
    registry = build_default_registry()
    for tool in registry.list_tools():
        full = tool.args_model.model_json_schema()
        compact = compact_schema(full)
        assert set(compact.get("properties", {})) == set(full.get("properties", {})), tool.name
        assert compact.get("required", []) == full.get("required", []), tool.name
