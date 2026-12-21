"""Global seat registry and runtime extension configuration helpers (v7.0 3+3 roster with legacy alias support)."""
from typing import Any, Dict, List, Optional, Sequence, Type, TypeVar

from sqlalchemy.orm import Session

from app.risk_company.agents.base import AgentSeat
from app.risk_company.models import RuleConfig

TSeat = TypeVar("TSeat", bound=AgentSeat)

DEFAULT_ENABLED_TOOLS = ["macro_calendar_lookup", "portfolio_corr_check", "pm_regime_diagnostics", "multi_resonance_lookup"]

# Backward-compatible v5/v6 -> v7 canonical seat ID mapping so legacy DB rows & callers upgrade seamlessly.
LEGACY_SEAT_ALIASES: Dict[str, str] = {
    "stock_specialist": "stock_fundamentals_specialist",
    "etf_specialist": "etf_structure_specialist",
    "pm_etf_specialist": "pm_regime_specialist",
    "macro_specialist": "macro_geopolitics_specialist",
    "options_tail_specialist": "microstructure_timing_specialist",
}


def resolve_canonical_seat_id(seat_id: Optional[str]) -> str:
    """Resolve legacy seat_id aliases to canonical v7.0 seat_id (passes unknown/custom IDs through unchanged)."""
    raw = str(seat_id or "").strip()
    return LEGACY_SEAT_ALIASES.get(raw, raw)


def normalize_seat_ids(seat_ids: Sequence[str]) -> List[str]:
    """Normalize and deduplicate seat IDs while preserving order."""
    seen: set[str] = set()
    out: List[str] = []
    for raw in seat_ids:
        canon = resolve_canonical_seat_id(raw)
        if canon and canon not in seen:
            seen.add(canon)
            out.append(canon)
    return out


class SeatRegistry:
    """In-memory registry for pluggable AgentSeat instances."""

    def __init__(self) -> None:
        self._seats: Dict[str, AgentSeat] = {}

    def register(self, seat_or_cls: AgentSeat | Type[TSeat]) -> Any:
        instance = seat_or_cls() if isinstance(seat_or_cls, type) else seat_or_cls
        if not instance.seat_id:
            raise ValueError(f"AgentSeat {instance!r} 缺少非空 seat_id")
        self._seats[instance.seat_id] = instance
        return seat_or_cls

    def unregister(self, seat_id: str) -> None:
        self._seats.pop(seat_id, None)
        canon = resolve_canonical_seat_id(seat_id)
        if canon != seat_id:
            self._seats.pop(canon, None)

    def get(self, seat_id: str) -> Optional[AgentSeat]:
        if seat_id in self._seats:
            return self._seats[seat_id]
        canon = resolve_canonical_seat_id(seat_id)
        return self._seats.get(canon)

    def list_seats(self, department: Optional[str] = None) -> List[AgentSeat]:
        seats = list(self._seats.values())
        if department:
            return [s for s in seats if s.department == department]
        return seats

    def default_enabled_ids(self, department: Optional[str] = None) -> List[str]:
        return [s.seat_id for s in self.list_seats(department=department) if s.default_enabled]

    def select_seats(
        self,
        state: Dict[str, Any],
        enabled_seats: Optional[Sequence[str]] = None,
        department: str = "specialists",
    ) -> List[AgentSeat]:
        """Select active seats matching configured whitelist (with legacy alias resolution) and per-seat should_run(state)."""
        allowed = (
            set(normalize_seat_ids(enabled_seats))
            if enabled_seats is not None
            else set(self.default_enabled_ids(department=department))
        )
        selected: List[AgentSeat] = []
        for seat in self.list_seats(department=department):
            if seat.seat_id in allowed and seat.should_run(state):
                selected.append(seat)
        return selected


SEAT_REGISTRY = SeatRegistry()


def register_seat(cls: Type[TSeat]) -> Type[TSeat]:
    """Class decorator registering an AgentSeat into global SEAT_REGISTRY."""
    SEAT_REGISTRY.register(cls)
    return cls


def default_extensions_config() -> Dict[str, Any]:
    """Build default runtime extension config respecting each seat's default_enabled flag."""
    # Ensure core built-in specialists are imported before reading defaults
    import app.risk_company.agents.specialists  # noqa: F401

    return {
        "enabled_seats": SEAT_REGISTRY.default_enabled_ids(department="specialists"),
        "enabled_tools": list(DEFAULT_ENABLED_TOOLS),
        "max_tool_rounds_per_seat": 2,
        "max_playbooks_per_seat": 2,
        "max_custom_specialists": 1,
    }


def load_extensions_config(db: Session) -> Dict[str, Any]:
    """Load persisted extensions configuration from rule_configs (fallback to defaults, auto-migrating legacy seat IDs)."""
    base = default_extensions_config()
    row = db.query(RuleConfig).filter_by(config_key="extensions").first()
    if row and isinstance(row.config_value, dict):
        val = row.config_value
        if isinstance(val.get("enabled_seats"), list):
            base["enabled_seats"] = normalize_seat_ids([str(s) for s in val["enabled_seats"]])
        if isinstance(val.get("enabled_tools"), list):
            base["enabled_tools"] = [str(t) for t in val["enabled_tools"]]
        if val.get("max_tool_rounds_per_seat") is not None:
            base["max_tool_rounds_per_seat"] = max(0, min(5, int(val["max_tool_rounds_per_seat"])))
        if val.get("max_playbooks_per_seat") is not None:
            base["max_playbooks_per_seat"] = max(0, min(5, int(val["max_playbooks_per_seat"])))
        if val.get("max_custom_specialists") is not None:
            base["max_custom_specialists"] = max(0, min(2, int(val["max_custom_specialists"])))
    return base
