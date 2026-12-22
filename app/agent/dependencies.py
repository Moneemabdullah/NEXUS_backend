"""FastAPI dependencies for agent components. The registry and policy are immutable, so one
instance per process is safe; anything holding I/O resources is created per request."""

from functools import lru_cache

from app.agent.policy import PermissionPolicy
from app.agent.tools.builtin import build_default_registry
from app.agent.tools.registry import ToolRegistry


@lru_cache
def get_tool_registry() -> ToolRegistry:
    return build_default_registry()


@lru_cache
def get_permission_policy() -> PermissionPolicy:
    return PermissionPolicy()
