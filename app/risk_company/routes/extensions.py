"""AgentSeat, Playbook, and ReadOnlyTool registry & runtime extension configuration endpoints."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.models.database import get_db
from app.risk_company.agents.registry import SEAT_REGISTRY, load_extensions_config
from app.risk_company.auth import verify_desk_session
from app.risk_company.models import RuleConfig
from app.risk_company.schemas import ExtensionsConfigPayload
from app.risk_company.skills.loader import SKILL_LOADER
from app.risk_company.skills.tools.registry import TOOL_REGISTRY

router = APIRouter()


@router.get("/registry", dependencies=[Depends(verify_desk_session)])
def get_extensions_registry(db: Session = Depends(get_db)):
    # Ensure core built-in seats are registered
    import app.risk_company.agents.specialists  # noqa: F401

    cfg = load_extensions_config(db)
    return {
        "seats": [
            {
                "seat_id": s.seat_id,
                "display_name": s.display_name,
                "department": s.department,
                "model_tier": s.model_tier.value,
                "allowed_tools": list(s.allowed_tools),
                "default_enabled": bool(s.default_enabled),
            }
            for s in SEAT_REGISTRY.list_seats()
        ],
        "playbooks": [
            {
                "skill_id": p.skill_id,
                "name": p.name,
                "departments": p.departments,
                "asset_classes": p.asset_classes,
                "trigger_alerts": p.trigger_alerts,
                "max_chars": p.max_chars,
                "source_file": p.source_file,
            }
            for p in SKILL_LOADER.list_playbooks()
        ],
        "tools": [
            {
                "name": t.name,
                "description": t.description,
                "timeout_sec": t.timeout_sec,
                "cache_ttl_sec": t.cache_ttl_sec,
                "read_only": t.read_only,
            }
            for t in TOOL_REGISTRY.list_tools()
        ],
        "config": cfg,
    }


@router.put("/config/extensions", dependencies=[Depends(verify_desk_session)])
def update_extensions_config(payload: ExtensionsConfigPayload, db: Session = Depends(get_db)):
    val = payload.model_dump()
    row = db.query(RuleConfig).filter_by(config_key="extensions").first()
    if row is None:
        db.add(RuleConfig(config_key="extensions", config_value=val))
    else:
        row.config_value = val
    db.commit()
    return {"config": load_extensions_config(db)}


@router.post("/skills/reload", dependencies=[Depends(verify_desk_session)])
def reload_playbook_skills():
    count = SKILL_LOADER.reload()
    return {"reloaded": count}
