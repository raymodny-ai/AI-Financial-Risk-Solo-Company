"""ExternalFeedAdapter for Google Trends Global Finance Hotspots (pure httpx, zero Chrome/Playwright).

Upgrades & fixes over legacy Win11 trends-daily:
1. Pure httpx direct RSS fetch (zero Chrome/Playwright, 7x24 NAS-native, retry on transient error).
2. Atomic write only on success (never deletes prior valid cache before fetch succeeds).
3. High-SNR Tier-1 global financial markets (11 geos including ZA for gold mining).
4. Fixed Unicode punctuation bug: preserves curly quotes (‘’“”), em-dashes (—), ellipses (…), and currency symbols (€/£).
5. Fixed `earings` -> `earnings` typo, removed duplicate `intel`, added PM/macro/energy/equity terms & dynamic WatchlistItem matching.
6. Added article headline semantic finance signal (catches Reuters/BBC/AP macro stories without `/business` URL path).
7. Fixed `merge_by_keyword` so single-token generic words never swallow unrelated stories.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.provider import _atomic_write_text

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")
RSS_URL_TEMPLATE = "https://trends.google.com/trending/rss?geo={geo}"
HT_NS = "https://trends.google.com/trending/rss"

# High-SNR Tier-1 English-press global financial markets (+ ZA for gold/resource exposure)
DEFAULT_FINANCE_GEOS: Tuple[str, ...] = (
    "US", "GB", "CA", "AU", "SG", "HK", "IN", "AE", "IE", "NZ", "ZA",
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_MULT = {"K": 1_000, "M": 1_000_000}

# Allow Basic Latin, Latin-1/Extended-A/B (\u0000-\u024f), General Punctuation (\u2000-\u206f: ‘’“”—–…),
# and Currency Symbols (\u20a0-\u20cf: €£₹) so Bloomberg/WSJ/FT English headlines are never silently dropped!
_NON_LATIN_RE = re.compile(r"[^\x00-\u024f\u2000-\u206f\u20a0-\u20cf]")

FINANCE_HOSTS = {
    "bloomberg.com", "cnbc.com", "ft.com", "wsj.com", "dowjones.com",
    "barrons.com", "marketwatch.com", "benzinga.com", "seekingalpha.com",
    "morningstar.com", "zacks.com", "fool.com", "nasdaq.com", "nyse.com",
    "investing.com", "tradingeconomics.com", "fxstreet.com", "forexfactory.com",
    "etftrends.com", "etf.com", "coindesk.com", "cointelegraph.com",
    "theblock.co", "decrypt.co", "blockspace.com", "cryptobriefing.com",
    "bitcoin.com", "cryptonews.com", "thedefiant.io", "fortune.com",
    "moneycontrol.com", "livemint.com", "economictimes.com", "business-standard.com",
    "thisismoney.co.uk", "cityam.com", "finance.yahoo.com", "spglobal.com",
    "moodys.com", "federalreserve.gov", "bls.gov", "sec.gov", "imf.org",
    "opec.org", "kitco.com", "mining.com", "oilprice.com", "zerohedge.com",
}

FINANCE_PATHS = (
    "/business", "/markets", "/finance", "/crypto", "/economy",
    "/money", "/investing", "/stocks", "/commodities", "/currencies",
)

FINANCE_PUBLISHERS = {
    "bloomberg", "cnbc", "financial times", "wall street journal", "barron's",
    "marketwatch", "benzinga", "seeking alpha", "morningstar", "nasdaq",
    "coindesk", "cointelegraph", "the block", "decrypt", "fortune",
    "investor's business daily", "thestreet", "moneycontrol", "city a.m.",
    "the defiant", "bitcoin.com", "yahoo finance", "kitco news", "oilprice.com",
    "mining.com", "reuters business", "wsj",
}

TOPIC_PATTERNS = [
    r"\bfed\b", r"federal reserve", r"\bfomc\b", r"rate (cut|hike|decision)",
    r"\binflation\b", r"\bcpi\b", r"\bpce\b", r"\bgdp\b", r"\bnonfarm\b", r"\bpayrolls?\b",
    r"\brecession\b", r"\bstagflation\b", r"s\s*&?\s*p\s*500",
    r"\bnasdaq\b", r"dow jones", r"\bdax\b", r"\bnikkei\b", r"hang seng", r"\bftse\b",
    r"\bvix\b", r"\bstocks?\b", r"\bshares\b", r"\bequit(y|ies)\b", r"bond yield",
    r"\btreasur(y|ies)\b", r"\byields?\b", r"\bearnings\b", r"\bipo\b", r"\bdividend",
    r"\bmerger\b", r"acquisiti", r"bankruptc", r"\btariffs?\b", r"\bsanctions?\b",
    r"\bbitcoin\b", r"\bbtc\b", r"\bethereum\b", r"\bxrp\b", r"\bsolana\b",
    r"\bstablecoin", r"\bcrypto\b", r"\betfs?\b", r"commodit(y|ies)", r"\bopec\b",
    r"(oil|crude|brent|wti) (price|prices|surge|drop|rally|shock)",
    r"(gold|silver|copper|platinum|palladium) (price|prices|rally|drop|futures|etf|bullion)",
    r"\bhormuz\b", r"central bank", r"\bforex\b", r"\bdollar\b", r"\bdxy\b",
    r"stock market", r"market (cap|sell|crash)", r"\bselloff\b", r"\bhedge fund\b",
    r"private equity", r"hous(e|ing) (price|market)", r"\bmortgage\b",
    r"to (usd|eur|gbp|inr|cny|jpy)", r"\b(coinbase|binance|kraken|robinhood)\b",
    r"\b(market cap|billion|trillion|economy)\b", r"\btax (bill|reform|code)\b",
    r"\bbudget\b", r"\bbailout\b", r"\bsubprime\b", r"\bshort squeeze\b",
    r"\bvaluation\b", r"margin call", r"de-dollar",
]
_COMPILED_TOPIC_PATTERNS = [re.compile(p, re.I) for p in TOPIC_PATTERNS]

STRONG_TOPIC = re.compile(
    r"\b(btc|bitcoin|ethereum|xrp|solana|crypto|coindesk|coinbase|binance|etf"
    r"|nasdaq|s&p ?500|dow jones|nikkei|dax|ftse|federal reserve|fomc|cpi|nonfarm"
    r"|brent crude|gold price|silver price|copper price|gld|slv|gdx|spy|qqq|vix|dxy)\b",
    re.I,
)

# Headline finance terms used to catch Reuters/AP/BBC macro stories whose URL lacks `/business`
HEADLINE_FINANCE_RE = re.compile(
    r"\b(fed|fomc|interest rate|rate cut|rate hike|inflation|cpi|treasury|yield|bond"
    r"|stocks?|shares|wall street|nasdaq|s&p|dow|earnings|revenue|guidance|ipo|dividend"
    r"|tariff|sanctions|opec|brent|crude oil|gold price|silver|bullion|central bank"
    r"|bitcoin|crypto|etf|recession|selloff|margin call|hedge fund|bankruptcy|merger)\b",
    re.I,
)

LISTED_COMPANY = re.compile(
    r"\b(nvidia|nvda|tesla|tsla|apple|aapl|microsoft|msft|alphabet|google|googl"
    r"|amazon|amzn|broadcom|avgo|amd|intel|intc|tsmc|tsm|asml|arm|meta|openai"
    r"|boeing|coinbase|palantir|pltr|super micro|smci|netflix|nflx|jpmorgan"
    r"|goldman|blackrock|spotify|microstrategy|mstr|newmont|nem|barrick)\b",
    re.I,
)

_FILLER = {
    "price", "prices", "to", "of", "in", "on", "for", "the", "a", "is",
    "rate", "rates", "value", "today", "now", "latest", "current", "us",
}
_SAFE_SINGLE_TOKEN_MODIFIERS = {
    "usd", "eur", "gbp", "inr", "cny", "jpy", "stock", "stocks", "share", "shares",
    "etf", "news", "chart", "live", "index", "futures", "spot", "cost", "ratio", "quote",
}
_CANONICAL = {
    "bitcoin": "btc", "ethereum": "eth", "solana": "sol",
    "ripple": "xrp", "dogecoin": "doge", "binance": "bnb",
}


@dataclass(frozen=True)
class TrendArticle:
    title: str
    source: str
    url: str


@dataclass
class TrendEntry:
    geo: str
    keyword: str
    traffic: int
    traffic_raw: str
    pub_date: str
    news: List[TrendArticle] = field(default_factory=list)
    evidence: List[str] = field(default_factory=list)
    aliases: List[str] = field(default_factory=list)
    watchlist_hits: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.keyword.strip()


def is_latin_english(text: str) -> bool:
    """Return True if text uses Latin script + standard English typography/currency punctuation."""
    return not _NON_LATIN_RE.search(text or "")


def parse_traffic(raw: str) -> int:
    text = (raw or "").strip().rstrip("+").replace(",", "")
    if not text:
        return 0
    mult = _MULT.get(text[-1].upper(), 1)
    digits = re.match(r"[\d.]+", text)
    return int(float(digits.group()) * mult) if digits else 0


def _xml_text(node: ET.Element, tag: str) -> str:
    found = node.find(tag)
    return (found.text or "").strip() if found is not None else ""


def parse_rss_xml(xml_text: str, geo: str) -> List[TrendEntry]:
    root = ET.fromstring(xml_text)
    entries: List[TrendEntry] = []
    for item in root.iter("item"):
        news = [
            TrendArticle(
                title=_xml_text(node, f"{{{HT_NS}}}news_item_title"),
                source=_xml_text(node, f"{{{HT_NS}}}news_item_source"),
                url=_xml_text(node, f"{{{HT_NS}}}news_item_url"),
            )
            for node in item.findall(f"{{{HT_NS}}}news_item")
        ]
        raw = _xml_text(item, f"{{{HT_NS}}}approx_traffic")
        entries.append(
            TrendEntry(
                geo=geo,
                keyword=_xml_text(item, "title"),
                traffic=parse_traffic(raw),
                traffic_raw=raw,
                pub_date=_xml_text(item, "pubDate"),
                news=news,
            )
        )
    return entries


def filter_english_articles(entry: TrendEntry) -> None:
    """Keep Latin/English articles without falsely dropping smart quotes or em-dashes."""
    entry.news = [
        item for item in entry.news
        if is_latin_english(item.title) and is_latin_english(item.source)
    ]


def _host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _article_finance_signal(item: TrendArticle) -> Optional[str]:
    parsed = urlparse(item.url)
    host, path = _host_of(item.url), (parsed.path or "").lower()
    hit = next((d for d in FINANCE_HOSTS if host == d or host.endswith("." + d)), None)
    if hit:
        return f"报道源 {hit}"
    if any(part in path for part in FINANCE_PATHS):
        return f"栏目路径 {host}{path}"
    if item.source and item.source.lower() in FINANCE_PUBLISHERS:
        return f"媒体名 {item.source}"
    hl = HEADLINE_FINANCE_RE.search(item.title or "")
    if hl:
        return f"标题语义 '{hl.group()}'"
    return None


def classify_finance(
    entry: TrendEntry,
    watchlist_terms: Optional[Dict[str, str]] = None,
) -> None:
    """Populate entry.evidence & entry.watchlist_hits; non-empty evidence means finance-relevant."""
    kw = entry.keyword or ""
    kw_lower = kw.lower()

    # Check dynamic company watchlist hits (symbol or display_name)
    wl_hits: List[str] = []
    if watchlist_terms:
        for sym, term in watchlist_terms.items():
            if len(sym) >= 2 and re.search(rf"\b{re.escape(sym.lower())}\b", kw_lower):
                wl_hits.append(sym)
            elif term and len(term) >= 4 and term.lower() in kw_lower:
                wl_hits.append(sym)
            else:
                for art in entry.news:
                    t_low = (art.title or "").lower()
                    if len(sym) >= 3 and re.search(rf"\b{re.escape(sym.lower())}\b", t_low):
                        wl_hits.append(sym)
                        break
                    if term and len(term) >= 4 and term.lower() in t_low:
                        wl_hits.append(sym)
                        break
    entry.watchlist_hits = list(dict.fromkeys(wl_hits))

    raw_signals = [_article_finance_signal(item) for item in entry.news]
    signals = [s for s in raw_signals if s]
    strong_source_signals = [s for s in signals if not s.startswith("标题语义")]

    half_needed = max(2, -(-len(entry.news) // 2)) if entry.news else 99
    named = LISTED_COMPANY.search(kw)
    needed = 1 if (named or entry.watchlist_hits) else half_needed

    if entry.watchlist_hits and (signals or named):
        entry.evidence = [f"观察池命中 {', '.join(entry.watchlist_hits)}"] + signals[:2]
    elif STRONG_TOPIC.search(kw):
        entry.evidence = [f"强财经主题 {kw!r}"] + signals[:2]
    elif any(p.search(kw) for p in _COMPILED_TOPIC_PATTERNS):
        entry.evidence = [f"财经关键词 {kw!r}"] + signals[:2]
    elif named and signals:
        entry.evidence = [
            f"上市公司 {named.group()!r}",
            f"{len(signals)}/{len(entry.news)} 篇呈财经特征",
            *signals[:2],
        ]
    elif len(strong_source_signals) >= needed or (len(signals) >= max(2, half_needed)):
        entry.evidence = [
            f"{len(signals)}/{len(entry.news)} 篇呈财经特征",
            *(strong_source_signals[:2] or signals[:2]),
        ]
    else:
        entry.evidence = []


def topic_tokens(keyword: str) -> frozenset[str]:
    tokens = [_CANONICAL.get(t, t) for t in re.findall(r"[a-z0-9$#+]+", (keyword or "").lower())]
    return frozenset(t for t in tokens if t not in _FILLER)


def _should_merge_keys(a: frozenset[str], b: frozenset[str]) -> bool:
    """Safe near-duplicate merge: avoids single generic words (e.g. 'gold', 'oil') swallowing unrelated stories."""
    if not a or not b:
        return False
    if a == b:
        return True
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    if not (small < large):
        return False
    extra = large - small
    if len(small) == 1:
        # Only merge single-token root with pure price/ticker/quote variants (e.g., 'btc' + 'usd' / 'etf')
        return extra.issubset(_SAFE_SINGLE_TOKEN_MODIFIERS)
    return True


def merge_near_duplicates(entries: Sequence[TrendEntry]) -> List[TrendEntry]:
    groups: List[List[TrendEntry]] = []
    for entry in sorted(entries, key=lambda t: -t.traffic):
        key = topic_tokens(entry.keyword)
        for group in groups:
            others = [topic_tokens(m.keyword) for m in group]
            if any(_should_merge_keys(key, o) for o in others):
                group.append(entry)
                break
        else:
            groups.append([entry])

    merged: List[TrendEntry] = []
    for group in groups:
        group.sort(key=lambda t: (-len(t.keyword.split()), -t.traffic))
        lead = group[0]
        loudest = max(group, key=lambda t: t.traffic)
        news: List[TrendArticle] = []
        seen_urls: set[str] = set()
        for m in group:
            for item in m.news:
                if item.url and item.url not in seen_urls:
                    seen_urls.add(item.url)
                    news.append(item)
        merged.append(
            TrendEntry(
                geo=", ".join(dict.fromkeys(m.geo for m in group)),
                keyword=lead.keyword,
                traffic=loudest.traffic,
                traffic_raw=loudest.traffic_raw,
                pub_date=loudest.pub_date,
                news=news,
                evidence=list(dict.fromkeys(e for m in group for e in m.evidence))[:3],
                aliases=list(dict.fromkeys(m.keyword for m in group if m.keyword != lead.keyword)),
                watchlist_hits=list(dict.fromkeys(w for m in group for w in m.watchlist_hits)),
            )
        )
    return sorted(merged, key=lambda t: (0 if t.watchlist_hits else 1, -t.traffic))


def _render_time_cn(raw: str) -> str:
    if not raw:
        return "时间未知"
    try:
        moment = parsedate_to_datetime(raw)
        return f"{raw}（北京 {moment.astimezone(SHANGHAI):%m-%d %H:%M}）"
    except Exception:
        return raw


def render_trends_markdown(
    day: str,
    picked: Sequence[TrendEntry],
    dropped_count: int,
    failures: Sequence[str],
    geos: Sequence[str],
    top: int = 5,
) -> str:
    now_str = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M")
    out = [
        f"# 全球 Google Trends 财经热点日报 · {day}",
        "",
        f"- 生成：{now_str}（北京时间 · NAS 7×24 纯 httpx 引擎）",
        f"- 覆盖市场：{' '.join(geos)}（共 {len(geos)} 个核心金融地域）",
        f"- 命中 **{len(picked)}** 个财经热点（已过滤 {dropped_count} 个非财经热词）",
        "",
    ]
    if failures:
        out += ["## 抓取异常地域", ""] + [f"- {f}" for f in failures] + [""]
    if not picked:
        out += ["## 今日暂无命中财经热词", ""]
    for idx, t in enumerate(picked, 1):
        wl_badge = f" 🎯【观察池命中: {', '.join(t.watchlist_hits)}】" if t.watchlist_hits else ""
        out += [
            f"## {idx}. {t.label}{wl_badge}",
            "",
            f"- 地域：{t.geo} ｜ 搜索量：{t.traffic_raw} ｜ 发布时间：{_render_time_cn(t.pub_date)}",
            f"- 判定依据：{'；'.join(t.evidence)}",
        ]
        if t.aliases:
            out.append(f"- 同义变体：{'、'.join(t.aliases)}")
        out.append("")
        for art in t.news[:top]:
            out.append(f"- **{art.title}** — {art.source or '来源未标'}")
            out.append(f"  {art.url}")
        out.append("")
    return "\n".join(out)


class GoogleTrendsFinanceAdapter(ExternalFeedAdapter):
    """Pure-httpx Google Trends global finance hotspot monitor (zero Chrome, watchlist-aware)."""

    adapter_id = "google_trends_finance"
    display_name = "Google Trends 全球财经热点雷达 (纯 httpx · 11 市场)"
    description = (
        "免浏览器直连 Google Trends 官方 RSS（US/GB/CA/AU/SG/HK/IN/AE/IE/NZ/ZA），"
        "自动过滤非财经噪音、修复英文标点误杀并动态联动观察池标的，赋能秘书早报与舆情催化官。"
    )
    category = "news"

    def __init__(self, feeds_dir: Optional[str | Path] = None, timeout_seconds: float = 10.0) -> None:
        self._override_feeds_dir = Path(feeds_dir) if feeds_dir is not None else None
        self.timeout_seconds = timeout_seconds
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def feeds_dir(self) -> Path:
        return self._override_feeds_dir if self._override_feeds_dir is not None else Path(settings.user_feeds_dir)

    def is_enabled(self) -> bool:
        return True

    def load_latest(self) -> Dict[str, Any]:
        """Load latest cached JSON snapshot from user_feeds/reference/google_trends_latest.json."""
        p = self.feeds_dir / "reference" / "google_trends_latest.json"
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def sync_now(
        self,
        geos: Optional[Sequence[str]] = None,
        watchlist_terms: Optional[Dict[str, str]] = None,
        top_articles: int = 5,
    ) -> Dict[str, Any]:
        """Fetch RSS feeds across core financial geos, classify, merge, and atomically persist snapshot + report."""
        geo_list = [str(g).strip().upper() for g in (geos or DEFAULT_FINANCE_GEOS) if str(g).strip()]
        now_cn = datetime.now(SHANGHAI)
        day = now_cn.strftime("%Y-%m-%d")

        raw_entries: List[TrendEntry] = []
        failures: List[str] = []
        ok_geos: List[str] = []

        with httpx.Client(timeout=self.timeout_seconds, headers=_BROWSER_HEADERS, follow_redirects=True) as client:
            for idx, geo in enumerate(geo_list):
                if idx > 0:
                    time.sleep(0.12)
                fetched_body = None
                last_err = ""
                for attempt in range(2):
                    try:
                        resp = client.get(RSS_URL_TEMPLATE.format(geo=geo))
                        if resp.status_code == 200 and "<item>" in resp.text:
                            fetched_body = resp.text
                            break
                        last_err = f"HTTP {resp.status_code} ({len(resp.text)} bytes)"
                    except Exception as exc:
                        last_err = str(exc)
                    if attempt == 0:
                        time.sleep(0.4)
                if fetched_body is None:
                    failures.append(f"{geo}: {last_err}")
                    continue
                try:
                    parsed = parse_rss_xml(fetched_body, geo)
                    raw_entries.extend(parsed)
                    ok_geos.append(geo)
                except ET.ParseError as exc:
                    failures.append(f"{geo}: XML parse error {exc}")

        if not ok_geos:
            self._last_sync_ok = False
            self._last_sync_ts = datetime.now(timezone.utc).isoformat()
            self._last_error = "; ".join(failures[:5])
            return {
                "ok": False,
                "day": day,
                "error": "所有地域抓取失败（已保留上次有效缓存未清空）",
                "failures": failures,
            }

        latin_entries = [e for e in raw_entries if is_latin_english(e.keyword)]
        for entry in latin_entries:
            filter_english_articles(entry)
            classify_finance(entry, watchlist_terms=watchlist_terms)

        picked_raw = [e for e in latin_entries if e.evidence]
        dropped_cnt = len(latin_entries) - len(picked_raw)
        merged = merge_near_duplicates(picked_raw)

        # Atomic persistence (never destroys previous valid cache on total failure)
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        reports_dir = self.feeds_dir / "reports" / "trends"
        reports_dir.mkdir(parents=True, exist_ok=True)

        md_text = render_trends_markdown(day, merged, dropped_cnt, failures, geo_list, top=top_articles)
        report_path = reports_dir / f"{day}.md"
        _atomic_write_text(report_path, md_text)

        ts_utc = datetime.now(timezone.utc).isoformat()
        snapshot_obj: Dict[str, Any] = {
            "ok": True,
            "day": day,
            "fetched_at": ts_utc,
            "geos_requested": geo_list,
            "geos_succeeded": ok_geos,
            "failures": failures,
            "total_raw_trends": len(raw_entries),
            "dropped_non_finance": dropped_cnt,
            "finance_count": len(merged),
            "watchlist_hit_count": sum(1 for m in merged if m.watchlist_hits),
            "report_path": str(report_path),
            "items": [
                {
                    **asdict(m),
                    "news": [asdict(a) for a in m.news[:top_articles]],
                }
                for m in merged
            ],
        }
        _atomic_write_text(
            ref_dir / "google_trends_latest.json",
            json.dumps(snapshot_obj, ensure_ascii=False, indent=2),
        )

        self._last_sync_ok = True
        self._last_sync_ts = ts_utc
        self._last_error = "; ".join(failures[:3])
        return snapshot_obj

    def status_summary(self) -> Dict[str, Any]:
        latest = self.load_latest()
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "endpoint": "https://trends.google.com/trending/rss?geo={geo}",
            "last_sync_ok": self._last_sync_ok if self._last_sync_ok is not None else bool(latest.get("ok")),
            "last_sync_ts": self._last_sync_ts or latest.get("fetched_at"),
            "last_error": self._last_error,
            "finance_count": latest.get("finance_count", 0),
        }


GOOGLE_TRENDS_ADAPTER = ADAPTER_REGISTRY.register(GoogleTrendsFinanceAdapter())
