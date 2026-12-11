"""Unified Webhook notification dispatcher supporting WeCom (企业微信) and DingTalk (钉钉)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
import urllib.parse
from typing import Any, Dict, Optional

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.risk_company.models import RuleConfig

logger = logging.getLogger(__name__)


def _sign_dingtalk_url(webhook_url: str, secret: str) -> str:
    """Append DingTalk HMAC-SHA256 timestamp and sign query params when secret is configured."""
    if not secret:
        return webhook_url
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={timestamp}&sign={sign}"


class NotificationDispatcher:
    """Sends Markdown executive briefings and alerts to configured IM webhooks."""

    def __init__(
        self,
        wecom_webhook_url: str = "",
        dingtalk_webhook_url: str = "",
        dingtalk_webhook_secret: str = "",
        timeout_seconds: float = 10.0,
    ):
        self.wecom_webhook_url = (wecom_webhook_url or "").strip()
        self.dingtalk_webhook_url = (dingtalk_webhook_url or "").strip()
        self.dingtalk_webhook_secret = (dingtalk_webhook_secret or "").strip()
        self.timeout_seconds = timeout_seconds

    def has_any_channel(self) -> bool:
        return bool(self.wecom_webhook_url or self.dingtalk_webhook_url)

    def send_markdown(self, title: str, markdown_body: str) -> Dict[str, Any]:
        """Send a Markdown message to all configured webhook channels without raising."""
        results: Dict[str, Any] = {}
        full_md = f"### {title}\n{markdown_body}" if title else markdown_body

        if self.wecom_webhook_url:
            try:
                with httpx.Client(timeout=self.timeout_seconds) as client:
                    resp = client.post(
                        self.wecom_webhook_url,
                        json={"msgtype": "markdown", "markdown": {"content": full_md[:3800]}},
                    )
                ok = resp.status_code == 200 and (resp.json().get("errcode", 0) == 0)
                results["wecom"] = {"ok": ok, "status_code": resp.status_code, "detail": resp.text[:200]}
            except Exception as exc:
                logger.warning("WeCom webhook send failed: %s", exc)
                results["wecom"] = {"ok": False, "detail": str(exc)}

        if self.dingtalk_webhook_url:
            try:
                signed_url = _sign_dingtalk_url(self.dingtalk_webhook_url, self.dingtalk_webhook_secret)
                with httpx.Client(timeout=self.timeout_seconds) as client:
                    resp = client.post(
                        signed_url,
                        json={
                            "msgtype": "markdown",
                            "markdown": {"title": title or "风控秘书汇报", "text": full_md[:3800]},
                        },
                    )
                ok = resp.status_code == 200 and (resp.json().get("errcode", 0) == 0)
                results["dingtalk"] = {"ok": ok, "status_code": resp.status_code, "detail": resp.text[:200]}
            except Exception as exc:
                logger.warning("DingTalk webhook send failed: %s", exc)
                results["dingtalk"] = {"ok": False, "detail": str(exc)}

        return results


def default_notifications_config() -> Dict[str, Any]:
    wecom = (getattr(settings, "wecom_webhook_url", "") or "").strip()
    ding = (getattr(settings, "dingtalk_webhook_url", "") or "").strip()
    ding_sec = (getattr(settings, "dingtalk_webhook_secret", "") or "").strip()
    feishu_id = (getattr(settings, "feishu_app_id", "") or "").strip()
    feishu_sec = (getattr(settings, "feishu_app_secret", "") or "").strip()
    feishu_recv = (getattr(settings, "feishu_receive_id", "") or "").strip()
    feishu_recv_type = (getattr(settings, "feishu_receive_id_type", "chat_id") or "chat_id").strip()
    return {
        "enabled": bool(wecom or ding or (feishu_id and feishu_sec and feishu_recv)),
        "wecom_webhook_url": wecom,
        "dingtalk_webhook_url": ding,
        "dingtalk_webhook_secret": ding_sec,
        "feishu_enabled": bool(feishu_id and feishu_sec and feishu_recv),
        "feishu_app_id": feishu_id,
        "feishu_app_secret": feishu_sec,
        "feishu_receive_id": feishu_recv,
        "feishu_receive_id_type": feishu_recv_type,
        "notify_on_dispatch_gate": True,
        "notify_on_pending_card": True,
        "notify_on_radar_alert": True,
    }


def load_notifications_config(db: Session) -> Dict[str, Any]:
    base = default_notifications_config()
    row = db.query(RuleConfig).filter_by(config_key="notifications").first()
    if row and isinstance(row.config_value, dict):
        val = row.config_value
        for key in (
            "enabled",
            "feishu_enabled",
            "notify_on_dispatch_gate",
            "notify_on_pending_card",
            "notify_on_radar_alert",
        ):
            if val.get(key) is not None:
                base[key] = bool(val[key])
        for key in (
            "wecom_webhook_url",
            "dingtalk_webhook_url",
            "dingtalk_webhook_secret",
            "feishu_app_id",
            "feishu_app_secret",
            "feishu_receive_id",
            "feishu_receive_id_type",
        ):
            if val.get(key) is not None:
                base[key] = str(val[key]).strip()
    return base


def save_notifications_config(db: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
    row = db.query(RuleConfig).filter_by(config_key="notifications").first()
    if row is None:
        db.add(RuleConfig(config_key="notifications", config_value=payload))
    else:
        row.config_value = payload
    db.commit()
    return load_notifications_config(db)


def dispatch_event_notification(
    db: Session,
    event_type: str,
    title: str,
    markdown_body: str,
    feishu_card: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Send notification to WeCom, DingTalk, and/or Feishu interactive card."""
    cfg = load_notifications_config(db)
    if event_type != "manual":
        if not cfg.get("enabled"):
            return None
        flag_map = {
            "dispatch_gate": "notify_on_dispatch_gate",
            "pending_card": "notify_on_pending_card",
            "radar_alert": "notify_on_radar_alert",
        }
        flag = flag_map.get(event_type)
        if flag and not cfg.get(flag, True):
            return None

    results: Dict[str, Any] = {}
    dispatcher = NotificationDispatcher(
        wecom_webhook_url=cfg.get("wecom_webhook_url", ""),
        dingtalk_webhook_url=cfg.get("dingtalk_webhook_url", ""),
        dingtalk_webhook_secret=cfg.get("dingtalk_webhook_secret", ""),
    )
    if dispatcher.has_any_channel():
        results.update(dispatcher.send_markdown(title=title, markdown_body=markdown_body))

    if (
        cfg.get("feishu_enabled")
        and cfg.get("feishu_app_id")
        and cfg.get("feishu_app_secret")
        and cfg.get("feishu_receive_id")
    ):
        from app.risk_company.notifications.feishu import FeishuClient

        f_client = FeishuClient(cfg["feishu_app_id"], cfg["feishu_app_secret"])
        card_obj = feishu_card or FeishuClient.build_briefing_card(title, markdown_body)
        results["feishu"] = f_client.send_card(
            receive_id=cfg["feishu_receive_id"],
            receive_id_type=cfg.get("feishu_receive_id_type", "chat_id"),
            card=card_obj,
        )

    return results
