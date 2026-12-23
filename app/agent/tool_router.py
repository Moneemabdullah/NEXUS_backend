"""Choose which tool definitions to send to the model for one turn.

Every tool schema is sent on every model call, and the provider rejects a request whose
tokens exceed the model's per-request limit (Groq answers HTTP 413). With all tools the
schemas alone exceed the free-tier limit, so each turn gets the core tools plus the
groups that the conversation is about, within a token budget.

This only narrows what the model is offered. It grants nothing: a call to any registered
tool is still validated and goes through the policy and approval checks as before.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.agent.tools.registry import ToolRegistry, compact_schema
from app.ai.types import LLMMessage


@dataclass(frozen=True)
class ToolGroup:
    name: str
    module: str
    # "|"-separated phrases, matched at the start of a word in the lowercased message.
    keywords: str
    # The group's tools; empty: the module's tools that no other group of it names.
    tools: tuple[str, ...] = ()

    @property
    def phrases(self) -> tuple[str, ...]:
        return tuple(k.strip() for k in self.keywords.split("|") if k.strip())


_PREFIX = "app.agent.tools."

GROUPS: tuple[ToolGroup, ...] = (
    ToolGroup(
        "schedule_read",
        _PREFIX + "scheduling",
        "class|routine|exam|schedule|timetable|lecture|lab|conflict|free|slot|when|next|nxt"
        "|today|tomorrow|tonight|week|date|meeting|event|busy|holiday|time",
        (
            "get_schedule",
            "get_class_routine",
            "search_schedule",
            "find_free_slots",
            "resolve_dates",
            "check_conflicts",
        ),
    ),
    ToolGroup(
        "schedule_write",
        _PREFIX + "scheduling",
        "add|save|change|update|cancel|move|routine|exam|commitment|work time|working hour"
        "|work hour|office|shift|off day|day off|every|weekly|recurring|from now",
    ),
    ToolGroup(
        "planning",
        _PREFIX + "planning",
        "plan|suitable|focus|workload|capacity|carry|block|preference|working hour|work time"
        "|work hour|break|wake|sleep|off day|day off|productive|study time|find time"
        "|free time|reschedule|don't have time|dont have time|no time",
    ),
    ToolGroup(
        "reminders",
        _PREFIX + "reminders",
        "remind|alert|notify|notification|alarm|before|quiet|ping me|forget",
    ),
    ToolGroup(
        "tasks",
        _PREFIX + "tasks",
        "task|todo|to-do|progress|depend|break down|subtask|step|finish|done|complete"
        "|pending|overdue|priority",
    ),
    ToolGroup(
        "calendar_write",
        _PREFIX + "calendar_write",
        "calendar|event|meeting|appointment|book|invite|add to my|put on|move",
    ),
    ToolGroup(
        "documents",
        _PREFIX + "documents",
        "import|document|pdf|image|photo|picture|upload|routine|extract|file|updated my",
    ),
    ToolGroup(
        "integrations",
        _PREFIX + "integrations",
        "email|gmail|mail|inbox|classroom|course|announcement|assignment|deadline|due"
        "|weather|rain|temperature|calendar|upcoming|today|briefing|summary|lab report",
    ),
    ToolGroup(
        "checkin",
        _PREFIX + "checkin",
        "check-in|checkin|check in|report|how did|went|finished|completed|mood|energy"
        "|skipped|missed",
    ),
)

# Groups offered when nothing matches: the user is most often asking about their day.
DEFAULT_GROUPS = ("schedule_read", "integrations")

_WORD_CACHE: dict[str, re.Pattern[str]] = {}


def _pattern(keyword: str) -> re.Pattern[str]:
    pattern = _WORD_CACHE.get(keyword)
    if pattern is None:
        pattern = re.compile(r"(?<![a-z])" + re.escape(keyword))
        _WORD_CACHE[keyword] = pattern
    return pattern


def _score(text: str, group: ToolGroup) -> int:
    return sum(1 for keyword in group.phrases if _pattern(keyword).search(text))


def estimate_tokens(registry: ToolRegistry, name: str) -> int:
    """Rough size of one tool's definition as sent to the model (4 chars per token)."""
    tool = registry.get(name)
    if tool is None:
        return 0
    payload = {
        "name": tool.name,
        "description": tool.description,
        "parameters": compact_schema(tool.args_model.model_json_schema()),
    }
    return len(json.dumps(payload, separators=(",", ":"))) // 4 + 8


def _group_members(registry: ToolRegistry) -> dict[str, list[str]]:
    """Tool names of each group, by the module of each tool's handler."""
    claimed = {name for group in GROUPS for name in group.tools}
    members: dict[str, list[str]] = {group.name: [] for group in GROUPS}
    for tool in registry.list_tools():
        module = getattr(tool.handler, "__module__", "") or ""
        for group in GROUPS:
            if group.module != module:
                continue
            if (group.tools and tool.name in group.tools) or (
                not group.tools and tool.name not in claimed
            ):
                members[group.name].append(tool.name)
    return members


def select_tool_names(
    registry: ToolRegistry,
    messages: Sequence[LLMMessage],
    *,
    budget_tokens: int,
) -> set[str]:
    """The tools to offer for a turn whose history is ``messages``.

    Always: tools outside the known groups (core tools, and any a caller registered).
    Then groups by score: keywords in the latest user message count double those in the
    one before it, and a group whose tool ran in the recent history scores too, so a
    follow-up ("yes, 10 min before") keeps the tools of the exchange it answers. Groups
    are added in score order while they fit in ``budget_tokens``; the best-scoring group
    is added even when it alone exceeds the budget."""
    members = _group_members(registry)
    always = {t.name for t in registry.list_tools()} - {
        name for names in members.values() for name in names
    }

    user_texts = [(m.content or "").lower() for m in messages if m.role == "user" and m.content]
    latest = user_texts[-1] if user_texts else ""
    previous = user_texts[-2] if len(user_texts) > 1 else ""

    recent_tools: set[str] = set()
    for message in list(messages)[-12:]:
        for call in message.tool_calls:
            recent_tools.add(call.name)
        if message.role == "tool" and message.name:
            recent_tools.add(message.name)

    scores: dict[str, int] = {}
    for group in GROUPS:
        if not members.get(group.name):
            continue
        score = 2 * _score(latest, group) + _score(previous, group)
        if recent_tools.intersection(members[group.name]):
            score += 2
        scores[group.name] = score

    ranked = sorted(
        (g for g in GROUPS if scores.get(g.name, 0) > 0),
        key=lambda g: -scores[g.name],
    )
    if not ranked:
        ranked = [g for g in GROUPS if g.name in DEFAULT_GROUPS and members.get(g.name)]

    selected = set(always)
    used = sum(estimate_tokens(registry, name) for name in always)
    for index, group in enumerate(ranked):
        names = members[group.name]
        cost = sum(estimate_tokens(registry, name) for name in names)
        if index > 0 and used + cost > budget_tokens:
            continue
        selected.update(names)
        used += cost
    return selected
