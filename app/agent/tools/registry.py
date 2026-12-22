"""Registry of the tools the agent may request. Only registered names can ever run."""

import re
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, ValidationError

from app.agent.tools.base import ToolSpec
from app.ai.types import ToolDefinition

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ToolRegistryError(ValueError):
    pass


class ArgumentValidationError(Exception):
    """Arguments failed JSON parsing or the tool's schema. ``issues`` is safe to show."""

    def __init__(self, issues: list[dict[str, Any]]) -> None:
        super().__init__("Invalid tool arguments")
        self.issues = issues


class ToolRegistry:
    def __init__(self, tools: Iterable[ToolSpec] = ()) -> None:
        self._tools: dict[str, ToolSpec] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: ToolSpec) -> None:
        if not _NAME.match(tool.name):
            raise ToolRegistryError(f"Invalid tool name {tool.name!r}")
        if tool.name in self._tools:
            raise ToolRegistryError(f"Tool {tool.name!r} is already registered")
        if not tool.description.strip():
            raise ToolRegistryError(f"Tool {tool.name!r} needs a description")
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def list_tools(self) -> list[ToolSpec]:
        return sorted(self._tools.values(), key=lambda t: t.name)

    def definitions(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name=t.name,
                description=t.description,
                parameters=t.args_model.model_json_schema(),
            )
            for t in self.list_tools()
        ]

    @staticmethod
    def validate_arguments(tool: ToolSpec, raw: str | dict[str, Any]) -> BaseModel:
        try:
            if isinstance(raw, str):
                return tool.args_model.model_validate_json(raw or "{}")
            return tool.args_model.model_validate(raw)
        except ValidationError as exc:
            issues = [
                {"loc": list(e.get("loc", ())), "message": e.get("msg", ""), "type": e.get("type")}
                for e in exc.errors(include_input=False, include_url=False)
            ]
            raise ArgumentValidationError(issues) from None
