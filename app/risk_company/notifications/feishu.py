"""Feishu (Lark) self-built app bot: interactive cards, bidirectional secretary commands, and WS long-connection bridge."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy.orm import Session

from app.risk_company.agents.secretary import handle_secretary_chat

logger = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"

_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: Dict[str, tuple[str, float]] = {}


def clear_feishu_token_cache() -> None:
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()


class FeishuClient:
    """Lightweight Feishu Open Platform HTTP client (zero mandatory SDK dependency)."""

    def __init__(self, app_id: str, app_secret: str, timeout_seconds: float = 10.0):
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self.timeout_seconds = timeout_seconds

    def is_configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def get_tenant_access_token(self) -> Optional[str]:
        if not self.is_configured():
            return None
        now = time.monotonic()
        with _TOKEN_LOCK:
            cached = _TOKEN_CACHE.get(self.app_id)
            if cached and cached[1] > now:
                return cached[0]

        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(
                    f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
                    json={"app_id": self.app_id, "app_secret": self.app_secret},
                )
            data = resp.json()
            if resp.status_code == 200 and data.get("code") == 0 and data.get("tenant_access_token"):
                tok = str(data["tenant_access_token"])
                ttl = max(60, int(data.get("expire", 7200)) - 120)
                with _TOKEN_LOCK:
                    _TOKEN_CACHE[self.app_id] = (tok, now + ttl)
                return tok
            logger.warning("Feishu tenant_access_token failed: %s", resp.text[:200])
            return None
        except Exception as exc:
            logger.warning("Feishu tenant_access_token exception: %s", exc)
            return None

    @staticmethod
    def build_briefing_card(title: str, markdown_body: str, template: str = "blue") -> Dict[str, Any]:
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title[:100]},
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": markdown_body[:3800]},
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": "Solo AI Risk Desk · 创始人双向秘书（终审签字与硬阈值修改留给创始人）"}
                    ],
                },
            ],
        }

    @staticmethod
    def build_dispatch_gate_card(
        run_id: str,
        symbol: str,
        asset_class: str,
        horizon_tag: str,
        dispatch_plan: Dict[str, Any],
    ) -> Dict[str, Any]:
        seats = list(dispatch_plan.get("selected_seats") or [])
        customs = list(dispatch_plan.get("custom_specialists") or [])
        rationale = str(dispatch_plan.get("rationale") or "调度官已拟定编组草案，请确认后放行第 2~5 部门深检。")
        seats_str = "、".join(seats) or "--"
        custom_str = "、".join(str(c.get("role_name", "")) for c in customs if c.get("role_name"))
        md = (
            f"**标的**：`{symbol}` ({asset_class} / {horizon_tag})\n"
            f"**任务号**：`{run_id}`\n"
            f"**拟派系统专家**：{seats_str}\n"
            + (f"**✨ AI 临时增派**：{custom_str}\n" if custom_str else "")
            + f"**调度理由**：{rationale}\n\n"
            "您可以直接点击下方按钮按当前草案放行，或前往 Web 总控台微调专家后再放行。"
        )
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"⏸️ 编组待确认 · {symbol}"},
                "template": "orange",
            },
            "elements": [
                {"tag": "markdown", "content": md},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "🚀 按建议放行第 2~5 部门深检"},
                            "type": "primary",
                            "value": {
                                "action": "confirm_dispatch",
                                "run_id": run_id,
                                "selected_seats": seats,
                                "custom_specialists": customs,
                                "rationale": rationale,
                            },
                        }
                    ],
                },
            ],
        }

    def send_card(self, receive_id: str, receive_id_type: str, card: Dict[str, Any]) -> Dict[str, Any]:
        tok = self.get_tenant_access_token()
        if not tok:
            return {"ok": False, "detail": "无法获取飞书 tenant_access_token"}
        rid_type = receive_id_type if receive_id_type in ("chat_id", "open_id", "user_id") else "chat_id"
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(
                    f"{FEISHU_API_BASE}/im/v1/messages",
                    params={"receive_id_type": rid_type},
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "receive_id": receive_id,
                        "msg_type": "interactive",
                        "content": json.dumps(card, ensure_ascii=False),
                    },
                )
            data = resp.json()
            ok = resp.status_code == 200 and data.get("code") == 0
            return {"ok": ok, "status_code": resp.status_code, "detail": resp.text[:200]}
        except Exception as exc:
            logger.warning("Feishu send_card exception: %s", exc)
            return {"ok": False, "detail": str(exc)}

    def reply_text(self, message_id: str, text: str) -> Dict[str, Any]:
        tok = self.get_tenant_access_token()
        if not tok:
            return {"ok": False, "detail": "无法获取飞书 tenant_access_token"}
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(
                    f"{FEISHU_API_BASE}/im/v1/messages/{message_id}/reply",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "msg_type": "text",
                        "content": json.dumps({"text": text[:3800]}, ensure_ascii=False),
                    },
                )
            data = resp.json()
            ok = resp.status_code == 200 and data.get("code") == 0
            return {"ok": ok, "status_code": resp.status_code, "detail": resp.text[:200]}
        except Exception as exc:
            logger.warning("Feishu reply_text exception: %s", exc)
            return {"ok": False, "detail": str(exc)}


async def handle_feishu_text_event(
    text: str,
    db: Session,
    runner: Any,
    background_tasks: Any = None,
) -> Dict[str, Any]:
    """Route incoming Feishu text commands directly through Founder Secretary with full guardrails."""
    return await handle_secretary_chat(
        message=text,
        db=db,
        runner=runner,
        background_tasks=background_tasks,
    )


async def handle_feishu_card_action(
    action_value: Dict[str, Any],
    runner: Any,
    background_tasks: Any = None,
) -> Dict[str, Any]:
    """Handle Feishu interactive card button callbacks (currently supports confirm_dispatch)."""
    act = str((action_value or {}).get("action") or "").strip()
    if act != "confirm_dispatch":
        return {
            "ok": False,
            "toast": {"type": "warning", "content": "仅支持编组放行操作；终审签发与阈值修改请前往 Web 总控台本人确认。"},
        }

    run_id = str(action_value.get("run_id") or "").strip()
    selected_seats = list(action_value.get("selected_seats") or [])
    custom_specialists = list(action_value.get("custom_specialists") or [])
    rationale = str(action_value.get("rationale") or "创始人通过飞书卡片确认放行")

    ok, reason, step_seq = await asyncio.to_thread(
        runner.confirm_dispatch_plan,
        run_id,
        selected_seats,
        custom_specialists,
        rationale,
    )
    if not ok:
        return {"ok": False, "toast": {"type": "error", "content": reason or "编组放行失败"}}

    if background_tasks is not None:
        background_tasks.add_task(runner.execute_deep_dive_run, run_id, "specialists_node", step_seq)
    else:
        asyncio.create_task(runner.execute_deep_dive_run(run_id, start_node="specialists_node", initial_step=step_seq))

    return {
        "ok": True,
        "run_id": run_id,
        "toast": {"type": "success", "content": f"已放行 {run_id}，正在执行第 2~5 部门深检"},
        "card": FeishuClient.build_briefing_card(
            title=f"✅ 已放行深检 · {run_id}",
            markdown_body=f"创始人已通过飞书确认编组（系统专家：`{', '.join(selected_seats) or '--'}`），第 2~5 部门正在全力推进！",
            template="green",
        ),
    }


class FeishuWSBridge:
    """Optional background WebSocket long-connection worker using lark-oapi (no public domain needed on NAS)."""

    def __init__(self, session_factory: Any, runner: Any):
        self.session_factory = session_factory
        self.runner = runner
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._status = "idle"

    def status_summary(self) -> Dict[str, Any]:
        try:
            import lark_oapi  # noqa: F401
            sdk_installed = True
        except ImportError:
            sdk_installed = False
        return {
            "running": self._running,
            "status": self._status,
            "sdk_installed": sdk_installed,
        }

    def start_if_configured(self, app_id: str, app_secret: str) -> bool:
        if self._running or not app_id or not app_secret:
            return False
        try:
            import lark_oapi as lark
        except ImportError:
            self._status = "sdk_not_installed (install lark-oapi to enable WS long-connection)"
            logger.info("Feishu WS bridge skipped: optional package 'lark-oapi' is not installed.")
            return False

        client = FeishuClient(app_id, app_secret)

        def _on_message(data: Any) -> None:
            try:
                msg = data.event.message
                raw_content = json.loads(msg.content or "{}")
                text = str(raw_content.get("text") or "").strip()
                if not text:
                    return
                with self.session_factory() as db:
                    res = asyncio.run(handle_feishu_text_event(text, db, self.runner))
                client.reply_text(msg.message_id, res.get("reply", ""))
            except Exception as exc:
                logger.warning("Feishu WS message handler error: %s", exc)

        def _run_ws() -> None:
            self._running = True
            self._status = "connected"
            try:
                event_handler = (
                    lark.EventDispatcherHandler.builder("", "")
                    .register_p2_im_message_receive_v1(_on_message)
                    .build()
                )
                ws_cli = lark.ws.Client(app_id, app_secret, event_handler=event_handler, log_level=lark.LogLevel.WARNING)
                ws_cli.start()
            except Exception as exc:
                self._status = f"error: {exc}"
                logger.warning("Feishu WS bridge stopped with error: %s", exc)
            finally:
                self._running = False

        self._thread = threading.Thread(target=_run_ws, name="feishu-ws-bridge", daemon=True)
        self._thread.start()
        return True
