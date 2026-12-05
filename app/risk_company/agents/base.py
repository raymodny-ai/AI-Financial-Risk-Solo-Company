"""Unified AgentSeat protocol for extensible AI employees (seats)."""
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from app.risk_company.agents.schemas import SpecialistReport
from app.risk_company.llm.router import LLMRouter, ModelTier


class AgentSeat(ABC):
    """Base contract for pluggable AI risk analysis seats."""

    seat_id: str = ""
    display_name: str = ""
    department: Literal["specialists", "debate", "risk_compliance", "custom"] = "specialists"
    model_tier: ModelTier = ModelTier.FAST
    allowed_tools: Sequence[str] = ()
    default_enabled: bool = True

    def resolve_focus_mode(self, state: Dict[str, Any]) -> str:
        """Return FULL or LIGHT_CROSS based on current workflow state."""
        return "FULL"

    def should_run(self, state: Dict[str, Any]) -> bool:
        """Return True when this seat should be activated for the current state."""
        return True

    @abstractmethod
    def build_prompts(
        self,
        state: Dict[str, Any],
        skill_snippets: List[str],
    ) -> Tuple[str, str]:
        """Build (system_prompt, user_prompt) for this seat."""

    @abstractmethod
    def fallback(self, state: Dict[str, Any]) -> SpecialistReport:
        """Deterministic offline fallback when LLM fails or is disabled."""

    async def execute(
        self,
        state: Dict[str, Any],
        router: LLMRouter,
        skill_snippets: List[str],
        tools: Optional[List[Any]] = None,
        max_tool_rounds: int = 2,
    ) -> Tuple[SpecialistReport, str, List[Dict[str, Any]]]:
        """Run seat with optional read-only tools and enforce role/focus_mode invariants."""
        sys_prompt, user_prompt = self.build_prompts(state, skill_snippets)
        focus_mode = self.resolve_focus_mode(state)
        collected_evidences: List[Dict[str, Any]] = []

        if tools and hasattr(router, "generate_with_tools"):
            report, mode, new_evidences = await router.generate_with_tools(
                tier=self.model_tier,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                schema_cls=SpecialistReport,
                tools=tools,
                fallback_fn=lambda: self.fallback(state),
                max_tool_rounds=max_tool_rounds,
                state=state,
            )
            collected_evidences.extend(new_evidences)
        else:
            report, mode = await router.generate_structured(
                tier=self.model_tier,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                schema_cls=SpecialistReport,
                fallback_fn=lambda: self.fallback(state),
            )

        report.department_role = self.display_name
        report.focus_mode = focus_mode
        return report, mode, collected_evidences
