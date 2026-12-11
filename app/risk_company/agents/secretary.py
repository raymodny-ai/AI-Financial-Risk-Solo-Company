"""Founder Secretary (0. 创始人双向大管家): executive briefings, safe command dispatch, and HITL guardrails."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag, validate_safe_symbol
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.models import PostMortemLesson, RiskCard, SecretaryMessage, WatchlistItem, WorkflowRun
from app.risk_company.notifications.dispatcher import dispatch_event_notification
from app.risk_company.orchestrator.repository import DuplicateRunError

logger = logging.getLogger(__name__)

_SYMBOL_REGEX = re.compile(r"\b([A-Z]{1,5}(?:\.[A-Z]{1,2})?)\b")
_STOP_TOKENS = {
    "AI", "ETF", "PM", "USD", "IM", "OK", "HITL", "LLM", "NAS", "API", "CSV", "VAR", "MDD", "CR10", "FCF",
    "STOCK", "SWING", "ALLOCATION", "CARD", "DEEP", "RUN", "RED", "GREEN", "YELLOW", "APPROVE", "REJECT", "WATCH",
}

_PROTECTED_KEYWORDS = (
    "放行", "批准", "签发", "终审", "覆写", "否决", "批复", "approve", "reject",
    "修改阈值", "改阈值", "调高红线", "放宽红线", "硬红线改", "负债率红线", "删除归档", "删归档",
)


class _SecretaryReplySchema(BaseModel):
    reply: str = Field(..., min_length=1, max_length=2000)


def _extract_symbols(text: str) -> List[str]:
    candidates = _SYMBOL_REGEX.findall(text.upper())
    out: List[str] = []
    for c in candidates:
        if c in _STOP_TOKENS:
            continue
        try:
            sym = validate_safe_symbol(c)
            if sym not in out:
                out.append(sym)
        except Exception:
            continue
    return out


def _detect_asset_class(text: str, db: Session, symbol: str) -> AssetClass:
    item = db.query(WatchlistItem).filter_by(symbol=symbol).first()
    if item:
        try:
            return AssetClass(item.asset_class)
        except Exception:
            pass
    low = text.lower()
    if any(k in low for k in ("贵金属", "黄金", "白银", "pm_etf")) or symbol in {"GLD", "SLV", "UGL", "IAU", "GDX"}:
        return AssetClass.PM_ETF
    if "etf" in low or symbol in {"SPY", "QQQ", "IWM", "IWD", "IWF", "VOO", "TLT"}:
        return AssetClass.ETF
    return AssetClass.STOCK


def _detect_horizon(text: str, db: Session, symbol: str) -> HorizonTag:
    if any(k in text for k in ("波段", "短线", "SWING", "swing")):
        return HorizonTag.SWING
    item = db.query(WatchlistItem).filter_by(symbol=symbol).first()
    if item:
        try:
            return HorizonTag(item.horizon_tag)
        except Exception:
            pass
    return HorizonTag.ALLOCATION


def _check_protected_guardrail(message: str) -> Optional[str]:
    """Enforce read/write separation: never let the secretary execute HITL sign-off or hard-threshold overrides."""
    low = message.lower()
    if any(kw in low for kw in _PROTECTED_KEYWORDS):
        return (
            "🛡️ **权限红线拦截**：根据公司《读写分离与终审留给创始人》规则，"
            "我不能代您执行 **体检卡终审签发（放行/观察/否决）、红灯覆写归因、修改风控硬红线阈值或删除已封存审计记录**。\n\n"
            "请您亲自前往「🎯 待审总控台」签发体检卡，或前往「⚙️ 红线与系统配置」手动调整阈值。"
            "如果您需要先看某张体检卡的核心分歧或指标详情，直接把代码或卡号发给我即可！"
        )
    return None


def build_executive_briefing(db: Session) -> Dict[str, Any]:
    """Assemble zero-token structured executive briefing for Web Secretary Office and IM push."""
    pending_cards = (
        db.query(RiskCard)
        .filter_by(status="PENDING_REVIEW")
        .order_by(RiskCard.created_at.desc())
        .limit(10)
        .all()
    )
    awaiting_runs = (
        db.query(WorkflowRun)
        .filter_by(status="AWAITING_DISPATCH")
        .order_by(WorkflowRun.started_at.desc())
        .limit(10)
        .all()
    )
    running_cnt = db.query(WorkflowRun).filter_by(status="RUNNING", mode="DEEP_DIVE").count()
    queued_cnt = db.query(WorkflowRun).filter_by(status="QUEUED", mode="DEEP_DIVE").count()
    watchlist_items = db.query(WatchlistItem).filter_by(enabled=True).order_by(WatchlistItem.symbol.asc()).all()

    red_items = [i for i in watchlist_items if i.last_radar_status == "HIGH_RED"]
    yellow_items = [i for i in watchlist_items if i.last_radar_status == "MEDIUM_YELLOW"]
    recent_lessons = (
        db.query(PostMortemLesson)
        .order_by(PostMortemLesson.created_at.desc())
        .limit(3)
        .all()
    )

    awaiting_list = [
        {
            "run_id": r.run_id,
            "symbol": r.symbol,
            "asset_class": r.asset_class,
            "horizon_tag": r.horizon_tag,
            "dispatch_plan": (r.state_json or {}).get("dispatch_plan") or {},
            "started_at": r.started_at.isoformat() if r.started_at else None,
        }
        for r in awaiting_runs
    ]
    pending_list = [
        {
            "card_id": c.card_id,
            "symbol": c.symbol,
            "asset_class": c.asset_class,
            "horizon_tag": c.horizon_tag,
            "ai_rating": c.ai_rating,
            "provenance_passed": bool(c.provenance_passed),
            "executive_summary": str((c.card_payload or {}).get("executive_summary") or "")[:200],
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in pending_cards
    ]
    radar_alerts = [
        {
            "symbol": i.symbol,
            "display_name": i.display_name,
            "asset_class": i.asset_class,
            "status": i.last_radar_status,
            "is_holding": bool(i.is_holding),
            "last_data_date": i.last_data_date.isoformat() if i.last_data_date else None,
            "summary": i.last_radar_summary or {},
        }
        for i in (red_items + yellow_items)[:10]
    ]

    lines = [
        f"- **待确认编组门禁**：{len(awaiting_list)} 项 | **待创始人终审体检卡**：{len(pending_list)} 份",
        f"- **深检队列**：执行中 {running_cnt} · 排队中 {queued_cnt} | **观察池**：{len(watchlist_items)} 只（🔴红灯 {len(red_items)} · 🟡黄灯 {len(yellow_items)}）",
    ]
    if awaiting_list:
        lines.append("\n**⏸️ 等待您确认放行的编组草案：**")
        for a in awaiting_list[:5]:
            dp = a["dispatch_plan"]
            seats = ", ".join(dp.get("selected_seats") or []) or "--"
            custom = ", ".join(c.get("role_name", "") for c in (dp.get("custom_specialists") or []))
            extra = f" + 临时[{custom}]" if custom else ""
            lines.append(f"- `{a['symbol']}` ({a['run_id']})：拟派 `{seats}`{extra}")
    if pending_list:
        lines.append("\n**📋 待您终审签发的体检卡：**")
        for c in pending_list[:5]:
            icon = "🔴" if c["ai_rating"] == "HIGH_RED" else ("🟡" if c["ai_rating"] == "MEDIUM_YELLOW" else "🟢")
            lines.append(f"- {icon} `{c['symbol']}` ({c['card_id']})：{c['executive_summary'][:90]}")
    if radar_alerts:
        lines.append("\n**📡 观察池最新异动提醒：**")
        for ra in radar_alerts[:5]:
            icon = "🔴" if ra["status"] == "HIGH_RED" else "🟡"
            hold = " [已持仓]" if ra["is_holding"] else ""
            lines.append(f"- {icon} `{ra['symbol']}`{hold} ({ra['last_data_date'] or '无日期'})")

    return {
        "counts": {
            "awaiting_dispatch": len(awaiting_list),
            "pending_cards": len(pending_list),
            "running_runs": running_cnt,
            "queued_runs": queued_cnt,
            "watchlist_total": len(watchlist_items),
            "red_alerts": len(red_items),
            "yellow_alerts": len(yellow_items),
        },
        "awaiting_dispatch": awaiting_list,
        "pending_cards": pending_list,
        "radar_alerts": radar_alerts,
        "recent_lessons": [
            {"symbol": ls.symbol, "lesson_type": ls.lesson_type, "lesson_text": ls.lesson_text}
            for ls in recent_lessons
        ],
        "summary_markdown": "\n".join(lines),
    }


def _persist_exchange(
    db: Session,
    user_message: str,
    assistant_reply: str,
    actions_taken: List[Dict[str, Any]],
    guardrail_triggered: bool = False,
) -> None:
    db.add(SecretaryMessage(role="user", content=user_message, actions_taken=[], guardrail_triggered=False))
    db.add(
        SecretaryMessage(
            role="assistant",
            content=assistant_reply,
            actions_taken=actions_taken,
            guardrail_triggered=guardrail_triggered,
        )
    )
    db.commit()


async def handle_secretary_chat(
    message: str,
    db: Session,
    runner: Any,
    background_tasks: Any = None,
) -> Dict[str, Any]:
    """Process a natural-language Founder instruction with safe tool execution and HITL guardrails."""
    clean_msg = (message or "").strip()
    if not clean_msg:
        raise ValueError("指令内容不能为空")

    # 1. Strict guardrail check for protected actions
    guard_reply = _check_protected_guardrail(clean_msg)
    if guard_reply is not None:
        _persist_exchange(db, clean_msg, guard_reply, [], guardrail_triggered=True)
        return {
            "reply": guard_reply,
            "actions_taken": [],
            "guardrail_triggered": True,
        }

    actions: List[Dict[str, Any]] = []
    symbols = _extract_symbols(clean_msg)
    low = clean_msg.lower()
    reply_parts: List[str] = []

    # 2. Safe tool routing (works both offline and with Live LLM)
    # 2a. Manage watchlist (add / remove / toggle holding)
    if any(k in clean_msg for k in ("加入观察池", "添加观察池", "加到观察池", "新增观察", "关注")):
        if symbols:
            sym = symbols[0]
            ac = _detect_asset_class(clean_msg, db, sym)
            hz = _detect_horizon(clean_msg, db, sym)
            is_holding = "持仓" in clean_msg
            existing = db.query(WatchlistItem).filter_by(symbol=sym).first()
            if existing is None:
                db.add(
                    WatchlistItem(
                        symbol=sym,
                        asset_class=ac.value,
                        horizon_tag=hz.value,
                        display_name=sym,
                        is_holding=is_holding,
                    )
                )
                db.commit()
                actions.append({"tool": "manage_watchlist", "status": "ok", "detail": f"已添加 {sym} ({ac.value})"})
                reply_parts.append(f"✅ 已将 **{sym}**（{ac.value} / {hz.value}）加入观察池。")
            else:
                actions.append({"tool": "manage_watchlist", "status": "exists", "detail": f"{sym} 已在观察池中"})
                reply_parts.append(f"ℹ️ **{sym}** 已在观察池中（类别：{existing.asset_class}，周期：{existing.horizon_tag}）。")
        else:
            reply_parts.append("请告诉我具体的美股/ETF 代码（例如：`帮我把 NVDA 加入观察池`）。")

    elif any(k in clean_msg for k in ("移出观察池", "移除观察池", "删除观察池")):
        if symbols:
            sym = symbols[0]
            existing = db.query(WatchlistItem).filter_by(symbol=sym).first()
            if existing is not None:
                db.delete(existing)
                db.commit()
                actions.append({"tool": "manage_watchlist", "status": "ok", "detail": f"已移出 {sym}"})
                reply_parts.append(f"✅ 已将 **{sym}** 从观察池移除。")
            else:
                reply_parts.append(f"观察池中未找到 **{sym}**。")

    # 2b. Fetch online market data
    if any(k in clean_msg for k in ("拉取行情", "拉行情", "更新行情", "更新数据", "拉取")) and symbols:
        sym = symbols[0]
        ac = _detect_asset_class(clean_msg, db, sym)
        provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db, auto_fetch=True)
        res = await asyncio.to_thread(provider.ensure_market_data, sym, ac, None, True)
        actions.append({"tool": "fetch_market_data", "status": "ok" if res.get("fetched") else "skipped", "detail": f"{sym}: {res.get('source')} ({res.get('rows')}行)"})
        if res.get("fetched"):
            reply_parts.append(f"🌐 已为您拉取 **{sym}** 最新日线行情（来源：`{res['source']}`，共 {res['rows']} 条，最新 `{res.get('last_bar_date')}`）。")
        else:
            reply_parts.append(f"⚠️ 未能拉取 **{sym}** 新行情（原因：`{res.get('reason')}`）。")

    # 2c. Run lightweight radar
    if any(k in clean_msg for k in ("跑雷达", "运行雷达", "轻量雷达", "全池扫描", "扫描观察池")):
        target_syms = symbols or None
        radar_res = await runner.run_radar(symbols=target_syms)
        actions.append({"tool": "run_light_radar", "status": "ok", "detail": f"已扫描 {len(radar_res)} 只标的"})
        red_n = sum(1 for x in radar_res if x.get("radar_status") == "HIGH_RED")
        yel_n = sum(1 for x in radar_res if x.get("radar_status") == "MEDIUM_YELLOW")
        reply_parts.append(f"📡 轻量雷达已完成扫描（共 {len(radar_res)} 只：🔴红灯 {red_n} · 🟡黄灯 {yel_n}）。")

    # 2d. Trigger deep dive (ALWAYS defaults to require_dispatch_confirm=True for founder gate!)
    if any(k in clean_msg for k in ("深度体检", "深检", "深度分析", "体检")) and symbols:
        sym = symbols[0]
        ac = _detect_asset_class(clean_msg, db, sym)
        hz = _detect_horizon(clean_msg, db, sym)
        try:
            run_id = await asyncio.to_thread(
                runner.create_deep_dive_run,
                symbol=sym,
                asset_class=ac,
                horizon=hz,
                focus_note=f"创始人秘书代发起：{clean_msg[:120]}",
                require_dispatch_confirm=True,
            )
            if background_tasks is not None:
                background_tasks.add_task(runner.execute_deep_dive_run, run_id)
            else:
                await runner.execute_deep_dive_run(run_id)
            actions.append({"tool": "trigger_deep_dive", "status": "ok", "detail": f"{sym} -> {run_id} (含编组确认门禁)"})
            reply_parts.append(
                f"🚀 已为 **{sym}**（{ac.value} / {hz.value}）发起深度体检（任务号 `{run_id}`）。\n"
                f"任务已默认开启 **⏸️ 第 1→2 部门编组确认门禁**：跑完量化与调度官后将暂停并呈报编组草案，等您确认微调后再放行第 2~5 部门。"
            )
        except DuplicateRunError as exc:
            actions.append({"tool": "trigger_deep_dive", "status": "duplicate", "detail": str(exc)})
            reply_parts.append(f"⏳ {exc}")

    # 2e. Push current executive briefing to IM webhooks
    if any(k in clean_msg for k in ("推送简报", "发到钉钉", "发到企微", "推送到群", "发送汇报")):
        briefing = build_executive_briefing(db)
        push_res = await asyncio.to_thread(
            dispatch_event_notification,
            db,
            "manual",
            "💼 创始人秘书 · 实时公司态势汇报",
            briefing["summary_markdown"],
        )
        actions.append({"tool": "push_briefing", "status": "ok" if push_res else "no_channel", "detail": str(push_res)})
        if push_res:
            reply_parts.append("📨 已将最新公司态势简报推送至已配置的 IM 通道。")
        else:
            reply_parts.append("ℹ️ 尚未配置企业微信或钉钉 Webhook，请前往「⚙️ 红线与系统配置」填写后即可一键推送。")

    # 2f. Query specific card / symbol details or executive briefing
    if not reply_parts:
        briefing = build_executive_briefing(db)
        if symbols:
            sym = symbols[0]
            card = (
                db.query(RiskCard)
                .filter_by(symbol=sym)
                .order_by(RiskCard.created_at.desc())
                .first()
            )
            wl_item = db.query(WatchlistItem).filter_by(symbol=sym).first()
            actions.append({"tool": "get_symbol_detail", "status": "ok", "detail": f"查询 {sym}"})
            if card:
                cp = card.card_payload or {}
                reply_parts.append(
                    f"📄 **{sym} 最新体检卡（`{card.card_id}` · {card.ai_rating} · {card.status}）**\n"
                    f"- **综合结论**：{cp.get('executive_summary', '暂无')}\n"
                    f"- **硬红线**：{len(cp.get('red_vetoes') or [])} 条 | **黄灯警戒**：{len(cp.get('yellow_alerts') or [])} 条\n"
                    f"- **数据日期**：{cp.get('last_bar_date') or '--'}"
                )
            elif wl_item:
                s = wl_item.last_radar_summary or {}
                reply_parts.append(
                    f"📡 **{sym} 观察池雷达状态**：{wl_item.last_radar_status or '待巡检'}（数据日期：{wl_item.last_data_date or '无'}）\n"
                    f"- 20D波动率：`{s.get('vol20', '--')}%` | MDD：`{s.get('mdd', '--')}%` | 95%VaR：`{s.get('var95', '--')}%`"
                )
            else:
                reply_parts.append(f"目前库中暂无 **{sym}** 的观察池或体检卡记录。您可以直接对我说：`把 {sym} 加入观察池` 或 `对 {sym} 发起深度体检`。")
        elif any(k in low for k in ("简报", "汇报", "近况", "待审", "总结", "早报", "晚报", "状态", "汇总")):
            actions.append({"tool": "get_company_briefing", "status": "ok", "detail": "汇总实时态势"})
            reply_parts.append("💼 **创始人实时简报**\n\n" + briefing["summary_markdown"])
        else:
            # Free-form Q&A: use live LLM if configured, else deterministic briefing + guidance
            router = getattr(runner, "router", None) or LLMRouter()
            if router.is_live_configured():
                sys_prompt = (
                    "你是 1 人 AI 风控公司的【创始人专属秘书（双向大管家）】。"
                    "请基于下方真实公司态势数据，用简明、专业的高管汇报口吻回答创始人问题。"
                    "严禁编造不存在的标的代码、卡号或数字；涉及终审签发与修改风控红线必须提醒由创始人本人确认。"
                )
                user_payload = {
                    "founder_message": clean_msg,
                    "company_briefing": briefing,
                }
                res_obj, _ = await router.generate_structured(
                    tier=ModelTier.FAST,
                    system_prompt=sys_prompt,
                    user_prompt=json.dumps(user_payload, ensure_ascii=False),
                    schema_cls=_SecretaryReplySchema,
                    fallback_fn=lambda: _SecretaryReplySchema(
                        reply="💼 收到！这是当前公司最新态势：\n\n" + briefing["summary_markdown"]
                    ),
                )
                actions.append({"tool": "get_company_briefing", "status": "ok", "detail": "AI 综合答复"})
                reply_parts.append(res_obj.reply)
            else:
                actions.append({"tool": "get_company_briefing", "status": "ok", "detail": "离线态势汇总"})
                reply_parts.append(
                    "💼 **当前公司态势汇报**\n\n"
                    + briefing["summary_markdown"]
                    + "\n\n---\n您可以直接对我下达指令，例如：`把 NVDA 加入观察池`、`拉取 INTC 行情`、`跑一遍轻量雷达`、`对 AAPL 发起深度体检`、`推送简报到群`。"
                )

    final_reply = "\n\n".join(reply_parts)
    _persist_exchange(db, clean_msg, final_reply, actions, guardrail_triggered=False)
    return {
        "reply": final_reply,
        "actions_taken": actions,
        "guardrail_triggered": False,
    }
