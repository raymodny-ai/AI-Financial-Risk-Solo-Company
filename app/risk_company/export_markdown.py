"""Deterministic Markdown exporter for RiskCard archives (Obsidian-ready YAML frontmatter)."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.risk_company.models import ReviewAudit, RiskCard

logger = logging.getLogger(__name__)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def render_risk_card_markdown(card: RiskCard, audit: Optional[ReviewAudit] = None) -> str:
    """Render a RiskCard (+ optional sealed ReviewAudit) into clean Obsidian-flavored Markdown."""
    payload: Dict[str, Any] = dict(card.card_payload or {})
    as_of = card.as_of_date.isoformat() if card.as_of_date else ""
    sha_hash = audit.sha256_hash if audit else ""
    decision = card.human_decision or "PENDING_REVIEW"

    fm = [
        "---",
        f"card_id: {card.card_id}",
        f"symbol: {card.symbol}",
        f"asset_class: {card.asset_class}",
        f"horizon_tag: {card.horizon_tag}",
        f"as_of_date: {as_of}",
        f"ai_rating: {card.ai_rating}",
        f"status: {card.status}",
        f"human_decision: {decision}",
        f"provenance_passed: {str(bool(card.provenance_passed)).lower()}",
        f"llm_mode: {card.llm_mode or 'QODER_MCP'}",
    ]
    if sha_hash:
        fm.append(f"sha256_hash: {sha_hash}")
    fm.append("tags: [solo-risk-desk, risk-card]")
    fm.append("---")

    lines: List[str] = ["\n".join(fm), ""]
    lines.append(f"# {card.symbol} 入场风险体检卡（{card.card_id}）")
    lines.append("")
    lines.append(
        f"- **AI 评级**：`{card.ai_rating}` | **类别**：`{card.asset_class}` | **周期**：`{card.horizon_tag}` | "
        f"**溯源核验**：`{'通过' if card.provenance_passed else '未通过'}`"
    )
    lines.append(f"- **状态**：`{card.status}` | **数据截止**：`{payload.get('last_bar_date') or as_of}`")
    lines.append("")
    lines.append("## 一、核心风控结论")
    lines.append(str(payload.get("executive_summary") or "暂无摘要"))
    lines.append("")

    red_vetoes = payload.get("red_vetoes") or []
    yellow_alerts = payload.get("yellow_alerts") or []
    if red_vetoes or yellow_alerts:
        lines.append("## 二、硬红线与软警戒")
        for v in red_vetoes:
            lines.append(f"- 🔴 **{v.get('rule_id', '')}**：{v.get('message', '')}")
        for a in yellow_alerts:
            lines.append(f"- 🟡 **{a.get('rule_id', '')}**：{a.get('message', '')}")
        lines.append("")

    claims = payload.get("claims") or []
    if claims:
        lines.append("## 三、带溯源锚点关键论断")
        for c in claims:
            refs = ", ".join(c.get("evidence_refs") or [])
            lines.append(f"- {c.get('text', '')} (`{refs}`)")
        lines.append("")

    metrics = payload.get("metrics") or {}
    non_null_metrics = [(k, v) for k, v in metrics.items() if isinstance(v, dict) and v.get("value") is not None]
    if non_null_metrics:
        lines.append("## 四、第 1 部门确定性量化核心快照")
        lines.append("| 指标 ID | 名称 | 数值 | 单位 |")
        lines.append("| :--- | :--- | :---: | :---: |")
        for mid, m in non_null_metrics[:25]:
            lines.append(f"| `{mid}` | {m.get('label', mid)} | `{m.get('value')}` | {m.get('unit', '')} |")
        lines.append("")

    briefs = payload.get("specialist_briefs") or []
    if briefs:
        lines.append("## 五、专项分析师简报")
        for b in briefs:
            role = b.get("department_role") or b.get("role") or "专项分析师"
            lines.append(f"### {role}")
            lines.append(str(b.get("summary") or ""))
            for rk in (b.get("key_risks") or []):
                lines.append(f"- ⚠️ {rk}")
            lines.append("")

    debate = payload.get("debate") or {}
    if debate:
        lines.append("## 六、多空对抗核心分歧")
        for d in (debate.get("core_divergences") or []):
            lines.append(f"- {d}")
        for t in (debate.get("downside_liquidity_triggers") or []):
            lines.append(f"- 🔻 下行触发：{t}")
        lines.append("")

    if card.status == "ARCHIVED" or card.human_decision:
        lines.append("## 七、创始人终审封存记录")
        lines.append(f"- **最终裁决**：`{card.human_decision}`")
        lines.append(f"- **创始人批注**：{card.human_notes or '无'}")
        if audit:
            if audit.override_reason_code:
                lines.append(f"- **红灯覆写归因**：`{audit.override_reason_code}`")
            if audit.invalidation_plan:
                lines.append(f"- **止损/逻辑失效条件**：{audit.invalidation_plan}")
            if audit.position_size_pct is not None:
                lines.append(f"- **计划仓位占比**：`{audit.position_size_pct}%`")
            lines.append(f"- **SHA-256 审计哈希**：`{audit.sha256_hash}`")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def export_risk_card_markdown(card: RiskCard, audit: Optional[ReviewAudit] = None) -> str:
    """Export RiskCard to user_feeds/reports/cards/ and optionally obsidian_cards_dir; returns primary file path."""
    md_text = render_risk_card_markdown(card, audit=audit)
    as_of = card.as_of_date.isoformat() if card.as_of_date else "unknown"
    filename = f"{as_of}_{card.symbol}_{card.card_id}.md"

    primary_path = Path(settings.user_feeds_dir) / "reports" / "cards" / filename
    _atomic_write(primary_path, md_text)

    obs_dir = (getattr(settings, "obsidian_cards_dir", "") or "").strip()
    if obs_dir:
        try:
            obs_path = Path(obs_dir) / filename
            _atomic_write(obs_path, md_text)
        except Exception as exc:
            logger.warning("Failed mirroring Markdown card to obsidian_cards_dir (%s): %s", obs_dir, exc)

    return str(primary_path)
