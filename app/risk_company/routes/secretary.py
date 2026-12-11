"""Founder Secretary (bidirectional concierge) & IM Notifications (WeCom / DingTalk) endpoints."""
import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.models.database import get_db
from app.risk_company.agents.secretary import build_executive_briefing, handle_secretary_chat
from app.risk_company.auth import verify_desk_session
from app.risk_company.models import SecretaryMessage
from app.risk_company.notifications.dispatcher import (
    dispatch_event_notification,
    load_notifications_config,
    save_notifications_config,
)
from app.risk_company.routes.deps import get_runner
from app.risk_company.schemas import NotificationsConfigPayload, SecretaryChatRequest

router = APIRouter()


@router.get("/secretary/briefing", dependencies=[Depends(verify_desk_session)])
def get_secretary_briefing(db: Session = Depends(get_db)):
    return build_executive_briefing(db)


@router.get("/secretary/messages", dependencies=[Depends(verify_desk_session)])
def list_secretary_messages(
    limit: int = Query(40, ge=1, le=200),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(SecretaryMessage)
        .order_by(SecretaryMessage.id.desc())
        .limit(limit)
        .all()
    )
    rows.reverse()
    return {
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "actions_taken": m.actions_taken or [],
                "guardrail_triggered": bool(m.guardrail_triggered),
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in rows
        ]
    }


@router.delete("/secretary/messages", dependencies=[Depends(verify_desk_session)])
def clear_secretary_messages(db: Session = Depends(get_db)):
    deleted = db.query(SecretaryMessage).delete(synchronize_session=False)
    db.commit()
    return {"deleted": deleted}


@router.post("/secretary/chat", dependencies=[Depends(verify_desk_session)])
async def chat_with_secretary(
    request: Request,
    payload: SecretaryChatRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    runner = get_runner(request)
    try:
        return await handle_secretary_chat(
            message=payload.message,
            db=db,
            runner=runner,
            background_tasks=background_tasks,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/secretary/push-briefing", dependencies=[Depends(verify_desk_session)])
def push_secretary_briefing(db: Session = Depends(get_db)):
    briefing = build_executive_briefing(db)
    results = dispatch_event_notification(
        db=db,
        event_type="manual",
        title="💼 创始人秘书 · 实时公司态势汇报",
        markdown_body=briefing["summary_markdown"],
    )
    return {"pushed": bool(results), "results": results or {}}


@router.get("/config/notifications", dependencies=[Depends(verify_desk_session)])
def get_notifications_config(db: Session = Depends(get_db)):
    return {"config": load_notifications_config(db)}


@router.put("/config/notifications", dependencies=[Depends(verify_desk_session)])
def update_notifications_config(
    payload: NotificationsConfigPayload,
    db: Session = Depends(get_db),
):
    cfg = save_notifications_config(db, payload.model_dump())
    return {"config": cfg}


@router.post("/notifications/test", dependencies=[Depends(verify_desk_session)])
async def test_notifications_push(db: Session = Depends(get_db)):
    briefing = build_executive_briefing(db)
    body = (
        "✅ **Solo AI Risk Desk 创始人秘书推送连通性测试成功**\n\n"
        + briefing["summary_markdown"]
    )
    results = await asyncio.to_thread(
        dispatch_event_notification,
        db,
        "manual",
        "🔔 创始人秘书 · 推送通道测试",
        body,
    )
    if not results:
        raise HTTPException(status_code=400, detail="请先配置至少一个企业微信或钉钉 Webhook URL")
    return {"results": results}
