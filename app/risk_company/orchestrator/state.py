"""Workflow state schema passed across StateGraph nodes."""
from typing import Any, Dict, List, TypedDict


class RiskWorkflowState(TypedDict, total=False):
    """Serializable state dictionary persisted at every StateGraph checkpoint."""

    run_id: str
    symbol: str
    asset_class: str
    horizon_tag: str
    mode: str  # RADAR | DEEP_DIVE
    focus_note: str
    as_of_date: str
    debate_rounds: int
    bypass_hard_veto: bool
    card_mode: str  # FULL_PIPELINE | FAST_VETO
    historical_lessons: List[Dict[str, Any]]
    enabled_seats: List[str]
    enabled_tools: List[str]
    max_tool_rounds_per_seat: int
    max_playbooks_per_seat: int
    max_custom_specialists: int
    require_dispatch_confirm: bool
    dispatch_confirmed: bool
    dispatch_plan: Dict[str, Any]
    matched_skills: List[str]
    tool_evidence: List[Dict[str, Any]]
    extension_telemetry: List[Dict[str, Any]]
    llm_mode: str
    timeline: List[Dict[str, Any]]
    bundle_meta: Dict[str, Any]
    quant_snapshot: Dict[str, Any]
    rule_eval: Dict[str, Any]
    specialist_briefs: List[Dict[str, Any]]
    debate_transcript: Dict[str, Any]
    risk_result: Dict[str, Any]
    card_id: str
    card_payload: Dict[str, Any]
    human_decision: str
    human_notes: str
    _interrupted_before: str
