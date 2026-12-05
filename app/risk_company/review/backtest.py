"""Department 5 weekly cohort backtest & dual-track threshold calibration engine."""
import math
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set

import pandas as pd
from sqlalchemy.orm import Session

from app.risk_company.data_providers.provider import (
    UserFeedDataProvider,
    count_xnys_sessions_between,
    get_expected_latest_session,
)
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.models import PostMortemLesson, ReviewAudit, RiskCard, RuleConfig, WeeklyBacktest
from app.risk_company.quant.schemas import RuleThresholdsConfig


def _maturity_stage(horizon: HorizonTag, sessions_elapsed: int) -> str:
    if horizon == HorizonTag.SWING:
        return "MATURED" if sessions_elapsed >= 5 else "PENDING_MATURITY"
    if sessions_elapsed >= 60:
        return "MATURED"
    if sessions_elapsed >= 20:
        return "PRELIMINARY"
    return "PENDING_MATURITY"


def _realized_drawdown_pct(bars: pd.DataFrame, entry_date: date, entry_close: Optional[float], max_days: int) -> Optional[float]:
    if bars.empty or "close" not in bars.columns:
        return None
    post = bars[bars["date"] > entry_date].copy()
    if post.empty:
        return None
    post = post.iloc[:max_days]
    closes = pd.to_numeric(post["adj_close"] if "adj_close" in post.columns else post["close"], errors="coerce").dropna()
    if closes.empty:
        return None

    dd_from_entry = 0.0
    if entry_close and entry_close > 0:
        dd_from_entry = max(0.0, (entry_close - float(closes.min())) / entry_close * 100.0)

    peak = closes.cummax()
    intra_dd = float(((peak - closes) / peak * 100.0).max())
    return round(max(dd_from_entry, intra_dd), 3)


