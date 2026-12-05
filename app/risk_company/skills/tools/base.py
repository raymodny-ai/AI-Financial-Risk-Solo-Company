"""Read-only tool abstract base class with strict read_only enforcement, timeout, and TTL cache."""
from abc import ABC, abstractmethod
import asyncio
import time
from typing import Any, Dict, Tuple, Type

from pydantic import BaseModel

from app.risk_company.agents.schemas import ToolEvidence
from app.risk_company.llm.router import _compact_json_schema


class ReadOnlyTool(ABC):
    """Base class for read-only analytical tools callable by AgentSeats."""

    name: str = ""
    description: str = ""
    args_schema: Type[BaseModel]
    timeout_sec: float = 8.0
    cache_ttl_sec: int = 1800
    read_only: bool = True  # Must remain True; ToolRegistry rejects non-readonly tools

    def __init__(self) -> None:
        self._cache: Dict[Tuple[str, ...], Tuple[float, ToolEvidence]] = {}

    def to_openai_schema(self) -> Dict[str, Any]:
        """Export OpenAI native function-calling tool schema."""
        params = _compact_json_schema(self.args_schema.model_json_schema())
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": params,
            },
        }

    def to_gemini_declaration(self) -> Dict[str, Any]:
        """Export Gemini FunctionDeclaration schema."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": _compact_json_schema(self.args_schema.model_json_schema()),
        }

    @abstractmethod
    async def run(self, args: BaseModel, state: Dict[str, Any]) -> ToolEvidence:
        """Execute the read-only lookup and return structured ToolEvidence."""

    async def execute_with_cache(self, raw_args: Dict[str, Any], state: Dict[str, Any]) -> ToolEvidence:
        """Validate args, check in-memory TTL cache, and execute within timeout_sec."""
        if self.read_only is not True:
            raise ValueError(f"工具 {self.name} 非只读，禁止执行")
        args = self.args_schema.model_validate(raw_args or {})
        cache_key = (
            self.name,
            str(state.get("symbol") or "").upper(),
            str(state.get("as_of_date") or ""),
            args.model_dump_json(),
        )
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now < cached[0]:
            return cached[1]

        ev = await asyncio.wait_for(self.run(args, state), timeout=self.timeout_sec)
        ev.summary = (ev.summary or "")[:500]
        if self.cache_ttl_sec > 0:
            self._cache[cache_key] = (now + self.cache_ttl_sec, ev)
        return ev
