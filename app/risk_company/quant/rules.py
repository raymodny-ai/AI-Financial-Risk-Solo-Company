"""Deterministic 3-asset veto & alert rule engine ([ALLOCATION] vs [SWING])."""
from typing import List, Optional

from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    MarketDataBundle,
)
from app.risk_company.quant.schemas import (
    QuantSnapshot,
    RuleEvaluationResult,
    RuleThresholdsConfig,
    RuleTrigger,
)


def evaluate_rules(
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    horizon: HorizonTag,
    config: Optional[RuleThresholdsConfig] = None,
) -> RuleEvaluationResult:
    """Evaluate hard red vetoes and yellow alerts against QuantSnapshot and metadata."""
    cfg = config or RuleThresholdsConfig()
    meta = bundle.metadata
    red_vetoes: List[RuleTrigger] = []
    yellow_alerts: List[RuleTrigger] = []

    if snapshot.sample_days == 0 or snapshot.latest_close is None:
        red_vetoes.append(
            RuleTrigger(
                rule_id="R-GEN-NO-DATA",
                severity="RED_VETO",
                message=f"标的 {bundle.symbol} 缺少有效日线行情数据 (0条有效K线)，禁止评估放行",
                evidence_refs=[],
            )
        )
        return RuleEvaluationResult(
            symbol=bundle.symbol,
            horizon=horizon,
            forced_high_red=True,
            radar_status="HIGH_RED",
            red_vetoes=red_vetoes,
            yellow_alerts=[],
            effective_thresholds=cfg.model_dump(),
        )

    is_leveraged_or_inverse = abs(meta.leverage_multiple) > 1.05 or meta.is_inverse or (meta.structure_type or "").upper() == "LEVERAGED"

    if bundle.asset_class == AssetClass.PM_ETF:
        if horizon == HorizonTag.ALLOCATION and is_leveraged_or_inverse:
            red_vetoes.append(
                RuleTrigger(
                    rule_id="R-PM-LEV-ALLOC",
                    severity="RED_VETO",
                    message=f"杠杆/反向贵金属 ETF ({meta.symbol}) 禁止按[配置]持有，防长期波动率损耗",
                    evidence_refs=["Q-GEN-VOL20"],
                )
            )
        prem = snapshot.get_value("Q-PM-PREM")
        if prem is not None and prem > cfg.pm_max_premium_pct:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-PREM",
                    severity="YELLOW_ALERT",
                    message=f"收盘溢价率 {prem:.2f}% 超过警戒线 {cfg.pm_max_premium_pct:.2f}%",
                    evidence_refs=["Q-PM-PREM"],
                )
            )
        vol_ratio = snapshot.get_value("Q-PM-VOL-RATIO-GLD")
        if vol_ratio is not None and vol_ratio > cfg.pm_silver_vol_ratio_max:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-VOL-RATIO",
                    severity="YELLOW_ALERT",
                    message=f"20日波动率为黄金 ETF (GLD) 的 {vol_ratio:.2f} 倍 (> {cfg.pm_silver_vol_ratio_max:.2f} 倍警戒线)",
                    evidence_refs=["Q-PM-VOL-RATIO-GLD"],
                )
            )
        tips_d = snapshot.get_value("Q-PM-TIPS-DELTA60")
        dxy_d = snapshot.get_value("Q-PM-DXY-DELTA60")
        if tips_d is not None and dxy_d is not None and tips_d > 0.15 and dxy_d > 1.0:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-MACRO-HEADWIND",
                    severity="YELLOW_ALERT",
                    message="60日美债实际利率(DFII10)持续上行且美元指数(DXY)走强，宏观逆风警戒",
                    evidence_refs=["Q-PM-TIPS-DELTA60", "Q-PM-DXY-DELTA60"],
                )
            )
        z60 = snapshot.get_value("Q-GEN-Z60")
        cot = snapshot.get_value("Q-PM-COT-PCTILE")
        if (z60 is not None and z60 > cfg.pm_zscore_extreme) or (cot is not None and cot > cfg.pm_cot_extreme_pctile):
            refs = ["Q-GEN-Z60"] + (["Q-PM-COT-PCTILE"] if cot is not None else [])
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-CROWDING",
                    severity="YELLOW_ALERT",
                    message="多头情绪/持仓拥挤或价格显著偏离 60 日均线，谨防透支回吐",
                    evidence_refs=refs,
                )
            )
        roll_cost = snapshot.get_value("Q-PM-ROLL-COST")
        if (meta.structure_type or "").upper() == "FUTURES" and roll_cost is not None and roll_cost > 3.0:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-FUT-ROLL",
                    severity="YELLOW_ALERT",
                    message=f"期货型贵金属 ETF 展期年化损耗达 {roll_cost:.2f}%",
                    evidence_refs=["Q-PM-ROLL-COST"],
                )
            )
        gsr_z = snapshot.get_value("Q-PM-GSR-Z60")
        if gsr_z is not None and abs(gsr_z) >= 2.0:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-GSR-EXTREME",
                    severity="YELLOW_ALERT",
                    message=f"金银比 (GLD/SLV) 60日偏离 Z-Score={gsr_z:.2f} 处于极端区间，警惕均值回归与金银轮动风险",
                    evidence_refs=["Q-PM-GSR", "Q-PM-GSR-Z60"],
                )
            )
        ma20_dev = snapshot.get_value("Q-TECH-MA20-DEV")
        vol_spike = snapshot.get_value("Q-PM-VOL-SPIKE")
        if (ma20_dev is not None and ma20_dev >= 8.0) or (vol_spike is not None and vol_spike >= 1.8):
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-PULSE-OVERHEAT",
                    severity="YELLOW_ALERT",
                    message=f"贵金属短期脉冲过热（20日乖离={ma20_dev}% · 5D/60D波动突增={vol_spike}x），严防避险情绪退潮后急跌",
                    evidence_refs=["Q-TECH-MA20-DEV", "Q-PM-VOL-SPIKE"],
                )
            )
        tips_lvl = snapshot.get_value("Q-PM-TIPS-LEVEL")
        if tips_lvl is not None and tips_lvl >= 2.5:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-TIPS-HIGH-ZONE",
                    severity="YELLOW_ALERT",
                    message=f"10Y TIPS 实际利率达 {tips_lvl:.2f}%（≥2.50% 重锚高压区），无息资产机会成本显著承压",
                    evidence_refs=["Q-PM-TIPS-LEVEL"],
                )
            )
        vix_corr = snapshot.get_value("Q-PM-VIX-CORR60")
        haven_brk = snapshot.get_value("Q-PM-HAVEN-BREAKDOWN")
        if vix_corr is not None and vix_corr <= -0.15 and haven_brk == 1.0:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-PM-HAVEN-VIX-INV",
                    severity="YELLOW_ALERT",
                    message=f"紧缩/强平导致贵金属避险失效（对VIX相关={vix_corr:.2f} 且对SPY>0.4），勿单押黄金对冲股市尾险",
                    evidence_refs=["Q-PM-VIX-CORR60", "Q-PM-HAVEN-BREAKDOWN"],
                )
            )
        if horizon == HorizonTag.SWING:
            macro_days = snapshot.get_value("Q-PM-MACRO-DAYS")
            if macro_days is not None and macro_days <= cfg.pm_swing_macro_days:
                red_vetoes.append(
                    RuleTrigger(
                        rule_id="R-PM-SWING-MACRO-WIN",
                        severity="RED_VETO",
                        message=f"[波段] 未来 {int(macro_days)} 个交易日存在高冲击宏观窗口 (CPI/非农/FOMC)，严防跳空",
                        evidence_refs=["Q-PM-MACRO-DAYS"],
                    )
                )
            prem_z = snapshot.get_value("Q-ETF-PREM-Z")
            if prem_z is not None and abs(prem_z) > cfg.pm_swing_prem_mad_mult:
                yellow_alerts.append(
                    RuleTrigger(
                        rule_id="R-PM-SWING-PREM-Z",
                        severity="YELLOW_ALERT",
                        message=f"收盘折溢价偏离 20 日中位数 {prem_z:.2f} 倍 MAD",
                        evidence_refs=["Q-ETF-PREM-Z"],
                    )
                )

    elif bundle.asset_class == AssetClass.STOCK:
        if meta.audit_issue:
            red_vetoes.append(RuleTrigger(rule_id="R-STK-AUDIT", severity="RED_VETO", message="存在非标准审计意见或持续经营疑虑", evidence_refs=["Q-GEN-MDD"]))
        if meta.sec_probe_or_restatement:
            red_vetoes.append(RuleTrigger(rule_id="R-STK-SEC", severity="RED_VETO", message="存在 SEC 调查或财务重述风险", evidence_refs=["Q-GEN-MDD"]))
        if meta.late_filing:
            red_vetoes.append(RuleTrigger(rule_id="R-STK-LATE", severity="RED_VETO", message="存在迟交 10-K/10-Q 定期报告记录 (NT 10-K)", evidence_refs=["Q-GEN-MDD"]))
        if meta.fcf_negative_2y and meta.debt_to_assets is not None and meta.debt_to_assets >= cfg.stock_debt_to_assets_max:
            red_vetoes.append(
                RuleTrigger(
                    rule_id="R-STK-FCF-DEBT",
                    severity="RED_VETO",
                    message=f"连续两年自由现金流为负且资产负债率高达 {meta.debt_to_assets:.2f}",
                    evidence_refs=["Q-STK-DEBT-ASSETS"],
                )
            )
        if meta.insider_net_sell_usd is not None and meta.insider_net_sell_usd >= cfg.stock_insider_sell_usd_max:
            red_vetoes.append(
                RuleTrigger(
                    rule_id="R-STK-INSIDER",
                    severity="RED_VETO",
                    message=f"内部人 (Form 4) 净卖出达 ${meta.insider_net_sell_usd:,.0f}",
                    evidence_refs=["Q-STK-INSIDER-SELL"],
                )
            )
        mdd = snapshot.get_value("Q-GEN-MDD")
        es95 = snapshot.get_value("Q-GEN-ES95")
        if (mdd is not None and mdd > 45.0) or (es95 is not None and es95 > 5.0):
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-STK-TAIL",
                    severity="YELLOW_ALERT",
                    message=f"历史最大回撤 ({mdd}%) 或尾部预期亏损 ES ({es95}%) 处于高位",
                    evidence_refs=["Q-GEN-MDD", "Q-GEN-ES95"],
                )
            )
        if horizon == HorizonTag.SWING:
            earn_days = snapshot.get_value("Q-STK-EARN-DAYS")
            if earn_days is not None and earn_days <= cfg.stock_swing_earnings_days:
                red_vetoes.append(
                    RuleTrigger(
                        rule_id="R-STK-SWING-EARN",
                        severity="RED_VETO",
                        message=f"[波段] 未来 {int(earn_days)} 个交易日内即将发布财报，存在财报跳空黑天鹅风险",
                        evidence_refs=["Q-STK-EARN-DAYS"],
                    )
                )
            adv20 = snapshot.get_value("Q-GEN-ADV20")
            if adv20 is not None and adv20 < cfg.stock_swing_min_adv20_usd:
                yellow_alerts.append(
                    RuleTrigger(
                        rule_id="R-STK-SWING-LIQ",
                        severity="YELLOW_ALERT",
                        message=f"20日均成交额 ${adv20:,.0f} 低于波段流动性下限 ${cfg.stock_swing_min_adv20_usd:,.0f}",
                        evidence_refs=["Q-GEN-ADV20"],
                    )
                )

    elif bundle.asset_class == AssetClass.ETF:
        if horizon == HorizonTag.ALLOCATION and is_leveraged_or_inverse:
            red_vetoes.append(
                RuleTrigger(
                    rule_id="R-ETF-LEV-ALLOC",
                    severity="RED_VETO",
                    message=f"杠杆/反向 ETF ({meta.symbol}) 禁止按[配置]放行",
                    evidence_refs=["Q-GEN-VOL20"],
                )
            )
        prem = snapshot.get_value("Q-ETF-PREM")
        if prem is not None and prem > cfg.etf_max_premium_pct:
            red_vetoes.append(
                RuleTrigger(
                    rule_id="R-ETF-PREM-VETO",
                    severity="RED_VETO",
                    message=f"场内收盘溢价率 {prem:.2f}% 超过上限 {cfg.etf_max_premium_pct:.2f}%，严防追高接盘",
                    evidence_refs=["Q-ETF-PREM"],
                )
            )
        adv20 = snapshot.get_value("Q-GEN-ADV20")
        if adv20 is not None and adv20 < cfg.etf_min_adv20_usd:
            red_vetoes.append(
                RuleTrigger(
                    rule_id="R-ETF-ADV-VETO",
                    severity="RED_VETO",
                    message=f"20日均成交额 ${adv20:,.0f} 低于流动性否决下限 ${cfg.etf_min_adv20_usd:,.0f}",
                    evidence_refs=["Q-GEN-ADV20"],
                )
            )
        cr10 = snapshot.get_value("Q-ETF-CR10")
        if cr10 is not None and cr10 > cfg.etf_max_cr10_pct:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-ETF-CR10",
                    severity="YELLOW_ALERT",
                    message=f"前十大持仓集中度达 {cr10:.1f}% (> {cfg.etf_max_cr10_pct:.0f}%)，存在伪分散风险",
                    evidence_refs=["Q-ETF-CR10"],
                )
            )
        te = snapshot.get_value("Q-ETF-TE")
        if te is not None and te > cfg.etf_max_tracking_error_pct:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-ETF-TE",
                    severity="YELLOW_ALERT",
                    message=f"年化跟踪误差 {te:.2f}% 超过警戒线 {cfg.etf_max_tracking_error_pct:.2f}%",
                    evidence_refs=["Q-ETF-TE"],
                )
            )
        ov = snapshot.get_value("Q-ETF-OVERLAP")
        if ov is not None and ov > cfg.etf_max_overlap_pct:
            yellow_alerts.append(
                RuleTrigger(
                    rule_id="R-ETF-OVERLAP",
                    severity="YELLOW_ALERT",
                    message=f"与观察池现有 ETF 持仓重叠度达 {ov:.1f}%",
                    evidence_refs=["Q-ETF-OVERLAP"],
                )
            )
        if horizon == HorizonTag.SWING:
            earn_w = snapshot.get_value("Q-ETF-EARN-5D-WEIGHT")
            if earn_w is not None and earn_w >= cfg.etf_swing_constituent_earn_weight * 100.0:
                red_vetoes.append(
                    RuleTrigger(
                        rule_id="R-ETF-SWING-EARN-CLUSTER",
                        severity="RED_VETO",
                        message=f"[波段] 近 5 日成分股财报集中度达 {earn_w:.1f}%，放大成分跳空风险",
                        evidence_refs=["Q-ETF-EARN-5D-WEIGHT"],
                    )
                )
            prem_med20 = snapshot.get_value("Q-ETF-PREM-MED20")
            spread = snapshot.get_value("Q-GEN-SPREAD")
            spread_med20 = snapshot.get_value("Q-GEN-SPREAD-MED20")
            if (
                prem is not None and prem_med20 is not None and prem_med20 > 0 and abs(prem) >= 2.0 * abs(prem_med20)
                and spread is not None and spread_med20 is not None and spread_med20 > 0 and spread >= 2.0 * spread_med20
            ):
                yellow_alerts.append(
                    RuleTrigger(
                        rule_id="R-ETF-SWING-LIQ-MISMATCH",
                        severity="YELLOW_ALERT",
                        message="[波段] 收盘折溢价与买卖价差较20日中位数同步翻倍，提示双层流动性错配",
                        evidence_refs=["Q-ETF-PREM", "Q-GEN-SPREAD"],
                    )
                )

    port_max_corr = snapshot.get_value("Q-PORT-MAX-CORR")
    if port_max_corr is not None and port_max_corr >= 0.80:
        corr_sym = snapshot.most_correlated_symbol or "已持仓标的"
        yellow_alerts.append(
            RuleTrigger(
                rule_id="PORTFOLIO_CONCENTRATION_RISK",
                severity="YELLOW_ALERT",
                message=f"与现有持仓 {corr_sym} 60日收益相关性达 {port_max_corr:.2f} (≥0.80)，存在组合集中度风险",
                evidence_refs=["Q-PORT-MAX-CORR", "Q-PORT-SAME-CLASS-CNT"],
            )
        )

    # v5.0 Multi-Resonance 8524 Soft Yellow Alerts (never trigger forced_high_red hard veto)
    res_score = snapshot.get_value("Q-RES-SCORE")
    if res_score is not None and res_score >= 3.0:
        yellow_alerts.append(
            RuleTrigger(
                rule_id="R-RES-HIGH",
                severity="YELLOW_ALERT",
                message=f"8524 多源共振总分升至 {res_score:.2f}/5.0 (≥3.0)，系统性波动共振风险抬升",
                evidence_refs=["Q-RES-SCORE", "Q-RES-PCT"],
            )
        )
    gex_cal = snapshot.get_value("Q-GEX-CAL")
    if gex_cal is not None and gex_cal < 0:
        gex_note = (snapshot.metrics.get("Q-GEX-CAL").note if snapshot.metrics.get("Q-GEX-CAL") else "")
        yellow_alerts.append(
            RuleTrigger(
                rule_id="R-GEX-NEG-WALL",
                severity="YELLOW_ALERT",
                message=f"做市商处于负 Gamma 区间 (GEX={gex_cal:,.0f})，波动易被对冲盘放大" + (f"：{gex_note}" if gex_note else ""),
                evidence_refs=["Q-GEX-CAL", "Q-GEX-PUT-WALL"],
            )
        )
    vix_bwd = snapshot.get_value("Q-VIX-BACKWARDATION")
    if vix_bwd is not None and vix_bwd >= 1.0:
        yellow_alerts.append(
            RuleTrigger(
                rule_id="R-VIX-BACKWARDATION",
                severity="YELLOW_ALERT",
                message="8524 监测到 VIX 期限结构倒挂 (BACKWARDATION)，短期恐慌溢价显著升温",
                evidence_refs=["Q-VIX-SPOT", "Q-VIX-BACKWARDATION"],
            )
        )

    forced_high_red = len(red_vetoes) > 0
    if forced_high_red:
        radar_status = "HIGH_RED"
    elif len(yellow_alerts) > 0:
        radar_status = "MEDIUM_YELLOW"
    else:
        radar_status = "LOW_GREEN"

    return RuleEvaluationResult(
        symbol=bundle.symbol,
        horizon=horizon,
        forced_high_red=forced_high_red,
        radar_status=radar_status,
        red_vetoes=red_vetoes,
        yellow_alerts=yellow_alerts,
        effective_thresholds=cfg.model_dump(),
    )
