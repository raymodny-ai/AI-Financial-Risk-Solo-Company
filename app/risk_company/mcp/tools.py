"""23 deterministic MCP tools exposing the Solo AI Risk Desk v7.0 kernel to Qoder CN & MCP clients."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy.orm import Session

from app.core.config import settings
from app.risk_company.agents.registry import (
    LEGACY_SEAT_ALIASES,
    SEAT_REGISTRY,
    load_extensions_config,
)
from app.risk_company.agents.risk_compliance import verify_provenance
from app.risk_company.agents.schemas import ClaimRef
from app.risk_company.agents.secretary import build_executive_briefing
from app.risk_company.data_providers.adapters.capital_market_news import CapitalMarketNewsAdapter
from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
from app.risk_company.data_providers.adapters.google_trends import GoogleTrendsFinanceAdapter
from app.risk_company.data_providers.adapters.intraday_sentinel import IntradaySentinelAdapter
from app.risk_company.data_providers.adapters.mirofish import MIROFISH_ADAPTER
from app.risk_company.data_providers.adapters.multi_resonance import MULTI_RESONANCE_ADAPTER
from app.risk_company.data_providers.adapters.nq_gamma_brief import NqGammaBriefAdapter
from app.risk_company.data_providers.adapters.pm_intel_feeds import PmIntelFeedsAdapter
from app.risk_company.data_providers.adapters.us_macro_calendar import UsMacroCalendarAdapter
from app.risk_company.data_providers.adapters.worldmonitor import WORLDMONITOR_ADAPTER
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag, validate_safe_symbol
from app.risk_company.export_markdown import export_risk_card_markdown
from app.risk_company.models import PostMortemLesson, ReviewAudit, RiskCard, WatchlistItem, WorkflowRun
from app.risk_company.notifications.dispatcher import dispatch_event_notification
from app.risk_company.orchestrator.repository import load_active_rule_config, submit_human_decision
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.skills.tools.builtins import PmRegimeArgs, PmRegimeDiagnosticsTool

logger = logging.getLogger(__name__)


TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "risk_get_briefing",
        "description": "获取首席执行秘书分时段简报：支持 edition='pre_market'（08:45 ET 开盘前：隔夜5源新闻/热搜/SOFR与宏观日历/亚盘SGE溢价/待批门禁）、edition='post_close'（18:15 ET 收盘后：雷达红黄灯/CBOE Gamma/NQ 0DTE/贵金属全栈底数与新视角/待审卡）或 edition='all'（全量总览+完整投送时刻表）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edition": {
                    "type": "string",
                    "enum": ["all", "pre_market", "post_close"],
                    "default": "all",
                    "description": "简报版本：pre_market（开盘前晨报）/ post_close（收盘后复盘简报）/ all（全量总览）",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "risk_manage_watchlist",
        "description": "查询或维护监控池标的（list / add / remove / update），支持标记已持仓(is_holding)与目标仓位。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove", "update"], "default": "list"},
                "symbol": {"type": "string", "description": "标的代码（如 AAPL、GLD、SPY）"},
                "asset_class": {"type": "string", "enum": ["STOCK", "ETF", "PM_ETF"], "default": "STOCK"},
                "horizon_tag": {"type": "string", "enum": ["ALLOCATION", "SWING"], "default": "ALLOCATION"},
                "display_name": {"type": "string", "default": ""},
                "is_holding": {"type": "boolean"},
                "target_weight": {"type": "number"},
                "enabled": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "risk_fetch_market_data",
        "description": "联网拉取并缓存指定标的的最新日线行情数据（Yahoo v8 + Stooq 自动降级）到本地 feeds/bars/。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "标的代码"},
                "asset_class": {"type": "string", "enum": ["STOCK", "ETF", "PM_ETF"], "default": "STOCK"},
                "force": {"type": "boolean", "default": False, "description": "是否强制忽略新鲜度缓存重新拉取"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "risk_compute_quant",
        "description": "运行第1部门确定性量化计算与硬红线/黄灯规则引擎（零LLM），返回全部指标 ID、精准数值与风控初筛结果。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "标的代码"},
                "asset_class": {"type": "string", "enum": ["STOCK", "ETF", "PM_ETF"], "default": "STOCK"},
                "horizon_tag": {"type": "string", "enum": ["ALLOCATION", "SWING"], "default": "ALLOCATION"},
                "as_of_date": {"type": "string", "description": "可选基准日 YYYY-MM-DD"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "risk_get_8524_slice",
        "description": "按专家职责切分拉取 8524 多源共振微结构实时切片（严禁向无关视角倾倒无关噪音）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["microstructure", "options_gex", "darkpool", "macro", "pm_haven", "all"],
                    "default": "all",
                    "description": "按角色范围过滤切片：microstructure(微结构择时官专用:GEX+VIX+暗盘DIX)/options_gex(期权墙+VIX)/darkpool(暗盘DIX)/macro(宏观+Crypto+共振)/pm_haven(跨资产+避险)/all",
                },
                "symbol": {"type": "string", "description": "可选标的代码（如 SPY/QQQ/GLD），当 scope 为 microstructure / options_gex / all 时附带该标的 GEX 墙"},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["scope"],
        },
    },
    {
        "name": "risk_pm_regime_diagnostics",
        "description": "运行贵金属 ETF 确定性 Regime 诊断（实际利率/去美元化/脉冲过热/金银比 Z-Score 与底层实物或杠杆结构风险）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "贵金属 ETF 代码（如 GLD、SLV、UGL）"},
                "as_of_date": {"type": "string", "description": "可选基准日 YYYY-MM-DD"},
                "include_structure_check": {"type": "boolean", "default": True},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "risk_get_lessons",
        "description": "检索第5部门历史误判经验记忆库（PostMortemLesson），为当前分析注入反盲区警示。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_class": {"type": "string", "enum": ["STOCK", "ETF", "PM_ETF"]},
                "horizon_tag": {"type": "string", "enum": ["ALLOCATION", "SWING"]},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
            },
        },
    },
    {
        "name": "risk_run_light_radar",
        "description": "对监控池（或指定标的列表）执行零 LLM 轻雷达扫描，刷新各标的红黄绿灯状态与数据新鲜度。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbols": {"type": "array", "items": {"type": "string"}, "description": "可选标的列表；为空则扫描全部已启用标的"},
                "as_of_date": {"type": "string", "description": "可选基准日 YYYY-MM-DD"},
            },
        },
    },
    {
        "name": "risk_verify_provenance",
        "description": "确定性数字溯源质检器：校验分析报告的每条核心陈述(claims)引用的指标 ID 与数值是否严格匹配真实量化快照，拦截 AI 幻觉数字。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "asset_class": {"type": "string", "enum": ["STOCK", "ETF", "PM_ETF"], "default": "STOCK"},
                "horizon_tag": {"type": "string", "enum": ["ALLOCATION", "SWING"], "default": "ALLOCATION"},
                "as_of_date": {"type": "string"},
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "evidence_refs": {"type": "array", "items": {"type": "string"}},
                            "cited_values": {"type": "object", "additionalProperties": {"type": "number"}},
                        },
                        "required": ["text", "evidence_refs"],
                    },
                },
                "tool_evidence": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["symbol", "claims"],
        },
    },
    {
        "name": "risk_save_card",
        "description": "将通过溯源质检的体检报告正式写入 SQLite 待审池（Web UI 实时可见），并自动导出 Obsidian 兼容 Markdown 体检卡。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "asset_class": {"type": "string", "enum": ["STOCK", "ETF", "PM_ETF"], "default": "STOCK"},
                "horizon_tag": {"type": "string", "enum": ["ALLOCATION", "SWING"], "default": "ALLOCATION"},
                "as_of_date": {"type": "string"},
                "ai_rating": {"type": "string", "enum": ["LOW_GREEN", "MEDIUM_YELLOW", "HIGH_RED"]},
                "executive_summary": {"type": "string"},
                "claims": {"type": "array", "items": {"type": "object"}},
                "specialist_notes": {"type": "array", "items": {"type": "object"}},
                "debate_summary": {"type": "string"},
                "perspectives": {"type": "array", "items": {"type": "object"}},
                "tool_evidence": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["symbol", "ai_rating", "executive_summary", "claims"],
        },
    },
    {
        "name": "risk_submit_decision",
        "description": "（仅限创始人明确口头/文字指令后调用）签发体检卡终审结论（APPROVE/WATCH/REJECT），写入不可篡改 SHA-256 审计链并更新 Markdown 档案。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["APPROVE", "WATCH", "REJECT"]},
                "notes": {"type": "string", "default": ""},
                "override_reason_code": {
                    "type": "string",
                    "enum": ["QUANT_NOISE", "EVENT_PRICED_IN", "SCALING_IN", "MACRO_HEDGE", "OTHER"],
                },
                "invalidation_plan": {"type": "string"},
                "position_size_pct": {"type": "number"},
            },
            "required": ["card_id", "decision"],
        },
    },
    {
        "name": "risk_push_notification",
        "description": "通过企业微信/钉钉/飞书通道向创始人推送 Markdown 风控简报或紧急预警。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "markdown_body": {"type": "string"},
            },
            "required": ["title", "markdown_body"],
        },
    },
    {
        "name": "risk_list_roster",
        "description": "查询 v7.0 公司第 2 部门 6 大专家编制（3 垂直资产岗 + 3 横向职能岗）、当前启用状态、职责说明及旧 seat_id 兼容映射。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "risk_get_worldmonitor_brief",
        "description": "（仅限宏观地缘官与贵金属官调用）获取本地 WorldMonitor (:3010) 咽喉航运、战区态势、大宗期货与实时告警聚合摘要（带 5 分钟缓存与离线降级）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "focus": {
                    "type": "string",
                    "enum": ["geopolitics", "commodities", "macro", "all"],
                    "default": "all",
                    "description": "情报切片焦点：geopolitics(航运/战区/告警) / commodities(大宗期货+航运) / macro(全球简报+航运+告警) / all",
                },
                "force": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "risk_mirofish_submit_sim",
        "description": "（仅限舆情催化与群体推演官在重大黑天鹅/政策/地缘事件且经创始人确认后调用）非阻塞提交 MiroFish (:5001) 多智能体沙盘推演；离线时自动降级落盘标准种子包(Tier 1)。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "目标标的代码（如 GLD、NVDA、SPY）"},
                "event_title": {"type": "string", "description": "重大事件标题"},
                "seed_markdown": {"type": "string", "description": "结构化推演种子材料（事件事实、各方利益方、多空假设、量化阈值）"},
                "simulation_requirement": {"type": "string", "default": "", "description": "可选推演目标描述"},
                "horizon_days": {"type": "integer", "default": 14, "minimum": 1, "maximum": 90},
                "auto_build_graph": {"type": "boolean", "default": True, "description": "生成本体后是否自动异步触发知识图谱构建"},
            },
            "required": ["symbol", "event_title", "seed_markdown"],
        },
    },
    {
        "name": "risk_mirofish_poll_report",
        "description": "非阻塞查询 MiroFish 异步建图任务、沙盘推演进度、生成报告，或向 Report Agent 发起定向情景问答。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "图谱构建 task_id"},
                "project_id": {"type": "string", "description": "MiroFish project_id"},
                "simulation_id": {"type": "string", "description": "沙盘 simulation_id"},
                "report_id": {"type": "string", "description": "报告 report_id"},
                "question": {"type": "string", "description": "当提供 simulation_id 时，可向 Report Agent 追问具体二阶推演情景"},
            },
        },
    },
    {
        "name": "risk_sync_pm_intel_feeds",
        "description": "一键同步贵金属全栈情报数据源：真金银比(GC=F/SI=F)、布伦特/铜、高负相关外汇直盘(USDZAR/USDCHF/AUDUSD/USDJPY/USDCNY)、第二梯队跨资产(CPER/PPLT/PALL/EEM/EFA/TLT/TIP/BND/BTC)、CFTC官方黄金白银COT净多头、上金所Au99.99与沪深300及季度央行购金/AISC基线。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_yahoo": {"type": "boolean", "default": True},
                "include_cftc": {"type": "boolean", "default": True},
                "include_sge": {"type": "boolean", "default": True},
                "range_str": {"type": "string", "default": "2y", "description": "Yahoo 历史窗口，默认 2y"},
                "cb_ytd_tonnes": {"type": "number", "description": "可选更新：全球央行累计净购金吨数"},
                "cb_latest_quarter_tonnes": {"type": "number", "description": "可选更新：全球央行最新单季净购金吨数"},
                "aisc_usd_oz": {"type": "number", "description": "可选更新：全球金矿全维持成本基准 AISC ($/oz)"},
                "as_of_quarter": {"type": "string", "description": "可选更新：季报口径标签（如 2026Q4）"},
            },
        },
    },
    {
        "name": "risk_get_google_trends_finance",
        "description": "（专供首席执行秘书早报与第 2 部门舆情催化官调用）获取全球 11 大金融市场 Google Trends 英文财经热搜雷达（纯 httpx 零浏览器、自动联动观察池标的），支持按关键词/代码过滤或强制即时刷新。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "", "description": "可选过滤关键词或标的代码（如 NVDA、gold、oil、fed）"},
                "refresh": {"type": "boolean", "default": False, "description": "是否强制联网重新抓取最新 Google Trends RSS"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30},
            },
        },
    },
    {
        "name": "risk_get_daily_macro_brief",
        "description": "（按角色切片隔离）获取美股盘后跨资产、美元货币市场流动性(SOFR-IORB/美联储准备金/TGA/HY OAS)、3 条 CBOE 延迟期权链做市商 Gamma(_NDX/QQQ/GLD 含真实黄金 Gamma 翻转位与墙位)、以及未来 10 交易日美国宏观与财政部 TreasuryDirect 拍卖交割日历。已剥离 15MB 原始期权链与冗余曲线，安全防上下文爆炸。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["all", "liquidity", "gamma", "calendar"],
                    "default": "all",
                    "description": "角色切片：liquidity(宏观/贵金属岗用 SOFR-IORB/准备金/HY OAS)、gamma(微结构/贵金属岗用 NDX/QQQ/GLD 期权墙与翻转位)、calendar(宏观/秘书用未来10日宏观+财政部拍卖日历)、all(全量紧凑版)",
                },
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否立即联网重跑确定性拉取与计算（CBOE+39条FRED+TreasuryDirect，耗时约10-25秒，同时自动镜像刷新 user_feeds/reference/ 下的 FRED 序列）",
                },
            },
        },
    },
    {
        "name": "risk_get_capital_market_news",
        "description": "（5 源 24 小时资本市场新闻雷达 + 动态日期 A4 PDF 归档）纯 httpx 聚合第一梯队英文源（Kitco News、InvestingLive、FXStreet/TradingEconomics）与第二梯队中文快讯（fx678、新浪财经 7×24），按 XAU/XAG/GDX/DXY/SPX/NDX/UST10Y/TIPS/BTC/OIL/FED 过滤，零方向判断纯事实汇总。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset": {
                    "type": "string",
                    "default": "",
                    "description": "可选按影响资产代码过滤（如 XAU、XAG、GDX、DXY、SPX、NDX、UST10Y、TIPS、BTC、OIL、FED）",
                },
                "tier": {
                    "type": "string",
                    "enum": ["all", "EN_TIER1", "CN_TIER2"],
                    "default": "all",
                    "description": "可选按语种梯队过滤（EN_TIER1 英文原文 / CN_TIER2 中文快讯 / all 全部）",
                },
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否立即重新联网抓取 5 源并重生成当日 JSON + Markdown + A4 PDF",
                },
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 30},
            },
        },
    },
    {
        "name": "risk_get_nq_gamma_brief",
        "description": "（专供微结构择时官与首席执行秘书）获取 niubitrader.com NQ 0DTE 盘中 30 秒高频 Gamma / Vanna / Charm / ZGL（离价≤300点可靠帧）与 net==Σ剖面 自检结果。注意：本口径与 daily-market-brief 的 CBOE 延迟期权链完全独立，严禁混用；『净』归属未声明，仅读作该侧净多/净空 gamma。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否立即联网拉取 api.niubitrader.com 全节 ~7-10MB session-history 重算并落盘 .md/.json",
                },
                "include_markdown": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否附带完整中文数据骨架 Markdown 原文（默认 false 仅返回紧凑指标与 15 行摘要）",
                },
            },
        },
    },
    {
        "name": "risk_get_intraday_sentinel",
        "description": "（0.5 号位 · 盘中异动哨兵，20 分钟 RTH 静默巡逻）查询或即时触发一次美股盘中巡逻：Yahoo 5m 实时行情脉冲（全观察池+SPY/QQQ/GLD/SLV/VIX/DXY/原油/金银）、niubitrader NQ 0DTE 盘中 Gamma 翻转、以及新浪7×24/fx678/InvestingLive/Kitco/WorldMonitor 去重突发快讯与 P1/P2 告警。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否立即联网执行一次完整盘中巡逻（耗时约 3–6 秒）",
                },
                "severity": {
                    "type": "string",
                    "enum": ["all", "P1", "P2"],
                    "default": "all",
                    "description": "按告警级别过滤（P1 紧急 / P2 关注 / all 全部）",
                },
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "risk_get_us_macro_calendar",
        "description": "（专供首席执行秘书、宏观地缘官、贵金属结构官、微结构择时官）获取 TradingEconomics 美国主要经济数据监测日历（工作日 08:00 ET 盘前排期与预期 + 17:05 ET 收市后实值、超预期偏差 Surprise、前值修正 prevRev 与官方 FRED 冲突仲裁；冲突时一律以 FRED/官方为准）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["today", "upcoming_10d", "surprises", "all"],
                    "default": "today",
                    "description": "today=当日排期与已落地实值；upcoming_10d=未来10-14日高危数据与一致预期；surprises=已落地超预期偏差与前值修正；all=全量过滤视图",
                },
                "importance": {
                    "type": "string",
                    "enum": ["high", "medium", "all"],
                    "default": "medium",
                    "description": "最低重要度过滤：high=仅3星核心；medium=2-3星（默认）；all=含1星",
                },
                "as_of_date": {
                    "type": "string",
                    "description": "可选基准日 YYYY-MM-DD（默认取最新采集的美东交易日）",
                },
                "include_fred_crosscheck": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否附带官方 FRED 序列交叉核验与冲突清单",
                },
            },
        },
    },
]


def _parse_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    return date.fromisoformat(str(raw).strip()[:10])


def _get_feeds_dir(runner: Any = None) -> Path:
    if runner is not None and getattr(runner, "feeds_dir", None):
        return Path(runner.feeds_dir)
    return Path(settings.user_feeds_dir)


def _compute_context(
    db: Session,
    feeds_dir: Path,
    symbol: str,
    asset_class_str: str = "STOCK",
    horizon_str: str = "ALLOCATION",
    as_of_raw: Optional[str] = None,
):
    sym = validate_safe_symbol(symbol)
    ac = AssetClass(str(asset_class_str or "STOCK").upper())
    hz = HorizonTag(str(horizon_str or "ALLOCATION").upper())
    as_of = _parse_date(as_of_raw)

    provider = UserFeedDataProvider(feeds_dir, db_session=db)
    thresholds, _ = load_active_rule_config(db)
    watchlist_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
    watchlist_syms = [w.symbol for w in watchlist_rows]
    holdings_map = provider.load_watchlist_holdings_map(watchlist_syms)
    portfolio_holdings = [
        {
            "symbol": w.symbol,
            "asset_class": w.asset_class,
            "is_holding": bool(w.is_holding),
            "target_weight": w.target_weight,
        }
        for w in watchlist_rows
        if w.is_holding
    ]
    bundle = provider.load_bundle(sym, ac, as_of_date=as_of)
    snapshot = compute_quant_snapshot(
        bundle=bundle,
        provider=provider,
        horizon=hz,
        watchlist_holdings=holdings_map,
        as_of_date=as_of,
        portfolio_holdings=portfolio_holdings,
    )
    rule_eval = evaluate_rules(snapshot=snapshot, bundle=bundle, horizon=hz, config=thresholds)
    return sym, ac, hz, bundle, snapshot, rule_eval


def _parse_claims(raw_claims: Any) -> List[ClaimRef]:
    parsed: List[ClaimRef] = []
    for item in raw_claims or []:
        if not isinstance(item, dict):
            continue
        cited_clean: Dict[str, float] = {}
        for k, v in (item.get("cited_values") or {}).items():
            try:
                cited_clean[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        parsed.append(
            ClaimRef(
                text=str(item.get("text") or "").strip(),
                evidence_refs=[str(r) for r in (item.get("evidence_refs") or []) if str(r).strip()],
                cited_values=cited_clean,
            )
        )
    return parsed


def _tool_get_briefing(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    edition = str(args.get("edition") or "all").strip().lower()
    return build_executive_briefing(db, edition=edition, feeds_dir=_get_feeds_dir(runner))


def _tool_manage_watchlist(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    action = str(args.get("action") or "list").lower()
    if action == "list":
        rows = db.query(WatchlistItem).order_by(WatchlistItem.symbol.asc()).all()
        return {
            "count": len(rows),
            "items": [
                {
                    "symbol": r.symbol,
                    "asset_class": r.asset_class,
                    "horizon_tag": r.horizon_tag,
                    "display_name": r.display_name,
                    "enabled": bool(r.enabled),
                    "is_holding": bool(r.is_holding),
                    "target_weight": r.target_weight,
                    "last_radar_status": r.last_radar_status,
                    "last_data_date": r.last_data_date.isoformat() if r.last_data_date else None,
                    "is_data_stale": bool(r.is_data_stale),
                }
                for r in rows
            ],
        }

    sym = validate_safe_symbol(str(args.get("symbol") or ""))
    existing = db.query(WatchlistItem).filter_by(symbol=sym).first()

    if action == "add":
        ac = AssetClass(str(args.get("asset_class") or "STOCK").upper()).value
        hz = HorizonTag(str(args.get("horizon_tag") or "ALLOCATION").upper()).value
        if existing is not None:
            existing.asset_class = ac
            existing.horizon_tag = hz
            if "display_name" in args and args["display_name"]:
                existing.display_name = str(args["display_name"])
            if "is_holding" in args:
                existing.is_holding = bool(args["is_holding"])
            if "target_weight" in args:
                existing.target_weight = float(args["target_weight"]) if args["target_weight"] is not None else None
            existing.enabled = True
            db.commit()
            return {"status": "updated_existing", "symbol": sym, "asset_class": ac, "horizon_tag": hz}

        row = WatchlistItem(
            symbol=sym,
            asset_class=ac,
            horizon_tag=hz,
            display_name=str(args.get("display_name") or sym),
            enabled=bool(args.get("enabled", True)),
            is_holding=bool(args.get("is_holding", False)),
            target_weight=float(args["target_weight"]) if args.get("target_weight") is not None else None,
        )
        db.add(row)
        db.commit()
        return {"status": "added", "symbol": sym, "asset_class": ac, "horizon_tag": hz}

    if action == "update":
        if existing is None:
            raise ValueError(f"Watchlist item '{sym}' not found")
        if "asset_class" in args and args["asset_class"]:
            existing.asset_class = AssetClass(str(args["asset_class"]).upper()).value
        if "horizon_tag" in args and args["horizon_tag"]:
            existing.horizon_tag = HorizonTag(str(args["horizon_tag"]).upper()).value
        if "display_name" in args and args["display_name"] is not None:
            existing.display_name = str(args["display_name"])
        if "is_holding" in args and args["is_holding"] is not None:
            existing.is_holding = bool(args["is_holding"])
        if "target_weight" in args:
            existing.target_weight = float(args["target_weight"]) if args["target_weight"] is not None else None
        if "enabled" in args and args["enabled"] is not None:
            existing.enabled = bool(args["enabled"])
        db.commit()
        return {
            "status": "updated",
            "symbol": existing.symbol,
            "asset_class": existing.asset_class,
            "horizon_tag": existing.horizon_tag,
            "is_holding": bool(existing.is_holding),
            "target_weight": existing.target_weight,
            "enabled": bool(existing.enabled),
        }

    if action == "remove":
        if existing is None:
            return {"status": "not_found", "symbol": sym}
        db.delete(existing)
        db.commit()
        return {"status": "removed", "symbol": sym}

    raise ValueError(f"Unsupported watchlist action: {action}")


def _tool_fetch_market_data(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    sym = validate_safe_symbol(str(args.get("symbol") or ""))
    ac = AssetClass(str(args.get("asset_class") or "STOCK").upper())
    force = bool(args.get("force", False))
    provider = UserFeedDataProvider(_get_feeds_dir(runner), db_session=db, auto_fetch=True)
    return provider.ensure_market_data(sym, asset_class=ac, force=force)


def _tool_compute_quant(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    sym, ac, hz, bundle, snapshot, rule_eval = _compute_context(
        db=db,
        feeds_dir=_get_feeds_dir(runner),
        symbol=str(args.get("symbol") or ""),
        asset_class_str=str(args.get("asset_class") or "STOCK"),
        horizon_str=str(args.get("horizon_tag") or "ALLOCATION"),
        as_of_raw=args.get("as_of_date"),
    )
    snap_dict = snapshot.model_dump(mode="json")
    rule_dict = rule_eval.model_dump(mode="json")
    return {
        "symbol": sym,
        "asset_class": ac.value,
        "horizon_tag": hz.value,
        "as_of_date": snap_dict["as_of_date"],
        "last_bar_date": snap_dict["last_bar_date"],
        "sample_days": snap_dict["sample_days"],
        "is_data_stale": snap_dict["is_data_stale"],
        "latest_close": snap_dict["latest_close"],
        "most_correlated_symbol": snap_dict.get("most_correlated_symbol"),
        "metrics": snap_dict["metrics"],
        "rule_eval": rule_dict,
        "events_count": len(bundle.events),
        "macro_events_count": len(bundle.macro_events),
        "events": [
            {"doc_id": e.doc_id, "date": e.date.isoformat(), "title": e.title, "impact_level": e.impact_level}
            for e in (bundle.events + bundle.macro_events)[:12]
        ],
    }


_SCOPE_TO_DIMS = {
    "microstructure": ("gex", "vix", "darkpool"),
    "options_gex": ("gex", "vix"),
    "darkpool": ("darkpool",),
    "macro": ("vix", "crypto", "cross_asset"),
    "pm_haven": ("cross_asset",),
    "all": ("gex", "vix", "darkpool", "crypto", "cross_asset"),
}


def _tool_get_8524_slice(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    scope = str(args.get("scope") or "all").lower()
    if scope not in _SCOPE_TO_DIMS:
        raise ValueError(f"Unsupported 8524 scope '{scope}'. Choose from {list(_SCOPE_TO_DIMS.keys())}")
    symbol = str(args.get("symbol") or "").strip().upper()
    force = bool(args.get("force", False))

    if not MULTI_RESONANCE_ADAPTER.is_enabled():
        return {
            "ok": False,
            "enabled": False,
            "scope": scope,
            "message": "8524 Multi-Resonance adapter is disabled in current environment.",
        }

    mr = MULTI_RESONANCE_ADAPTER.fetch_scores(force=force)
    if not mr.get("ok"):
        return {
            "ok": False,
            "enabled": True,
            "scope": scope,
            "error": mr.get("error", "8524 unavailable"),
        }

    raw_dims = mr.get("dimensions") or {}
    dims_wanted = _SCOPE_TO_DIMS[scope]
    scoped_dims = {k: raw_dims[k] for k in dims_wanted if k in raw_dims}

    out: Dict[str, Any] = {
        "ok": True,
        "enabled": True,
        "scope": scope,
        "timestamp": mr.get("timestamp"),
        "dimensions": scoped_dims,
    }
    if scope in ("macro", "pm_haven", "all"):
        out["resonance"] = mr.get("resonance") or {}

    if symbol and scope in ("microstructure", "options_gex", "all"):
        sym_gex = MULTI_RESONANCE_ADAPTER.fetch_symbol_gex(symbol, force=force)
        if sym_gex.get("ok"):
            out["symbol_gex"] = sym_gex.get("data")
        else:
            out["symbol_gex_note"] = f"8524 未追踪 {symbol} 的单标的期权链，已返回全市场基准 GEX。"
    return out


def _tool_pm_regime_diagnostics(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    sym, _, _, bundle, snapshot, rule_eval = _compute_context(
        db=db,
        feeds_dir=_get_feeds_dir(runner),
        symbol=str(args.get("symbol") or ""),
        asset_class_str="PM_ETF",
        horizon_str="ALLOCATION",
        as_of_raw=args.get("as_of_date"),
    )
    tool = PmRegimeDiagnosticsTool()
    tool_args = PmRegimeArgs(include_structure_check=bool(args.get("include_structure_check", True)))
    state = {
        "symbol": sym,
        "as_of_date": snapshot.as_of_date.isoformat(),
        "quant_snapshot": snapshot.model_dump(mode="json"),
        "_bundle": bundle,
    }
    evidence = asyncio.run(tool.run(tool_args, state))
    return {
        "symbol": sym,
        "doc_id": evidence.doc_id,
        "tool_name": evidence.tool_name,
        "summary": evidence.summary,
        "metrics": evidence.metrics,
        "rule_alerts": [a.model_dump(mode="json") for a in (rule_eval.red_vetoes + rule_eval.yellow_alerts)],
    }


def _tool_get_lessons(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    q = db.query(PostMortemLesson)
    if args.get("asset_class"):
        q = q.filter(PostMortemLesson.asset_class == str(args["asset_class"]).upper())
    if args.get("horizon_tag"):
        q = q.filter(PostMortemLesson.horizon_tag == str(args["horizon_tag"]).upper())
    limit = max(1, min(20, int(args.get("limit") or 5)))
    rows = q.order_by(PostMortemLesson.weight.desc(), PostMortemLesson.created_at.desc()).limit(limit).all()
    return {
        "count": len(rows),
        "lessons": [
            {
                "id": r.id,
                "card_id": r.card_id,
                "symbol": r.symbol,
                "asset_class": r.asset_class,
                "horizon_tag": r.horizon_tag,
                "lesson_type": r.lesson_type,
                "regime_summary": r.regime_summary,
                "lesson_text": r.lesson_text,
                "weight": r.weight,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


def _tool_run_light_radar(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    symbols = args.get("symbols")
    as_of_raw = args.get("as_of_date")
    feeds_dir = _get_feeds_dir(runner)

    q = db.query(WatchlistItem).filter_by(enabled=True)
    if symbols:
        clean_syms = [validate_safe_symbol(str(s)) for s in symbols]
        q = q.filter(WatchlistItem.symbol.in_(clean_syms))
    targets = q.order_by(WatchlistItem.symbol.asc()).all()

    results: List[Dict[str, Any]] = []
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for item in targets:
        try:
            sym, ac, hz, _, snapshot, rule_eval = _compute_context(
                db=db,
                feeds_dir=feeds_dir,
                symbol=item.symbol,
                asset_class_str=item.asset_class,
                horizon_str=item.horizon_tag,
                as_of_raw=as_of_raw,
            )
            item.last_radar_status = rule_eval.radar_status
            item.last_radar_at = now
            item.last_data_date = snapshot.last_bar_date
            item.is_data_stale = bool(snapshot.is_data_stale)
            item.last_radar_summary = {
                "latest_close": snapshot.latest_close,
                "sample_days": snapshot.sample_days,
                "red_vetoes": [v.rule_id for v in rule_eval.red_vetoes],
                "yellow_alerts": [a.rule_id for a in rule_eval.yellow_alerts],
            }
            results.append(
                {
                    "symbol": sym,
                    "asset_class": ac.value,
                    "radar_status": rule_eval.radar_status,
                    "forced_high_red": bool(rule_eval.forced_high_red),
                    "latest_close": snapshot.latest_close,
                    "last_bar_date": snapshot.last_bar_date.isoformat() if snapshot.last_bar_date else None,
                    "is_data_stale": bool(snapshot.is_data_stale),
                    "red_vetoes": [v.rule_id for v in rule_eval.red_vetoes],
                    "yellow_alerts": [a.rule_id for a in rule_eval.yellow_alerts],
                }
            )
        except Exception as exc:
            logger.warning("MCP light radar failed for %s: %s", item.symbol, exc)
            results.append({"symbol": item.symbol, "radar_status": "HIGH_RED", "error": str(exc)})
    db.commit()
    return {"scanned": len(results), "results": results}


def _tool_verify_provenance(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    sym, _, _, bundle, snapshot, _ = _compute_context(
        db=db,
        feeds_dir=_get_feeds_dir(runner),
        symbol=str(args.get("symbol") or ""),
        asset_class_str=str(args.get("asset_class") or "STOCK"),
        horizon_str=str(args.get("horizon_tag") or "ALLOCATION"),
        as_of_raw=args.get("as_of_date"),
    )
    claims = _parse_claims(args.get("claims"))
    tool_evidence = args.get("tool_evidence") or []
    issues = verify_provenance(
        claims=claims,
        snapshot=snapshot,
        bundle=bundle,
        tool_evidence=tool_evidence,
    )
    return {
        "symbol": sym,
        "as_of_date": snapshot.as_of_date.isoformat(),
        "provenance_passed": len(issues) == 0,
        "issues": [i.model_dump(mode="json") for i in issues],
    }


def _tool_save_card(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    sym, ac, hz, bundle, snapshot, rule_eval = _compute_context(
        db=db,
        feeds_dir=_get_feeds_dir(runner),
        symbol=str(args.get("symbol") or ""),
        asset_class_str=str(args.get("asset_class") or "STOCK"),
        horizon_str=str(args.get("horizon_tag") or "ALLOCATION"),
        as_of_raw=args.get("as_of_date"),
    )
    claims = _parse_claims(args.get("claims"))
    tool_evidence = args.get("tool_evidence") or []
    issues = verify_provenance(
        claims=claims,
        snapshot=snapshot,
        bundle=bundle,
        tool_evidence=tool_evidence,
    )
    provenance_passed = len(issues) == 0

    requested_rating = str(args.get("ai_rating") or "MEDIUM_YELLOW").upper()
    if requested_rating not in {"LOW_GREEN", "MEDIUM_YELLOW", "HIGH_RED"}:
        raise ValueError(f"Invalid ai_rating: {requested_rating}")
    effective_rating = "HIGH_RED" if rule_eval.forced_high_red else requested_rating

    executive_summary = str(args.get("executive_summary") or "").strip()
    if not executive_summary:
        raise ValueError("executive_summary cannot be empty")

    specialist_notes = args.get("specialist_notes") or []
    debate_summary = str(args.get("debate_summary") or "").strip()
    perspectives = args.get("perspectives") or []

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    run_id = f"MCP-{sym}-{uuid.uuid4().hex[:8].upper()}"
    card_id = f"CARD-{sym}-{uuid.uuid4().hex[:8].upper()}"

    snap_dump = snapshot.model_dump(mode="json")
    rule_dump = rule_eval.model_dump(mode="json")
    debate_obj = {
        "symbol": sym,
        "summary": debate_summary,
        "rounds": [],
        "core_divergences": [debate_summary] if debate_summary else [],
        "downside_liquidity_triggers": [],
    }
    payload: Dict[str, Any] = {
        "card_id": card_id,
        "run_id": run_id,
        "symbol": sym,
        "asset_class": ac.value,
        "horizon_tag": hz.value,
        "as_of_date": snapshot.as_of_date.isoformat(),
        "last_bar_date": snap_dump.get("last_bar_date"),
        "ai_rating": effective_rating,
        "forced_high_red": bool(rule_eval.forced_high_red),
        "provenance_passed": provenance_passed,
        "llm_mode": "QODER_MCP",
        "executive_summary": executive_summary,
        "claims": [c.model_dump(mode="json") for c in claims],
        "metrics": snap_dump.get("metrics") or {},
        "red_vetoes": rule_dump.get("red_vetoes") or [],
        "yellow_alerts": rule_dump.get("yellow_alerts") or [],
        "quant_snapshot": snap_dump,
        "rule_eval": rule_dump,
        "specialist_briefs": specialist_notes,
        "debate_summary": debate_summary,
        "debate": debate_obj,
        "debate_transcript": debate_obj,
        "perspectives": perspectives,
        "tool_evidence": tool_evidence,
        "provenance_issues": [i.model_dump(mode="json") for i in issues],
    }

    run_row = WorkflowRun(
        run_id=run_id,
        symbol=sym,
        asset_class=ac.value,
        horizon_tag=hz.value,
        mode="DEEP_DIVE",
        status="PENDING_REVIEW",
        current_node="mcp_save_card",
        llm_mode="QODER_MCP",
        focus_note="Generated via Qoder CN MCP v6.0",
        timeline=[
            {
                "node": "mcp_save_card",
                "label": "Qoder CN MCP 深度体检归档",
                "status": "DONE",
                "summary": f"定级={effective_rating} · 溯源={'通过' if provenance_passed else '未通过'}",
                "finished_at": now.isoformat(),
            }
        ],
        state_json={"card_id": card_id, "source": "QODER_MCP"},
        started_at=now,
        finished_at=now,
    )
    card_row = RiskCard(
        card_id=card_id,
        run_id=run_id,
        symbol=sym,
        asset_class=ac.value,
        horizon_tag=hz.value,
        as_of_date=snapshot.as_of_date,
        ai_rating=effective_rating,
        forced_high_red=bool(rule_eval.forced_high_red),
        provenance_passed=provenance_passed,
        llm_mode="QODER_MCP",
        status="PENDING_REVIEW",
        card_payload=payload,
    )
    db.add(run_row)
    db.flush()
    db.add(card_row)
    db.commit()
    db.refresh(card_row)

    markdown_path = export_risk_card_markdown(card_row, audit=None)

    return {
        "card_id": card_row.card_id,
        "run_id": run_id,
        "symbol": sym,
        "ai_rating": effective_rating,
        "forced_high_red": bool(rule_eval.forced_high_red),
        "provenance_passed": provenance_passed,
        "issues": [i.model_dump(mode="json") for i in issues],
        "status": card_row.status,
        "markdown_path": markdown_path,
    }


def _tool_submit_decision(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    card_id = str(args.get("card_id") or "").strip()
    decision = str(args.get("decision") or "").strip().upper()
    notes = str(args.get("notes") or "")
    override_reason_code = args.get("override_reason_code")
    invalidation_plan = args.get("invalidation_plan")
    position_size_pct = args.get("position_size_pct")

    card = submit_human_decision(
        db=db,
        card_id=card_id,
        decision=decision,
        notes=notes,
        override_reason_code=override_reason_code,
        invalidation_plan=invalidation_plan,
        position_size_pct=position_size_pct,
    )
    audit = db.query(ReviewAudit).filter_by(card_id=card.card_id).order_by(ReviewAudit.id.desc()).first()
    markdown_path = export_risk_card_markdown(card, audit=audit)
    return {
        "card_id": card.card_id,
        "symbol": card.symbol,
        "status": card.status,
        "human_decision": card.human_decision,
        "sha256_hash": audit.sha256_hash if audit else "",
        "reviewed_at": card.reviewed_at.isoformat() if card.reviewed_at else None,
        "markdown_path": markdown_path,
    }


def _tool_push_notification(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    title = str(args.get("title") or "Solo AI Risk Desk 汇报").strip()
    body = str(args.get("markdown_body") or "").strip()
    res = dispatch_event_notification(db, "manual", title, body)
    return {"dispatched": bool(res), "channels": res or {}}


def _tool_list_roster(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    from app.risk_company.agents.specialists import SEAT_ROLE_DESCRIPTIONS

    ext = load_extensions_config(db)
    enabled = set(ext.get("enabled_seats") or [])
    seats = []
    for s in SEAT_REGISTRY.list_seats(department="specialists"):
        seats.append(
            {
                "seat_id": s.seat_id,
                "display_name": s.display_name,
                "enabled": s.seat_id in enabled,
                "default_enabled": bool(s.default_enabled),
                "allowed_tools": list(s.allowed_tools),
                "specialty": SEAT_ROLE_DESCRIPTIONS.get(s.seat_id, s.display_name),
            }
        )
    return {
        "version": "v7.0",
        "seat_count": len(seats),
        "seats": seats,
        "legacy_aliases": dict(LEGACY_SEAT_ALIASES),
    }


def _tool_get_worldmonitor_brief(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    focus = str(args.get("focus") or "all").strip().lower()
    force = bool(args.get("force", False))
    return WORLDMONITOR_ADAPTER.fetch_brief(focus=focus, force=force)


def _tool_mirofish_submit_sim(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    return MIROFISH_ADAPTER.submit_simulation(
        symbol=str(args.get("symbol") or ""),
        event_title=str(args.get("event_title") or ""),
        seed_markdown=str(args.get("seed_markdown") or ""),
        feeds_dir=_get_feeds_dir(runner),
        simulation_requirement=str(args.get("simulation_requirement") or ""),
        horizon_days=int(args.get("horizon_days") or 14),
        auto_build_graph=bool(args.get("auto_build_graph", True)),
    )


def _tool_mirofish_poll_report(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    return MIROFISH_ADAPTER.poll_or_chat(
        task_id=args.get("task_id"),
        project_id=args.get("project_id"),
        simulation_id=args.get("simulation_id"),
        report_id=args.get("report_id"),
        question=args.get("question"),
    )


def _tool_sync_pm_intel_feeds(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = PmIntelFeedsAdapter(feeds_dir=_get_feeds_dir(runner))
    overrides: Dict[str, Any] = {}
    for k in ("cb_ytd_tonnes", "cb_latest_quarter_tonnes", "aisc_usd_oz", "as_of_quarter"):
        if args.get(k) is not None:
            overrides[k] = args[k]
    return adapter.sync_now(
        include_yahoo=bool(args.get("include_yahoo", True)),
        include_cftc=bool(args.get("include_cftc", True)),
        include_sge=bool(args.get("include_sge", True)),
        fundamentals_overrides=overrides or None,
        range_str=str(args.get("range_str") or "2y"),
    )


def _tool_get_google_trends_finance(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = GoogleTrendsFinanceAdapter(feeds_dir=_get_feeds_dir(runner))
    refresh = bool(args.get("refresh", False))
    query = str(args.get("query") or "").strip().lower()
    limit = max(1, min(30, int(args.get("limit") or 10)))

    data = adapter.load_latest()
    if refresh or not data.get("ok"):
        wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
        wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
        data = adapter.sync_now(watchlist_terms=wl_terms)

    items = list(data.get("items") or [])
    if query:
        filtered = []
        for it in items:
            blob = " ".join(
                [
                    str(it.get("keyword") or ""),
                    " ".join(it.get("aliases") or []),
                    " ".join(it.get("watchlist_hits") or []),
                    " ".join(a.get("title", "") for a in (it.get("news") or [])),
                ]
            ).lower()
            if query in blob:
                filtered.append(it)
        items = filtered

    return {
        "ok": bool(data.get("ok")),
        "day": data.get("day"),
        "fetched_at": data.get("fetched_at"),
        "finance_count": data.get("finance_count", 0),
        "watchlist_hit_count": data.get("watchlist_hit_count", 0),
        "matched_count": len(items),
        "report_path": data.get("report_path"),
        "items": items[:limit],
        "error": data.get("error"),
    }


def _tool_get_daily_macro_brief(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = DailyMacroBriefAdapter(feeds_dir=_get_feeds_dir(runner))
    scope = str(args.get("scope") or "all").strip().lower()
    refresh = bool(args.get("refresh", False))
    sync_meta = None
    if refresh or not (adapter.raw_dir / "brief_data.json").exists():
        sync_meta = adapter.sync_now()
    summary = adapter.get_compact_summary(scope=scope)
    if sync_meta is not None:
        summary["sync_meta"] = {
            "ok": sync_meta.get("ok"),
            "fred_mirrored_count": sync_meta.get("fred_mirrored_count", 0),
            "error": sync_meta.get("error"),
        }
    return summary


def _tool_get_capital_market_news(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = CapitalMarketNewsAdapter(feeds_dir=_get_feeds_dir(runner))
    refresh = bool(args.get("refresh", False))
    asset_filter = str(args.get("asset") or "").strip().upper()
    tier_filter = str(args.get("tier") or "all").strip()
    limit = max(1, min(30, int(args.get("limit") or 20)))

    data = adapter.load_latest()
    if refresh or not data.get("ok"):
        wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
        wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
        data = adapter.sync_now(watchlist_terms=wl_terms)

    items = list(data.get("items") or [])
    if asset_filter:
        items = [
            it
            for it in items
            if asset_filter in (it.get("affected_assets") or [])
            or asset_filter in (it.get("watchlist_hits") or [])
        ]
    if tier_filter in ("EN_TIER1", "CN_TIER2"):
        items = [it for it in items if it.get("tier") == tier_filter]

    return {
        "ok": bool(data.get("ok")),
        "date": data.get("date"),
        "generated_at": data.get("generated_at"),
        "period_covered": data.get("period_covered"),
        "is_fresh": data.get("is_fresh", True),
        "sources_succeeded": data.get("sources_succeeded") or [],
        "total_count": data.get("item_count", 0),
        "en_count": data.get("en_count", 0),
        "cn_count": data.get("cn_count", 0),
        "watchlist_hit_count": data.get("watchlist_hit_count", 0),
        "matched_count": len(items),
        "asset_counts": data.get("asset_counts") or {},
        "markdown_path": data.get("markdown_path"),
        "pdf_path": data.get("pdf_path"),
        "items": items[:limit],
        "error": data.get("error"),
    }


def _tool_get_nq_gamma_brief(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = NqGammaBriefAdapter(feeds_dir=_get_feeds_dir(runner))
    refresh = bool(args.get("refresh", False))
    include_md = bool(args.get("include_markdown", False))

    data = adapter.load_latest()
    if refresh or not data.get("ok"):
        data = adapter.sync_now()

    out = dict(data)
    if include_md and out.get("markdown_path"):
        md_p = Path(out["markdown_path"])
        if md_p.exists():
            out["markdown"] = md_p.read_text(encoding="utf-8", errors="ignore")
    return out


def _tool_get_intraday_sentinel(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = IntradaySentinelAdapter(feeds_dir=_get_feeds_dir(runner))
    refresh = bool(args.get("refresh", False))
    sev_filter = str(args.get("severity") or "all").strip().upper()
    limit = max(1, min(50, int(args.get("limit") or 15)))

    data = adapter.load_latest()
    if refresh or not data.get("ok"):
        wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
        wl_payload = [
            {
                "symbol": w.symbol,
                "display_name": w.display_name,
                "asset_class": w.asset_class,
                "is_holding": bool(w.is_holding),
            }
            for w in wl_rows
        ]
        data = adapter.patrol_now(watchlist_items=wl_payload)

    today_alerts = list(data.get("today_alerts") or [])
    if sev_filter in ("P1", "P2"):
        today_alerts = [a for a in today_alerts if str(a.get("severity") or "").upper() == sev_filter]

    return {
        "ok": bool(data.get("ok")),
        "day_et": data.get("day_et"),
        "patrol_time_et": data.get("patrol_time_et"),
        "in_rth_window": data.get("in_rth_window"),
        "interval_minutes": data.get("interval_minutes", 20),
        "quotes_count": data.get("quotes_count", 0),
        "quotes": data.get("quotes") or {},
        "nq_0dte_live": data.get("nq_0dte_live") or {},
        "news_sources_ok": data.get("news_sources_ok") or [],
        "new_alerts_count": data.get("new_alerts_count", 0),
        "new_p1_count": data.get("new_p1_count", 0),
        "today_alerts_count": data.get("today_alerts_count", 0),
        "today_p1_count": data.get("today_p1_count", 0),
        "matched_alerts_count": len(today_alerts),
        "alerts": today_alerts[-limit:],
        "error": data.get("error"),
    }


def _tool_get_us_macro_calendar(args: Dict[str, Any], db: Session, runner: Any) -> Dict[str, Any]:
    adapter = UsMacroCalendarAdapter(feeds_dir=_get_feeds_dir(runner))
    return adapter.get_scoped_view(
        scope=str(args.get("scope") or "today"),
        importance=str(args.get("importance") or "medium"),
        as_of_date=args.get("as_of_date"),
        include_fred_crosscheck=bool(args.get("include_fred_crosscheck", True)),
    )


_HANDLERS = {
    "risk_get_briefing": _tool_get_briefing,
    "risk_manage_watchlist": _tool_manage_watchlist,
    "risk_fetch_market_data": _tool_fetch_market_data,
    "risk_compute_quant": _tool_compute_quant,
    "risk_get_8524_slice": _tool_get_8524_slice,
    "risk_pm_regime_diagnostics": _tool_pm_regime_diagnostics,
    "risk_get_lessons": _tool_get_lessons,
    "risk_run_light_radar": _tool_run_light_radar,
    "risk_verify_provenance": _tool_verify_provenance,
    "risk_save_card": _tool_save_card,
    "risk_submit_decision": _tool_submit_decision,
    "risk_push_notification": _tool_push_notification,
    "risk_list_roster": _tool_list_roster,
    "risk_get_worldmonitor_brief": _tool_get_worldmonitor_brief,
    "risk_mirofish_submit_sim": _tool_mirofish_submit_sim,
    "risk_mirofish_poll_report": _tool_mirofish_poll_report,
    "risk_sync_pm_intel_feeds": _tool_sync_pm_intel_feeds,
    "risk_get_google_trends_finance": _tool_get_google_trends_finance,
    "risk_get_daily_macro_brief": _tool_get_daily_macro_brief,
    "risk_get_capital_market_news": _tool_get_capital_market_news,
    "risk_get_nq_gamma_brief": _tool_get_nq_gamma_brief,
    "risk_get_intraday_sentinel": _tool_get_intraday_sentinel,
    "risk_get_us_macro_calendar": _tool_get_us_macro_calendar,
}


def dispatch_tool_call(name: str, arguments: Dict[str, Any], db: Session, runner: Any = None) -> Dict[str, Any]:
    """Execute one of the 23 deterministic MCP tools and return a JSON-serializable dict."""
    handler = _HANDLERS.get(name)
    if handler is None:
        raise KeyError(f"Unknown MCP tool: {name}")
    return handler(arguments or {}, db, runner)
