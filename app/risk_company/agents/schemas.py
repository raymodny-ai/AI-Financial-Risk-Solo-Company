"""Schemas for Departments 2, 3, and 4 agent outputs and provenance checking."""
from enum import Enum
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class RiskRating(str, Enum):
    """Unified risk rating scale."""

    LOW_GREEN = "LOW_GREEN"
    MEDIUM_YELLOW = "MEDIUM_YELLOW"
    HIGH_RED = "HIGH_RED"


class ClaimRef(BaseModel):
    """A single claim paired with mandatory snapshot/document evidence IDs."""

    text: str
    evidence_refs: List[str] = Field(default_factory=list)
    cited_values: Dict[str, float] = Field(default_factory=dict)


class ToolEvidence(BaseModel):
    """Structured read-only tool evidence automatically registered for Department 4 provenance."""

    doc_id: str
    tool_name: str
    summary: str
    metrics: Dict[str, float] = Field(default_factory=dict)


class CustomSpecialistSpec(BaseModel):
    """Dynamic ad-hoc specialist proposed by the LLM triage dispatcher for ticker-specific risks."""

    role_name: str = Field(..., min_length=2, max_length=64)
    focus_area: str = Field(..., min_length=4, max_length=240)
    rationale: str = Field(default="", max_length=240)


class DispatchPlan(BaseModel):
    """Structured triage decision returned by the LLM dispatcher after Department 1 quant analysis."""

    selected_seats: List[str] = Field(default_factory=list)
    custom_specialists: List[CustomSpecialistSpec] = Field(default_factory=list)
    rationale: str = Field(default="", max_length=320)


class SpecialistReport(BaseModel):
    """Structured output from a Department 2 built-in or ad-hoc specialist agent."""

    department_role: str
    focus_mode: str = "FULL"  # FULL | LIGHT_CROSS | CUSTOM
    is_custom: bool = False
    summary: str
    key_risks: List[str] = Field(default_factory=list)
    buffers: List[str] = Field(default_factory=list)
    key_assumptions: List[str] = Field(default_factory=list)
    evidence_refs: List[str] = Field(default_factory=list)


class SideArgument(BaseModel):
    """Isolated single-side advocacy brief (BULL or BEAR) for Department 3 Stage 1."""

    side: Literal["BULL", "BEAR"]
    thesis: str
    key_evidence_refs: List[str] = Field(default_factory=list)
    invalidation_triggers: List[str] = Field(default_factory=list)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class DebateRound(BaseModel):
    """One bull-vs-bear debate exchange."""

    round_num: int
    bull_argument: str
    bear_argument: str
    evidence_refs: List[str] = Field(default_factory=list)


class DebateTranscript(BaseModel):
    """Department 3 multi-round adversarial debate summary."""

    rounds: List[DebateRound] = Field(default_factory=list)
    core_divergences: List[str] = Field(default_factory=list)
    downside_liquidity_triggers: List[str] = Field(default_factory=list)
    evidence_refs: List[str] = Field(default_factory=list)


class PerspectiveAssessment(BaseModel):
    """Single risk perspective (conservative / neutral / aggressive)."""

    perspective: str  # conservative | neutral | aggressive
    rating: RiskRating
    rationale: str
    tolerance_note: str = ""
    evidence_refs: List[str] = Field(default_factory=list)


class RiskAssessmentDraft(BaseModel):
    """Structured draft returned by Department 4 LLM call before deterministic gate."""

    perspectives: List[PerspectiveAssessment] = Field(default_factory=list)
    executive_summary: str
    claims: List[ClaimRef] = Field(default_factory=list)


class ProvenanceIssue(BaseModel):
    """Single provenance verification failure."""

    claim_text: str
    bad_ref: str
    reason: str


class RiskAssessmentResult(BaseModel):
    """Final verified Department 4 risk rating and provenance report."""

    final_rating: RiskRating
    forced_high_red: bool = False
    perspectives: List[PerspectiveAssessment] = Field(default_factory=list)
    executive_summary: str
    claims: List[ClaimRef] = Field(default_factory=list)
    provenance_passed: bool = True
    provenance_issues: List[ProvenanceIssue] = Field(default_factory=list)
    regenerated: bool = False
    quarantined_raw_output: Optional[str] = None
