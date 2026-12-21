"""ExternalFeedAdapter for 5-Source 24h Capital Market News Radar + Dynamic A4 PDF Brief.

Replaces the legacy Win11 FinPanel cron (`8a12c47d`) with a zero-LLM, zero-browser, 100% pure-httpx
adapter running 7x24 on NAS:
  Tier 1 (English Primary):
    1. Kitco News (https://www.kitco.com/news __NEXT_DATA__ JSON — XAU/XAG/GDX/mining/Fed)
    2. InvestingLive / ForexLive (https://www.investinglive.com/feed/news RSS — FX/rates/stocks/CBs)
    3. FXStreet & TradingEconomics (https://www.fxstreet.com/rss/news + TE Google News RSS — macro/yields)
  Tier 2 (Chinese Supplement):
    4. fx678 快讯 (https://www.fx678.com/kx — Beijing time converted -8h to UTC)
    5. 新浪财经 7x24 (https://zhibo.sina.com.cn/api/zhibo/feed JSON — Beijing time converted -8h to UTC)

Outputs atomic tri-format archives under `{user_feeds_dir}/reports/capital_news/`:
  - `capital_news_{YYYY-MM-DD}.json` + `latest.json`
  - `capital_brief_{YYYY-MM-DD}.md`
  - `capital_brief_{YYYY-MM-DD}.pdf` (dynamic date & real UTC freshness via reportlab + STSong-Light)
"""
from __future__ import annotations

import email.utils
import html
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

KITCO_NEWS_URL = "https://www.kitco.com/news"
INVESTINGLIVE_RSS_URL = "https://www.investinglive.com/feed/news"
FXSTREET_RSS_URL = "https://www.fxstreet.com/rss/news"
TE_GNEWS_RSS_URL = (
    "https://news.google.com/rss/search"
    "?q=site:tradingeconomics.com+(United+States+OR+Gold+OR+Silver+OR+Dollar+OR+Treasury+OR+Fed+OR+S%26P+OR+Nasdaq+OR+Oil)+when:2d"
    "&hl=en-US&gl=US&ceid=US:en"
)
FX678_KX_URL = "https://www.fx678.com/kx"
SINA_7X24_URL = (
    "https://zhibo.sina.com.cn/api/zhibo/feed"
    "?page=1&page_size=30&zhibo_id=152&tag_id=0&dire=f&dpc=1&pagesize=30"
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
}

ASSET_RULES: List[Tuple[str, re.Pattern[str], str]] = [
    ("XAU", re.compile(r"\b(gold|xau|bullion|comex gold|gld)\b|黄金|金价|现货金|COMEX金", re.I), "precious_metals"),
    ("XAG", re.compile(r"\b(silver|xag|slv)\b|白银|银价", re.I), "precious_metals"),
    ("GDX", re.compile(r"\b(gdx|gdxj|gold miner|mining stock|barrick|newmont|agnico)\b|金矿|矿业股", re.I), "precious_metals"),
    ("DXY", re.compile(r"\b(dxy|dollar index|u\.s\. dollar|us dollar|greenback|usd/jpy|eur/usd|fx|forex)\b|美元指数|美元|汇率|日元|欧元", re.I), "fx"),
    ("SPX", re.compile(r"\b(s&p\s*500|spx|spy|wall street|u\.s\. stocks|equities|dow jones)\b|标普|美股|华尔街|道指", re.I), "equities"),
    ("NDX", re.compile(r"\b(nasdaq|ndx|qqq|tech stocks|nvidia|nvda|ai demand|semiconductor)\b|纳指|纳斯达克|科技股|英伟达", re.I), "equities"),
    ("UST10Y", re.compile(r"\b(treasury yield|10-year|10y yield|ust|bond yield|treasuries|auction)\b|美债|国债收益率|十年期|国债拍卖", re.I), "rates"),
    ("TIPS", re.compile(r"\b(tips|real yield|breakeven inflation)\b|实际利率|实际收益率|TIPS", re.I), "rates"),
    ("BTC", re.compile(r"\b(bitcoin|btc|crypto|stablecoin|ibit|ethereum)\b|比特币|加密货币|数字货币", re.I), "crypto"),
    ("OIL", re.compile(r"\b(crude oil|brent|wti|opec|hormuz|oil price)\b|原油|布伦特|油价|霍尔木兹|欧佩克", re.I), "energy"),
    ("FED", re.compile(r"\b(federal reserve|fed\b|fomc|powell|rate hike|rate cut|cpi|pce|nonfarm|payroll|inflation|gdp|tariff|ecb|boj|boe|rba)\b|美联储|降息|加息|通胀|非农|PCE|CPI|关税|央行|流动性", re.I), "macro"),
]

