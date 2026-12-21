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


_ALL_8524_METRICS = frozenset(
    {
        "Q-RES-SCORE",
        "Q-RES-PCT",
        "Q-GEX-CAL",
        "Q-GEX-PUT-WALL",
        "Q-GEX-CALL-WALL",
        "Q-GEX-FLIP-LOW",
        "Q-VIX-SPOT",
        "Q-VIX-BACKWARDATION",
        "Q-DARKPOOL-DIX",
    }
)

# v7.0 Role-scoped ownership: microstructure_timing_specialist owns ALL 8524 market microstructure
# (GEX + VIX + Darkpool DIX); vertical fundamentals/ETF seats stay 100% free of microstructure noise.
SEAT_8524_METRIC_ALLOWLIST: Dict[str, frozenset[str]] = {
    "microstructure_timing_specialist": frozenset(
        {
            "Q-GEX-CAL",
            "Q-GEX-PUT-WALL",
            "Q-GEX-CALL-WALL",
            "Q-GEX-FLIP-LOW",
            "Q-VIX-SPOT",
            "Q-VIX-BACKWARDATION",
            "Q-DARKPOOL-DIX",
        }
    ),
    "macro_geopolitics_specialist": frozenset({"Q-RES-SCORE", "Q-RES-PCT", "Q-VIX-SPOT", "Q-VIX-BACKWARDATION"}),
    "pm_regime_specialist": frozenset({"Q-RES-SCORE", "Q-RES-PCT"}),
    "stock_fundamentals_specialist": frozenset(),
    "etf_structure_specialist": frozenset(),
    "sentiment_catalyst_specialist": frozenset(),
}

SEAT_8524_DIM_ALLOWLIST: Dict[str, tuple[str, ...]] = {
    "microstructure_timing_specialist": ("gex", "vix", "darkpool"),
    "macro_geopolitics_specialist": ("vix", "crypto", "cross_asset"),
    "pm_regime_specialist": ("cross_asset",),
    "stock_fundamentals_specialist": (),
    "etf_structure_specialist": (),
    "sentiment_catalyst_specialist": (),
}


def filter_metrics_for_seat(snapshot: QuantSnapshot, seat_id: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """Return seat-scoped metrics dict: keeps core quant metrics + only the 8524 metrics owned by seat_id."""
    from app.risk_company.agents.registry import resolve_canonical_seat_id

    canon_id = resolve_canonical_seat_id(seat_id)
    allowed_8524 = SEAT_8524_METRIC_ALLOWLIST.get(canon_id, frozenset())
    out: Dict[str, Dict[str, Any]] = {}
    for mid, m in snapshot.metrics.items():
        if mid in _ALL_8524_METRICS and mid not in allowed_8524:
            continue
        out[mid] = {"label": m.label, "value": m.value, "unit": m.unit, "status": m.status.value}
    return out


def build_8524_slice_for_seat(seat_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Extract only the 8524 dimension details owned by seat_id (zero noise for unrelated seats)."""
    from app.risk_company.agents.registry import resolve_canonical_seat_id

    canon_id = resolve_canonical_seat_id(seat_id)
    dims_wanted = SEAT_8524_DIM_ALLOWLIST.get(canon_id)
    if not dims_wanted:
        return None
    try:
        from app.risk_company.data_providers.adapters.multi_resonance import MULTI_RESONANCE_ADAPTER

        if not MULTI_RESONANCE_ADAPTER.is_enabled():
            return None
        mr = MULTI_RESONANCE_ADAPTER.fetch_scores()
        if not mr.get("ok"):
            return None
        raw_dims = mr.get("dimensions") or {}
        scoped = {k: raw_dims[k] for k in dims_wanted if k in raw_dims}
        if not scoped:
            return None
        out: Dict[str, Any] = {"dimensions": scoped}
        if canon_id in ("macro_geopolitics_specialist", "pm_regime_specialist"):
            out["resonance"] = mr.get("resonance") or {}
        return out
    except Exception:
        return None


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