def run_weekly_backtest(
    db: Session,
    provider: UserFeedDataProvider,
    as_of_date: Optional[date] = None,
) -> WeeklyBacktest:
    """Settle matured archived RiskCards and compute dual-track AI vs Founder calibration proposals."""
    eff_date = as_of_date or get_expected_latest_session()
    cards = db.query(RiskCard).filter_by(status="ARCHIVED").order_by(RiskCard.as_of_date.asc()).all()

    # Cards already used in an applied calibration run should not emit duplicate threshold shifts
    already_calibrated: Set[str] = set()
    for prev_bt in db.query(WeeklyBacktest).filter_by(applied=True).all():
        for d in (prev_bt.details or []):
            if d.get("maturity_status") == "MATURED" and d.get("card_id"):
                already_calibrated.add(d["card_id"])

    matured_details: List[Dict[str, Any]] = []
    preliminary_details: List[Dict[str, Any]] = []
    pending_count = 0

    ai_red_total = 0
    ai_red_hits = 0
    ai_green_total = 0
    ai_green_misses = 0
    yellow_total = 0
    yellow_realized_hits = 0
    override_total = 0
    override_wins = 0
    override_reason_buckets: Dict[str, Dict[str, Any]] = {}

    audits_by_card: Dict[str, ReviewAudit] = {a.card_id: a for a in db.query(ReviewAudit).all()}
    existing_lesson_cards: Set[str] = {r[0] for r in db.query(PostMortemLesson.card_id).all()}

    tighten_signals: List[str] = []
    relax_signals: List[str] = []
    new_lessons: List[PostMortemLesson] = []

    for card in cards:
        horizon = HorizonTag(card.horizon_tag)
        anchor_date = card.as_of_date
        if card.reviewed_at is not None and card.reviewed_at.date() > card.as_of_date and card.reviewed_at.date() <= eff_date:
            anchor_date = card.reviewed_at.date()
        elapsed = count_xnys_sessions_between(anchor_date, eff_date)
        stage = _maturity_stage(horizon, elapsed)

        if stage == "PENDING_MATURITY":
            card.maturity_status = "PENDING_MATURITY"
            pending_count += 1
            continue

        bundle = provider.load_bundle(card.symbol, AssetClass(card.asset_class), as_of_date=eff_date)
        window_days = 5 if horizon == HorizonTag.SWING else (60 if stage == "MATURED" else 20)
        payload = card.card_payload or {}
        entry_close = payload.get("latest_close")
        realized_dd = _realized_drawdown_pct(bundle.bars, anchor_date, entry_close, window_days)
        if realized_dd is None:
            card.maturity_status = "PENDING_MATURITY"
            pending_count += 1
            continue

        card.maturity_status = stage

        metrics = payload.get("metrics") or {}
        prior_var95 = (metrics.get("Q-GEN-VAR95") or {}).get("value")
        var_bound = (float(prior_var95) * math.sqrt(window_days)) if prior_var95 is not None else 0.0
        fixed_bound = 6.0 if horizon == HorizonTag.SWING else (12.0 if stage == "MATURED" else 8.0)
        threshold = max(var_bound, fixed_bound)
        risk_realized = realized_dd >= threshold

        row_detail = {
            "card_id": card.card_id,
            "symbol": card.symbol,
            "asset_class": card.asset_class,
            "horizon_tag": card.horizon_tag,
            "maturity_status": stage,
            "sessions_elapsed": elapsed,
            "ai_rating": card.ai_rating,
            "human_decision": card.human_decision,
            "realized_drawdown_pct": realized_dd,
            "risk_threshold_pct": round(threshold, 2),
            "risk_realized": risk_realized,
        }

        if stage == "PRELIMINARY":
            preliminary_details.append(row_detail)
            pending_count += 1
            continue

        matured_details.append(row_detail)

        def _record_override(is_win: bool) -> None:
            nonlocal override_total, override_wins
            override_total += 1
            if is_win:
                override_wins += 1
            audit = audits_by_card.get(card.card_id)
            code = (audit.override_reason_code if audit and audit.override_reason_code else None) or "UNSPECIFIED"
            bucket = override_reason_buckets.setdefault(code, {"total": 0, "wins": 0, "win_rate": 0.0})
            bucket["total"] += 1
            if is_win:
                bucket["wins"] += 1
            bucket["win_rate"] = round(bucket["wins"] / bucket["total"], 4)

        def _maybe_add_lesson(lesson_type: str, weight: float, text: str) -> None:
            if card.card_id in existing_lesson_cards:
                return
            existing_lesson_cards.add(card.card_id)
            new_lessons.append(
                PostMortemLesson(
                    card_id=card.card_id,
                    symbol=card.symbol,
                    asset_class=card.asset_class,
                    horizon_tag=card.horizon_tag,
                    lesson_type=lesson_type,
                    regime_summary=f"回撤 {realized_dd:.2f}% / 判定阈值 {threshold:.1f}% / 创始人={card.human_decision or '-'}",
                    lesson_text=text,
                    weight=weight,
                )
            )

        if card.ai_rating == "HIGH_RED":
            ai_red_total += 1
            if risk_realized:
                ai_red_hits += 1
        elif card.ai_rating == "MEDIUM_YELLOW":
            yellow_total += 1
            if risk_realized:
                yellow_realized_hits += 1
                _maybe_add_lesson(
                    "YELLOW_REALIZED",
                    1.2,
                    f"历史黄灯警戒标的 {card.symbol}({card.horizon_tag}) 事后回撤 {realized_dd:.1f}% 兑现风险，黄灯警戒条目不应被轻视。",
                )
        elif card.ai_rating == "LOW_GREEN":
            ai_green_total += 1
            if risk_realized:
                ai_green_misses += 1
                if card.card_id not in already_calibrated:
                    tighten_signals.append(card.asset_class)
                _maybe_add_lesson(
                    "FALSE_GREEN_MISS",
                    1.5,
                    f"历史误判教训：{card.symbol}({card.asset_class}/{card.horizon_tag}) 曾获 AI 绿灯，但后续最大回撤达 {realized_dd:.1f}% (阈值 {threshold:.1f}%)，须深挖尾部杠杆、流动性或事件盲区。",
                )

        if card.ai_rating == "LOW_GREEN" and card.human_decision == "REJECT":
            _record_override(risk_realized)
        elif card.ai_rating == "HIGH_RED" and card.human_decision == "APPROVE":
            _record_override(not risk_realized)
            if not risk_realized:
                if not card.forced_high_red and card.card_id not in already_calibrated:
                    relax_signals.append(card.asset_class)
                audit = audits_by_card.get(card.card_id)
                reason_label = (audit.override_reason_code if audit and audit.override_reason_code else "常规复核")
                _maybe_add_lesson(
                    "FALSE_RED_OVERRIDE",
                    1.0,
                    f"历史过严警示：{card.symbol} 曾遭 AI 红灯否决但被创始人以 [{reason_label}] 放行后仅回撤 {realized_dd:.1f}% (<{threshold:.1f}%)，建议区分结构性红线与噪音波动。",
                )

    suggestions: List[Dict[str, Any]] = []
    cfg_row = db.query(RuleConfig).filter_by(config_key="thresholds").first()
    cur_cfg = RuleThresholdsConfig(**cfg_row.config_value) if cfg_row and cfg_row.config_value else RuleThresholdsConfig()

    # Safety cap: at most 2 applied threshold relaxations within a rolling 30-day window
    cutoff_30d = eff_date - timedelta(days=30)
    recent_relax_count = 0
    for prev_bt in db.query(WeeklyBacktest).filter(WeeklyBacktest.applied.is_(True), WeeklyBacktest.run_date >= cutoff_30d).all():
        has_relax = any(
            s.get("action") == "RELAX" or (s.get("proposed") is not None and s.get("current") is not None and float(s["proposed"]) > float(s["current"]))
            for s in (prev_bt.calibration_suggestions or [])
        )
        if has_relax:
            recent_relax_count += 1
    allow_relax = recent_relax_count < 2

    if "STOCK" in tighten_signals:
        suggestions.append(
            {
                "param": "stock_debt_to_assets_max",
                "current": cur_cfg.stock_debt_to_assets_max,
                "proposed": round(max(0.55, cur_cfg.stock_debt_to_assets_max - 0.05), 2),
                "action": "TIGHTEN",
                "reason": "复盘发现个股 AI 绿灯样本事后风险兑现，建议收紧负债率红线",
            }
        )
    if "ETF" in tighten_signals:
        suggestions.append(
            {
                "param": "etf_max_cr10_pct",
                "current": cur_cfg.etf_max_cr10_pct,
                "proposed": round(max(45.0, cur_cfg.etf_max_cr10_pct - 5.0), 1),
                "action": "TIGHTEN",
                "reason": "复盘发现 ETF AI 绿灯样本事后风险兑现，建议收紧前十大持仓占比警戒线",
            }
        )
    if "PM_ETF" in tighten_signals:
        suggestions.append(
            {
                "param": "pm_max_premium_pct",
                "current": cur_cfg.pm_max_premium_pct,
                "proposed": round(max(0.5, cur_cfg.pm_max_premium_pct - 0.2), 2),
                "action": "TIGHTEN",
                "reason": "复盘发现贵金属 ETF 存在漏报，建议收紧溢价警戒线",
            }
        )
    if allow_relax:
        if "PM_ETF" in relax_signals:
            next_pm_z = min(3.5, round(min(cur_cfg.pm_zscore_extreme + 0.25, cur_cfg.pm_zscore_extreme * 1.10), 2))
            if next_pm_z > cur_cfg.pm_zscore_extreme:
                suggestions.append(
                    {
                        "param": "pm_zscore_extreme",
                        "current": cur_cfg.pm_zscore_extreme,
                        "proposed": next_pm_z,
                        "action": "RELAX",
                        "reason": "部分贵金属警戒被创始人放行后走势平稳，可适度放宽均线偏离 Z-Score",
                    }
                )
        if "STOCK" in relax_signals and "STOCK" not in tighten_signals:
            next_debt = min(0.85, round(min(cur_cfg.stock_debt_to_assets_max + 0.05, cur_cfg.stock_debt_to_assets_max * 1.10), 2))
            if next_debt > cur_cfg.stock_debt_to_assets_max:
                suggestions.append(
                    {
                        "param": "stock_debt_to_assets_max",
                        "current": cur_cfg.stock_debt_to_assets_max,
                        "proposed": next_debt,
                        "action": "RELAX",
                        "reason": "部分个股红灯经创始人复核放行后保持稳健，可适度放宽负债率警戒容忍度",
                    }
                )
        if "ETF" in relax_signals and "ETF" not in tighten_signals:
            next_cr10 = min(75.0, round(min(cur_cfg.etf_max_cr10_pct + 5.0, cur_cfg.etf_max_cr10_pct * 1.10), 1))
            if next_cr10 > cur_cfg.etf_max_cr10_pct:
                suggestions.append(
                    {
                        "param": "etf_max_cr10_pct",
                        "current": cur_cfg.etf_max_cr10_pct,
                        "proposed": next_cr10,
                        "action": "RELAX",
                        "reason": "部分 ETF 红灯经创始人复核放行后未见剧烈回撤，可适度放宽 CR10 集中度上限",
                    }
                )

    for ls in new_lessons:
        db.add(ls)

    bt = WeeklyBacktest(
        run_date=eff_date,
        matured_count=len(matured_details),
        pending_count=pending_count,
        ai_red_hit_rate=(round(ai_red_hits / ai_red_total, 4) if ai_red_total > 0 else None),
        ai_green_miss_rate=(round(ai_green_misses / ai_green_total, 4) if ai_green_total > 0 else None),
        yellow_realized_rate=(round(yellow_realized_hits / yellow_total, 4) if yellow_total > 0 else None),
        human_override_win_rate=(round(override_wins / override_total, 4) if override_total > 0 else None),
        override_stats_by_reason=override_reason_buckets,
        details=matured_details + preliminary_details,
        calibration_suggestions=suggestions,
    )
    db.add(bt)
    db.commit()
    db.refresh(bt)
    return bt


def apply_calibration_suggestions(db: Session, backtest_id: int) -> RuleThresholdsConfig:
    """Apply suggested threshold updates from a WeeklyBacktest upon founder confirmation."""
    bt = db.query(WeeklyBacktest).filter_by(id=backtest_id).first()
    if bt is None:
        raise LookupError(f"找不到复盘记录: {backtest_id}")

    cfg_row = db.query(RuleConfig).filter_by(config_key="thresholds").first()
    cur_cfg = RuleThresholdsConfig(**cfg_row.config_value) if cfg_row and cfg_row.config_value else RuleThresholdsConfig()
    data = cur_cfg.model_dump()

    for sug in (bt.calibration_suggestions or []):
        param = sug.get("param")
        if param in data and "proposed" in sug:
            data[param] = sug["proposed"]

    updated = RuleThresholdsConfig(**data)
    if cfg_row is None:
        db.add(RuleConfig(config_key="thresholds", config_value=updated.model_dump()))
    else:
        cfg_row.config_value = updated.model_dump()
    bt.applied = True
    db.commit()
    return updated