_POS_RE = re.compile(
    r"\b(rally|rallies|surge|surges|jump|jumps|gain|gains|rebound|beat|beats|soar|soars|rise|rises|bullish|cut|easing|recovery)\b|大涨|反弹|走高|飙升|超预期|降息|利好",
    re.I,
)
_NEG_RE = re.compile(
    r"\b(fall|falls|drop|drops|plunge|plunges|slide|slides|ease|eases|slump|selloff|sell-off|crash|warn|warning|risk|tighten|hike|fear|tension|war|conflict|downgrade|miss)\b|大跌|暴跌|下挫|承压|回落|走低|抛售|加息|冲突|风险|警告|暗流",
    re.I,
)


def _strip_html(raw: str) -> str:
    txt = html.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _iso_utc(dt_obj: datetime) -> str:
    return dt_obj.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_dt(raw: str) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    # Handle trailing Z or ±HHMM (e.g., 2026-12-21T14:26:53-0500)
    s_norm = s.replace("Z", "+00:00")
    m = re.match(r"^(.+)([+-])(\d{2})(\d{2})$", s_norm)
    if m:
        s_norm = f"{m.group(1)}{m.group(2)}{m.group(3)}:{m.group(4)}"
    try:
        dt_obj = datetime.fromisoformat(s_norm)
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
        return dt_obj.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_rfc2822_dt(raw: str) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt_obj = email.utils.parsedate_to_datetime(s)
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
        return dt_obj.astimezone(timezone.utc)
    except Exception:
        return None


def _classify_item(
    headline: str,
    summary: str,
    watchlist_terms: Optional[Dict[str, str]] = None,
) -> Tuple[List[str], List[str], str, List[str], int]:
    """Deterministically tag affected_assets, topic tags, sentiment, watchlist_hits, and priority score."""
    blob = f"{headline} {summary}"
    assets: List[str] = []
    tags: List[str] = []
    for code, pat, tag in ASSET_RULES:
        if pat.search(blob):
            assets.append(code)
            if tag not in tags:
                tags.append(tag)

    pos = bool(_POS_RE.search(blob))
    neg = bool(_NEG_RE.search(blob))
    if pos and neg:
        sentiment = "mixed"
    elif pos:
        sentiment = "positive"
    elif neg:
        sentiment = "negative"
    else:
        sentiment = "neutral"

    wl_hits: List[str] = []
    if watchlist_terms:
        low_blob = blob.lower()
        for sym, disp in watchlist_terms.items():
            s_low = str(sym or "").strip().lower()
            d_low = str(disp or "").strip().lower()
            if s_low and len(s_low) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(s_low)}(?![a-z0-9])", low_blob):
                wl_hits.append(sym)
            elif d_low and len(d_low) >= 3 and d_low != s_low and d_low in low_blob:
                wl_hits.append(sym)

    # Priority score: multi-asset macro/PM/rates/watchlist overlap gets higher rank
    score = len(assets) * 3 + len(wl_hits) * 5
    if any(a in assets for a in ("XAU", "XAG", "GDX", "UST10Y", "TIPS", "FED")):
        score += 4
    if any(a in assets for a in ("DXY", "SPX", "NDX", "OIL", "BTC")):
        score += 2
    return assets, tags, sentiment, sorted(set(wl_hits)), score


