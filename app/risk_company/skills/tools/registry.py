"""Registry for ReadOnlyTools enforcing read_only=True and seat allowlist resolution."""
from typing import Dict, List, Optional, Sequence

from app.risk_company.skills.tools.base import ReadOnlyTool


class ToolRegistry:
    """In-memory registry for read-only agent tools."""

    def __init__(self) -> None:
        self._tools: Dict[str, ReadOnlyTool] = {}

    def register(self, tool: ReadOnlyTool) -> ReadOnlyTool:
        if getattr(tool, "read_only", False) is not True:
            raise ValueError(f"工具 '{getattr(tool, 'name', repr(tool))}' 未声明 read_only=True，禁止注册")
        if not tool.name:
            raise ValueError("ReadOnlyTool 必须声明非空 name")
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Optional[ReadOnlyTool]:
        return self._tools.get(name)

    def list_tools(self) -> List[ReadOnlyTool]:
        return list(self._tools.values())

    def resolve_for_seat(
        self,
        seat_allowed_tools: Sequence[str],
        enabled_tools: Optional[Sequence[str]] = None,
    ) -> List[ReadOnlyTool]:
        """Return intersection of seat allowlist and globally enabled tools."""
        if enabled_tools is None:
            enabled_set = set(self._tools.keys())
        else:
            enabled_set = {str(t) for t in enabled_tools}
        resolved: List[ReadOnlyTool] = []
        for name in seat_allowed_tools:
            if name in enabled_set and name in self._tools:
                resolved.append(self._tools[name])
        return resolved


TOOL_REGISTRY = ToolRegistry()

# Auto-register built-in read-only tools on import
import app.risk_company.skills.tools.builtins  # noqa: E402, F401
