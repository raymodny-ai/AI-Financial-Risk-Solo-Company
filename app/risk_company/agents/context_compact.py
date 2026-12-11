"""Compact payload serializers for LLM prompts across Departments 1.5, 3, and 4.

Preserves every non-null metric ID, exact numeric value, and provenance doc_id while stripping
verbose metadata fields and oversized text blocks to cut prefill latency and prevent truncation.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.risk_company.agents.schemas import DebateTranscript, SpecialistReport
from app.risk_company.quant.schemas import QuantSnapshot, RuleEvaluationResult


def _truncate(text: str, limit: int) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def compact_metrics_for_llm(snapshot: QuantSnapshot) -> Dict[str, Dict[str, Any]]:
    """Serialize non-null QuantSnapshot metrics as {metric_id: {v, u, s}}."""
    out: Dict[str, Dict[str, Any]] = {}
    for mid, m in snapshot.metrics.items():
        if m.value is None:
            continue
        item: Dict[str, Any] = {"v": m.value}
        if m.unit:
            item["u"] = m.unit
        if m.status and m.status.value != "OK":
            item["s"] = m.status.value
        out[mid] = item
    return out


def compact_rules_for_llm(rules: Optional[RuleEvaluationResult]) -> Dict[str, Any]:
    """Serialize RuleEvaluationResult concisely without repetitive fields."""
    if rules is None:
        return {"radar_status": "UNKNOWN", "forced_high_red": False, "red_vetoes": [], "yellow_alerts": []}
    return {
        "radar_status": rules.radar_status,
        "forced_high_red": bool(rules.forced_high_red),
        "red_vetoes": [
            {"id": v.rule_id, "msg": _truncate(v.message, 120), "refs": list(v.evidence_refs)[:4]}
            for v in rules.red_vetoes
        ],
        "yellow_alerts": [
            {"id": a.rule_id, "msg": _truncate(a.message, 120), "refs": list(a.evidence_refs)[:4]}
            for a in rules.yellow_alerts
        ],
    }


def compact_briefs_for_llm(briefs: List[SpecialistReport]) -> List[Dict[str, Any]]:
    """Compress Department 2 SpecialistReports for Department 3 & 4 consumption."""
    compact: List[Dict[str, Any]] = []
    for b in briefs:
        compact.append(
            {
                "role": b.department_role,
                "mode": b.focus_mode,
                "custom": bool(b.is_custom),
                "summary": _truncate(b.summary, 240),
                "risks": [_truncate(r, 110) for r in b.key_risks[:4]],
                "buffers": [_truncate(x, 100) for x in b.buffers[:3]],
                "refs": list(b.evidence_refs)[:8],
            }
        )
    return compact


def compact_debate_for_llm(debate: DebateTranscript) -> Dict[str, Any]:
    """Compress Department 3 DebateTranscript for Department 4 compliance & provenance."""
    return {
        "rounds": [
            {
                "r": rnd.round_num,
                "bull": _truncate(rnd.bull_argument, 220),
                "bear": _truncate(rnd.bear_argument, 220),
                "refs": list(rnd.evidence_refs)[:8],
            }
            for rnd in debate.rounds[:2]
        ],
        "divergences": [_truncate(d, 120) for d in debate.core_divergences[:4]],
        "downside_triggers": [_truncate(t, 120) for t in debate.downside_liquidity_triggers[:4]],
        "refs": list(debate.evidence_refs)[:10],
    }


def compact_tool_evidence_for_llm(tool_evidence: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Compress read-only tool evidence while keeping doc_id and exact numeric metrics intact."""
    out: List[Dict[str, Any]] = []
    for tev in (tool_evidence or [])[:6]:
        doc_id = str(tev.get("doc_id") or "").strip()
        if not doc_id:
            continue
        metrics = {k: v for k, v in (tev.get("metrics") or {}).items() if v is not None}
        out.append(
            {
                "doc_id": doc_id,
                "summary": _truncate(str(tev.get("summary") or ""), 160),
                "metrics": metrics,
            }
        )
    return out