def parse_kitco_html(html_text: str, now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Parse Kitco News `__NEXT_DATA__` JSON into normalized UTC news items."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.S)
    if not m:
        return []
    try:
        nd = json.loads(m.group(1))
    except Exception:
        return []

    queries = (
        nd.get("props", {})
        .get("pageProps", {})
        .get("dehydratedState", {})
        .get("queries", [])
    )
    raw_articles: List[Dict[str, Any]] = []
    for q in queries:
        data = (q.get("state") or {}).get("data")
        if not isinstance(data, dict):
            continue
        for v in data.values():
            if isinstance(v, dict) and isinstance(v.get("items"), list):
                raw_articles.extend(x for x in v["items"] if isinstance(x, dict))
            elif isinstance(v, list):
                raw_articles.extend(x for x in v if isinstance(x, dict))

    seen_urls: set[str] = set()
    out: List[Dict[str, Any]] = []
    fallback_ts = now_utc or datetime.now(timezone.utc)
    for art in raw_articles:
        title = _strip_html(art.get("title") or art.get("headline") or "")
        alias = str(art.get("urlAlias") or art.get("url") or "").strip()
        if not title or len(title) < 12 or not alias or alias.startswith("/news/category"):
            continue
        url = alias if alias.startswith("http") else f"https://www.kitco.com{alias}"
        if url in seen_urls:
            continue
        seen_urls.add(url)
        dt_obj = _parse_iso_dt(art.get("updatedAt") or art.get("createdAt") or "") or fallback_ts
        snippet = _strip_html(art.get("teaserSnippet") or art.get("summary") or "")
        if len(snippet) > 220:
            snippet = snippet[:217].rstrip() + "..."
        out.append(
            {
                "headline": title,
                "source": "Kitco News",
                "tier": "EN_TIER1",
                "url": url,
                "published_at": _iso_utc(dt_obj),
                "summary": snippet or title,
            }
        )
    return out


def parse_rss_feed(
    xml_bytes: bytes,
    source_name: str,
    tier: str = "EN_TIER1",
    now_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Parse standard RSS 2.0 XML (InvestingLive, FXStreet, TradingEconomics via Google News RSS)."""
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return []
    fallback_ts = now_utc or datetime.now(timezone.utc)
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for it in root.findall(".//item"):
        title = _strip_html(it.findtext("title") or "")
        link = str(it.findtext("link") or "").strip()
        if not title or len(title) < 12:
            continue
        # Clean Google News trailing " - Trading Economics"
        clean_title = re.sub(r"\s*-\s*Trading Economics\s*$", "", title, flags=re.I).strip()
        key = clean_title.lower()
        if key in seen:
            continue
        seen.add(key)
        dt_obj = _parse_rfc2822_dt(it.findtext("pubDate") or "") or fallback_ts
        desc = _strip_html(it.findtext("description") or "")
        if len(desc) > 220:
            desc = desc[:217].rstrip() + "..."
        out.append(
            {
                "headline": clean_title,
                "source": source_name,
                "tier": tier,
                "url": link,
                "published_at": _iso_utc(dt_obj),
                "summary": desc or clean_title,
            }
        )
    return out


def parse_fx678_html(html_text: str, now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Parse fx678 /kx HTML wire; extract Beijing timestamp from URL (/C/YYYYMMDD/YYYYMMDDHHMMSS*.html) -> UTC."""
    fallback_ts = now_utc or datetime.now(timezone.utc)
    pattern = re.compile(
        r'href="(https?://(?:news|www)\.fx678\.com/C/(\d{8})/(\d{14})\d*\.html)"[^>]*>(.*?)</a>',
        re.S,
    )
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for url, _day, ts14, inner in pattern.findall(html_text):
        title = _strip_html(inner)
        if not title or len(title) < 10 or url in seen:
            continue
        seen.add(url)
        try:
            dt_bj = datetime.strptime(ts14, "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI_TZ)
            dt_utc = dt_bj.astimezone(timezone.utc)
        except ValueError:
            dt_utc = fallback_ts
        out.append(
            {
                "headline": title,
                "source": "fx678",
                "tier": "CN_TIER2",
                "url": url,
                "published_at": _iso_utc(dt_utc),
                "summary": title,
            }
        )
    return out


def parse_sina_7x24_json(payload: Dict[str, Any], now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Parse Sina Finance 7x24 JSON API; convert Beijing `create_time` (-8h) to UTC."""
    fallback_ts = now_utc or datetime.now(timezone.utc)
    items = (((payload.get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
    out: List[Dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        rich = _strip_html(row.get("rich_text") or "")
        if not rich or len(rich) < 12:
            continue
        # Extract bracketed title 【...】 if present
        m = re.match(r"^【([^】]{4,80})】(.*)$", rich)
        if m:
            headline = m.group(1).strip()
            summary = m.group(2).strip() or headline
        else:
            headline = rich[:80].rstrip() + ("..." if len(rich) > 80 else "")
            summary = rich[:220]
        raw_t = str(row.get("create_time") or "").strip()
        try:
            dt_bj = datetime.strptime(raw_t, "%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI_TZ)
            dt_utc = dt_bj.astimezone(timezone.utc)
        except ValueError:
            dt_utc = fallback_ts
        doc_url = str(row.get("docurl") or f"https://finance.sina.com.cn/7x24/").strip()
        out.append(
            {
                "headline": headline,
                "source": "Sina 7x24",
                "tier": "CN_TIER2",
                "url": doc_url,
                "published_at": _iso_utc(dt_utc),
                "summary": summary[:220],
            }
        )
    return out


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def render_capital_brief_markdown(bundle: Dict[str, Any]) -> str:
    """Render purely factual (zero directional opinion) Markdown morning news brief."""
    day = bundle.get("date") or ""
    items = bundle.get("items") or []
    en_items = [i for i in items if i.get("tier") == "EN_TIER1"]
    cn_items = [i for i in items if i.get("tier") != "EN_TIER1"]
    wl_hits = [i for i in items if i.get("watchlist_hits")]

    lines = [
        f"# Solo AI Risk Desk · 过去 24 小时资本市场新闻秘书简报（{day}）",
        "",
        f"- **覆盖区间**：`{bundle.get('period_covered', '')}`",
        f"- **生成时间**：`{bundle.get('generated_at', '')}` ｜ **数据源**：`{', '.join(bundle.get('sources_succeeded') or [])}`",
        f"- **收录条数**：`{len(items)}` 条（英文第一梯队 `{len(en_items)}` 条 · 中文第二梯队 `{len(cn_items)}` 条 · 观察池命中 `{len(wl_hits)}` 条）",
        "",
        "> 声明：本简报仅做事实信息汇总、资产映射与进度跟进，不含任何市场方向判断。",
        "",
    ]
    if wl_hits:
        lines.append("## 🎯 观察池关联重点新闻")
        for it in wl_hits[:6]:
            wl = ", ".join(it.get("watchlist_hits") or [])
            lines.append(
                f"- **[{wl}]** `{it.get('source')}` ({it.get('published_at', '')[:16].replace('T', ' ')} UTC) — **{it.get('headline')}**"
            )
        lines.append("")

    lines.append("## 📰 24 小时核心新闻清单（按影响权重与时间排序）")
    lines.append("")
    lines.append("| 时间 (UTC) | 来源 | 标的/标签 | 标题与摘要 |")
    lines.append("| :--- | :--- | :--- | :--- |")
    for it in items:
        t_str = str(it.get("published_at") or "").replace("T", " ")[:16]
        assets = ", ".join(it.get("affected_assets") or ["MACRO"])
        hl = str(it.get("headline") or "").replace("|", "/")
        sm = str(it.get("summary") or "").replace("|", "/")
        body = f"**{hl}**" if sm == hl else f"**{hl}**<br/>{sm[:160]}"
        lines.append(f"| {t_str} | {it.get('source')} | `{assets}` | {body} |")

    lines.append("")
    return "\n".join(lines)


def render_capital_brief_pdf(bundle: Dict[str, Any], out_pdf: Path) -> Dict[str, Any]:
    """Render dynamic-date A4 PDF via reportlab + STSong-Light CJK font (fixes hardcoded-date bug)."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except Exception as exc:
        return {"ok": False, "path": None, "error": f"reportlab_unavailable:{exc}"}

    cjk_font = "Helvetica"
    cjk_ok = False
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        cjk_font = "STSong-Light"
        cjk_ok = True
    except Exception as exc:
        logger.warning("PDF CJK font fallback to Helvetica: %s", exc)

    def _esc(text: Any) -> str:
        return (
            str(text or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br/>")
        )

    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("cm_h1", parent=ss["Title"], fontName=cjk_font, fontSize=16, leading=21, spaceAfter=2)
    sub = ParagraphStyle("cm_sub", parent=ss["Normal"], fontName=cjk_font, fontSize=8.5, leading=11, textColor=colors.HexColor("#555555"))
    h2 = ParagraphStyle("cm_h2", parent=ss["Heading2"], fontName=cjk_font, fontSize=11, leading=14.5, spaceBefore=9, spaceAfter=4, textColor=colors.HexColor("#1a3a5c"))
    cell = ParagraphStyle("cm_cell", parent=ss["Normal"], fontName=cjk_font, fontSize=8, leading=10.5, alignment=TA_LEFT)
    small = ParagraphStyle("cm_small", parent=cell, textColor=colors.HexColor("#444444"))

    day = str(bundle.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    items = bundle.get("items") or []
    gen_dt = _parse_iso_dt(bundle.get("generated_at") or "") or datetime.now(timezone.utc)
    age_hours = round((datetime.now(timezone.utc) - gen_dt).total_seconds() / 3600.0, 2)
    freshness = f"fresh ({age_hours:.1f}h)" if age_hours <= 24.0 else f"stale ({age_hours:.1f}h)"

    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = out_pdf.with_suffix(".pdf.tmp")
    doc = SimpleDocTemplate(
        str(tmp_pdf),
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=14 * mm,
        bottomMargin=15 * mm,
        title=f"Solo AI Risk Desk Capital News Brief {day}",
        author="Solo AI Risk Desk Chief Secretary",
    )

    story: List[Any] = [
        Paragraph(f"Solo AI Risk Desk — 24 小时资本市场新闻秘书简报（{_esc(day)}）", h1),
        Paragraph(
            f"覆盖区间 {_esc(bundle.get('period_covered') or 'n/a')} · 生成 {_esc(bundle.get('generated_at') or '')}",
            sub,
        ),
        HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#1a3a5c"), spaceAfter=6),
    ]

    asset_counts = bundle.get("asset_counts") or {}
    top_assets_str = ", ".join(f"{k}:{v}" for k, v in list(asset_counts.items())[:8]) or "(none)"
    meta = [
        ["活跃新闻源", ", ".join(bundle.get("sources_succeeded") or []) or "(none)", "新鲜度(动态UTC)", freshness],
        ["收录条数", f"{len(items)} 条 (英文 {bundle.get('en_count', 0)} / 中文 {bundle.get('cn_count', 0)})", "观察池命中", f"{bundle.get('watchlist_hit_count', 0)} 条"],
        ["覆盖资产分布", top_assets_str, "方向判断", "无（纯事实汇总与跟进）"],
    ]
    t_meta = Table([[Paragraph(_esc(c), cell) for c in row] for row in meta], colWidths=[24 * mm, 64 * mm, 26 * mm, 66 * mm])
    t_meta.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eef2f6")),
                ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#eef2f6")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d3dd")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    story.append(t_meta)

    story.append(Paragraph(f"24 小时核心新闻清单（{len(items)} 条）", h2))
    rows: List[List[Any]] = [
        [
            Paragraph("<b>时间(UTC)</b>", cell),
            Paragraph("<b>来源</b>", cell),
            Paragraph("<b>标题 / 摘要 / 影响资产</b>", cell),
        ]
    ]
    for it in items:
        t_utc = str(it.get("published_at") or "").replace("T", " ")[:16]
        hl = _esc(it.get("headline"))
        sm = _esc(it.get("summary"))
        assets_s = _esc(", ".join(it.get("affected_assets") or ["MACRO"]))
        wl_s = f" · 观察池: {_esc(', '.join(it.get('watchlist_hits') or []))}" if it.get("watchlist_hits") else ""
        body_html = f"<b>{hl}</b>"
        if sm and sm != hl:
            body_html += f"<br/>{sm}"
        body_html += f"<br/><font color='#6b7280'>标的: {assets_s} · 情绪: {_esc(it.get('sentiment'))}{wl_s}</font>"
        rows.append([Paragraph(_esc(t_utc), cell), Paragraph(_esc(it.get("source")), cell), Paragraph(body_html, cell)])

    t_news = Table(rows, colWidths=[24 * mm, 24 * mm, 132 * mm], repeatRows=1)
    t_news.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#c9d3dd")),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1a3a5c")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f6f8fa")]),
            ]
        )
    )
    story.append(t_news)
    story.append(Spacer(1, 6))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#1a3a5c")))
    story.append(
        Paragraph("免责声明：本简报由 Solo AI Risk Desk 确定性采集生成，不含任何市场方向判断，仅供信息汇总与复盘跟进。", small)
    )

    doc.build(story)
    os.replace(tmp_pdf, out_pdf)
    return {"ok": True, "path": str(out_pdf), "size_bytes": out_pdf.stat().st_size, "cjk_ok": cjk_ok}


class CapitalMarketNewsAdapter(ExternalFeedAdapter):
    """5-Source pure-httpx 24h capital market news radar with dynamic JSON/MD/PDF archiving."""

    adapter_id = "capital_market_news_5src"
    display_name = "5 源 24 小时资本市场新闻雷达与 PDF 晨报引擎"
    description = (
        "纯 httpx 零浏览器抓取第一梯队英文源（Kitco News、InvestingLive、FXStreet/TradingEconomics）"
        "与第二梯队中文快讯（fx678、新浪财经 7×24），按 XAU/XAG/GDX/DXY/SPX/NDX/UST10Y/TIPS/BTC/FED "
        "资产归类并落盘 JSON + Markdown + 动态日期 A4 PDF。"
    )
    category = "sentiment"

    def __init__(self, feeds_dir: Optional[str | Path] = None, timeout_seconds: float = 12.0):
        self._override_feeds_dir = Path(feeds_dir) if feeds_dir is not None else None
        self.timeout_seconds = timeout_seconds
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def feeds_dir(self) -> Path:
        return self._override_feeds_dir if self._override_feeds_dir is not None else Path(settings.user_feeds_dir)

    @property
    def reports_dir(self) -> Path:
        return self.feeds_dir / "reports" / "capital_news"

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_capital_market_news", True))

    def sync_now(
        self,
        watchlist_terms: Optional[Dict[str, str]] = None,
        hours: int = 24,
        max_items: int = 20,
        generate_pdf: bool = True,
    ) -> Dict[str, Any]:
        """Fetch all 5 sources, filter/dedupe/rank to 12-20 high-impact stories, persist JSON+MD+PDF atomically."""
        now_utc = datetime.now(timezone.utc)
        now_bj = now_utc.astimezone(SHANGHAI_TZ)
        day_str = now_bj.strftime("%Y-%m-%d")
        cutoff = now_utc - timedelta(hours=max(12, hours))
        relaxed_cutoff = now_utc - timedelta(hours=max(48, hours * 2))

        raw_pool: List[Dict[str, Any]] = []
        sources_ok: List[str] = []
        errors: Dict[str, str] = {}

        with httpx.Client(timeout=self.timeout_seconds, follow_redirects=True, headers=_BROWSER_HEADERS) as client:
            # 1. Kitco News (EN Tier 1)
            try:
                r = client.get(KITCO_NEWS_URL)
                if r.status_code == 200:
                    parsed = parse_kitco_html(r.text, now_utc=now_utc)
                    if parsed:
                        raw_pool.extend(parsed)
                        sources_ok.append("Kitco News")
                    else:
                        errors["Kitco News"] = "no_articles_parsed"
                else:
                    errors["Kitco News"] = f"HTTP {r.status_code}"
            except Exception as exc:
                errors["Kitco News"] = str(exc)

            # 2. InvestingLive / ForexLive RSS (EN Tier 1)
            try:
                r = client.get(INVESTINGLIVE_RSS_URL)
                if r.status_code == 200:
                    parsed = parse_rss_feed(r.content, "InvestingLive", "EN_TIER1", now_utc=now_utc)
                    if parsed:
                        raw_pool.extend(parsed)
                        sources_ok.append("InvestingLive")
                    else:
                        errors["InvestingLive"] = "empty_rss"
                else:
                    errors["InvestingLive"] = f"HTTP {r.status_code}"
            except Exception as exc:
                errors["InvestingLive"] = str(exc)

            # 3. FXStreet + TradingEconomics (EN Tier 1)
            en3_count = 0
            for src_name, url in (("FXStreet", FXSTREET_RSS_URL), ("TradingEconomics", TE_GNEWS_RSS_URL)):
                try:
                    r = client.get(url)
                    if r.status_code == 200:
                        parsed = parse_rss_feed(r.content, src_name, "EN_TIER1", now_utc=now_utc)
                        if parsed:
                            raw_pool.extend(parsed[:20])
                            sources_ok.append(src_name)
                            en3_count += len(parsed)
                    else:
                        errors[src_name] = f"HTTP {r.status_code}"
                except Exception as exc:
                    errors[src_name] = str(exc)

            # 4. fx678 快讯 (CN Tier 2)
            try:
                r = client.get(FX678_KX_URL)
                if r.status_code == 200:
                    parsed = parse_fx678_html(r.text, now_utc=now_utc)
                    if parsed:
                        raw_pool.extend(parsed[:35])
                        sources_ok.append("fx678")
                    else:
                        errors["fx678"] = "no_kx_parsed"
                else:
                    errors["fx678"] = f"HTTP {r.status_code}"
            except Exception as exc:
                errors["fx678"] = str(exc)

            # 5. 新浪财经 7×24 JSON (CN Tier 2)
            try:
                r = client.get(SINA_7X24_URL)
                if r.status_code == 200:
                    parsed = parse_sina_7x24_json(r.json(), now_utc=now_utc)
                    if parsed:
                        raw_pool.extend(parsed)
                        sources_ok.append("Sina 7x24")
                    else:
                        errors["Sina 7x24"] = "empty_feed"
                else:
                    errors["Sina 7x24"] = f"HTTP {r.status_code}"
            except Exception as exc:
                errors["Sina 7x24"] = str(exc)

        if not raw_pool:
            err_msg = "; ".join(f"{k}:{v}" for k, v in errors.items()) or "all_sources_failed"
            self._last_sync_ok = False
            self._last_sync_ts = _iso_utc(now_utc)
            self._last_error = err_msg
            return {"ok": False, "source": self.adapter_id, "error": err_msg, "sources_succeeded": []}

        # Filter to recent window (strict 24h first, widen to 48h if weekend/thin news), classify & dedupe
        enriched: List[Dict[str, Any]] = []
        seen_norms: set[str] = set()
        for it in raw_pool:
            dt_obj = _parse_iso_dt(it.get("published_at") or "") or now_utc
            if dt_obj < relaxed_cutoff:
                continue
            norm_key = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(it.get("headline") or "").lower())[:48]
            if not norm_key or norm_key in seen_norms:
                continue
            seen_norms.add(norm_key)
            assets, tags, sentiment, wl_hits, score = _classify_item(
                it.get("headline") or "", it.get("summary") or "", watchlist_terms=watchlist_terms
            )
            if not assets and not wl_hits:
                continue
            within_24h = dt_obj >= cutoff
            enriched.append(
                {
                    **it,
                    "affected_assets": assets,
                    "tags": tags,
                    "sentiment": sentiment,
                    "watchlist_hits": wl_hits,
                    "_score": score + (3 if within_24h else 0),
                    "_within_24h": within_24h,
                }
            )

        # Balance Tier 1 English (~70%) + Tier 2 Chinese (~30%) with per-source diversity cap
        en_pool = sorted(
            [x for x in enriched if x.get("tier") == "EN_TIER1"],
            key=lambda x: (x["_score"], x.get("published_at") or ""),
            reverse=True,
        )
        cn_pool = sorted(
            [x for x in enriched if x.get("tier") != "EN_TIER1"],
            key=lambda x: (x["_score"], x.get("published_at") or ""),
            reverse=True,
        )

        target_en = max(8, int(round(max_items * 0.7)))
        target_cn = max(4, max_items - target_en)

        def _pick_diverse(pool: List[Dict[str, Any]], quota: int, per_src_cap: int) -> List[Dict[str, Any]]:
            picked: List[Dict[str, Any]] = []
            src_cnt: Dict[str, int] = {}
            overflow: List[Dict[str, Any]] = []
            for x in pool:
                s = str(x.get("source") or "")
                if src_cnt.get(s, 0) < per_src_cap:
                    picked.append(x)
                    src_cnt[s] = src_cnt.get(s, 0) + 1
                    if len(picked) >= quota:
                        break
                else:
                    overflow.append(x)
            if len(picked) < quota:
                picked.extend(overflow[: quota - len(picked)])
            return picked

        chosen = _pick_diverse(en_pool, target_en, per_src_cap=6) + _pick_diverse(cn_pool, target_cn, per_src_cap=4)
        chosen = chosen[:max_items]
        # Clean internal sort keys & sort by published_at descending
        clean_items: List[Dict[str, Any]] = []
        asset_counts: Dict[str, int] = {}
        for x in sorted(chosen, key=lambda r: r.get("published_at") or "", reverse=True):
            item_clean = {k: v for k, v in x.items() if not k.startswith("_")}
            clean_items.append(item_clean)
            for a in item_clean.get("affected_assets") or []:
                asset_counts[a] = asset_counts.get(a, 0) + 1

        asset_counts_sorted = dict(sorted(asset_counts.items(), key=lambda kv: kv[1], reverse=True))
        en_count = sum(1 for x in clean_items if x.get("tier") == "EN_TIER1")
        cn_count = len(clean_items) - en_count
        wl_hit_count = sum(1 for x in clean_items if x.get("watchlist_hits"))

        bundle: Dict[str, Any] = {
            "ok": True,
            "date": day_str,
            "generated_at": _iso_utc(now_utc),
            "source": "solo-risk-desk-5source-httpx",
            "period_covered": f"{_iso_utc(cutoff)} ~ {_iso_utc(now_utc)}",
            "item_count": len(clean_items),
            "en_count": en_count,
            "cn_count": cn_count,
            "watchlist_hit_count": wl_hit_count,
            "sources_succeeded": sources_ok,
            "source_errors": errors,
            "asset_counts": asset_counts_sorted,
            "items": clean_items,
        }

        self.reports_dir.mkdir(parents=True, exist_ok=True)
        json_path = self.reports_dir / f"capital_news_{day_str}.json"
        latest_path = self.reports_dir / "latest.json"
        md_path = self.reports_dir / f"capital_brief_{day_str}.md"
        pdf_path = self.reports_dir / f"capital_brief_{day_str}.pdf"

        md_text = render_capital_brief_markdown(bundle)
        _atomic_write_text(md_path, md_text)
        bundle["markdown_path"] = str(md_path)

        pdf_meta: Dict[str, Any] = {"ok": False, "path": None}
        if generate_pdf:
            pdf_meta = render_capital_brief_pdf(bundle, pdf_path)
            if pdf_meta.get("ok"):
                bundle["pdf_path"] = pdf_meta["path"]
                bundle["pdf_size_bytes"] = pdf_meta.get("size_bytes")
                bundle["pdf_cjk_ok"] = pdf_meta.get("cjk_ok")
            else:
                bundle["pdf_error"] = pdf_meta.get("error")

        json_text = json.dumps(bundle, ensure_ascii=False, indent=2)
        _atomic_write_text(json_path, json_text)
        _atomic_write_text(latest_path, json_text)

        self._last_sync_ok = True
        self._last_sync_ts = bundle["generated_at"]
        self._last_error = "; ".join(f"{k}:{v}" for k, v in errors.items())
        return bundle

    def load_latest(self) -> Dict[str, Any]:
        latest_path = self.reports_dir / "latest.json"
        if not latest_path.exists():
            return {"ok": False, "error": "no_capital_news_cache"}
        try:
            data = json.loads(latest_path.read_text(encoding="utf-8"))
            gen_dt = _parse_iso_dt(data.get("generated_at") or "")
            if gen_dt:
                age_h = round((datetime.now(timezone.utc) - gen_dt).total_seconds() / 3600.0, 2)
                data["age_hours"] = age_h
                data["is_fresh"] = age_h <= 24.0
            return data
        except Exception as exc:
            return {"ok": False, "error": f"invalid_cache:{exc}"}

    def status_summary(self) -> Dict[str, Any]:
        latest = self.load_latest()
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "latest_date": latest.get("date") if latest.get("ok") else None,
            "latest_item_count": latest.get("item_count") if latest.get("ok") else 0,
            "is_fresh": latest.get("is_fresh") if latest.get("ok") else False,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


CAPITAL_MARKET_NEWS_ADAPTER = ADAPTER_REGISTRY.register(CapitalMarketNewsAdapter())
