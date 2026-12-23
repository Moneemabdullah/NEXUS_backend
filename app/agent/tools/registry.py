"""Registry of the tools the agent may request. Only registered names can ever run."""

import re
from collections.abc import Collection, Iterable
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

    def definitions(
        self, names: Collection[str] | None = None, *, compact: bool = False
    ) -> list[ToolDefinition]:
        """Definitions of all tools, or of ``names`` only. ``compact`` gives the smaller
        schema sent to the model (see ``compact_schema``); validation always uses the full
        Pydantic model, so a compact schema never loosens what a tool accepts."""
        return [
            ToolDefinition(
                name=t.name,
                description=t.description,
                parameters=(
                    compact_schema(t.args_model.model_json_schema())
                    if compact
                    else t.args_model.model_json_schema()
                ),
            )
            for t in self.list_tools()
            if names is None or t.name in names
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


def compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` with the token-costly parts that do not help the model removed: titles,
    ``$defs`` (inlined at each ``$ref``), null defaults, nested model docstrings and the
    ``anyOf [X, null]`` wrapper of optional fields. Tool schemas are sent on every model
    call, and the provider limits the size of one request."""
    defs: dict[str, Any] = schema.get("$defs", {})

    def walk(node: Any, depth: int = 0) -> Any:
        if depth > 32:
            return node
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            target = defs.get(str(node["$ref"]).rsplit("/", 1)[-1])
            if target is not None:
                inlined = {k: v for k, v in target.items() if k != "description"}
                extra = {k: v for k, v in node.items() if k != "$ref"}
                return walk({**inlined, **extra}, depth + 1)
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in ("title", "$defs") or (key == "default" and value is None):
                continue
            if key in ("properties", "patternProperties") and isinstance(value, dict):
                # Keys here are argument names (one may be "title"), not keywords.
                out[key] = {name: walk(sub, depth + 1) for name, sub in value.items()}
                continue
            out[key] = walk(value, depth + 1)
        options = out.get("anyOf")
        if isinstance(options, list):
            non_null = [o for o in options if o != {"type": "null"}]
            single = len(non_null) == 1 and len(non_null) < len(options)
            if single and isinstance(non_null[0], dict):
                del out["anyOf"]
                out = {**non_null[0], **out}
        return out

    result = walk(schema)
    result.pop("description", None)
    return result if isinstance(result, dict) else schema
