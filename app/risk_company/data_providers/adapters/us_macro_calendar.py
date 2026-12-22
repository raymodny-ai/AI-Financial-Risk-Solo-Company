"""TradingEconomics US Major Economic Calendar Adapter (Route A · Zero-LLM, Silent Ingest).

Consumes structured US economic release rows captured twice daily (Mon-Fri 08:00 ET pre-market &
17:05 ET post-close) from `https://zh.tradingeconomics.com/calendar` via NAS Chromium CDP,
performs deterministic timezone normalization + official release-window validation, computes
Actual-vs-Consensus surprises and prior revisions (`prevRev`), cross-checks against official
FRED series (authoritative on conflict), writes a canonical 15-column increment TSV, and runs
`daily_brief_engine/calendar_tool.py` to keep `us_calendar_master.tsv` & `calendar_digest.md`
continuously fresh.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter

logger = logging.getLogger(__name__)

ET_TZ = ZoneInfo("America/New_York")
ENGINE_DIR = Path(__file__).resolve().parents[2] / "daily_brief_engine"

TSV_COLUMNS = [
    "date",
    "time_utc",
    "imp",
    "title_en",
    "title_zh",
    "symbol",
    "unit",
    "actual",
    "prev",
    "prevRev",
    "consensus",
    "forecast",
    "period",
    "url",
    "source",
]

IMP_RANK = {"high": 3, "medium": 2, "low": 1, "": 0}

_ACRONYMS = {
    "cb": "CB",
    "cpi": "CPI",
    "pce": "PCE",
    "ppi": "PPI",
    "gdp": "GDP",
    "ism": "ISM",
    "pmi": "PMI",
    "adp": "ADP",
    "fomc": "FOMC",
    "jolts": "JOLTS",
    "eia": "EIA",
    "api": "API",
    "nfib": "NFIB",
    "ny": "NY",
    "us": "US",
    "u.s.": "U.S.",
    "s&p": "S&P",
    "mom": "MoM",
    "yoy": "YoY",
    "qoq": "QoQ",
    "fed": "Fed",
    "nahb": "NAHB",
    "nfp": "NFP",
    "michigan": "Michigan",
}

# Core US indicator metadata: (regex, category, bias_kind, sig_threshold, official_et_hhmm, fred_series, fred_mode)
_INDICATOR_RULES: Tuple[Tuple[re.Pattern[str], str, str, float, Optional[str], Optional[str], str], ...] = (
    (re.compile(r"core\s+(?:inflation|cpi).*(?:mom|m/m)", re.I), "通胀", "inflation", 0.1, "08:30", "CPILFESL", "mom_pct"),
    (re.compile(r"core\s+(?:inflation|cpi).*(?:yoy|y/y)", re.I), "通胀", "inflation", 0.1, "08:30", "CPILFESL", "yoy_pct"),
    (re.compile(r"(?:^|\b)(?:inflation\s+rate|cpi).*(?:mom|m/m)", re.I), "通胀", "inflation", 0.1, "08:30", "CPIAUCSL", "mom_pct"),
    (re.compile(r"(?:^|\b)(?:inflation\s+rate|cpi).*(?:yoy|y/y)", re.I), "通胀", "inflation", 0.1, "08:30", "CPIAUCSL", "yoy_pct"),
    (re.compile(r"core\s+pce.*(?:mom|m/m)", re.I), "通胀", "inflation", 0.1, "08:30", "PCEPILFE", "mom_pct"),
    (re.compile(r"core\s+pce.*(?:yoy|y/y)", re.I), "通胀", "inflation", 0.1, "08:30", "PCEPILFE", "yoy_pct"),
    (re.compile(r"(?:^|\b)pce\s+price.*(?:mom|m/m)", re.I), "通胀", "inflation", 0.1, "08:30", "PCEPI", "mom_pct"),
    (re.compile(r"(?:^|\b)pce\s+price.*(?:yoy|y/y)", re.I), "通胀", "inflation", 0.1, "08:30", "PCEPI", "yoy_pct"),
    (re.compile(r"(?:core\s+)?ppi\b", re.I), "通胀", "inflation", 0.15, "08:30", "PPIFIS", "mom_pct"),
    (re.compile(r"michigan.*inflation\s+expectations", re.I), "通胀", "inflation", 0.2, "10:00", None, ""),
    (re.compile(r"non\s*farm\s+payrolls", re.I), "就业", "growth", 30.0, "08:30", "PAYEMS", "diff_k"),
    (re.compile(r"unemployment\s+rate", re.I), "就业", "labor_claims", 0.1, "08:30", "UNRATE", "level"),
    (re.compile(r"average\s+hourly\s+earnings", re.I), "就业", "inflation", 0.1, "08:30", "CES0500000003", "mom_pct"),
    (re.compile(r"initial\s+jobless\s+claims", re.I), "就业", "labor_claims", 15.0, "08:30", "ICSA", "level_k"),
    (re.compile(r"continuing\s+jobless\s+claims", re.I), "就业", "labor_claims", 30.0, "08:30", "CCSA", "level_k"),
    (re.compile(r"adp\s+employment", re.I), "就业", "growth", 30.0, "08:15", None, ""),
    (re.compile(r"jolts\s+job\s+openings", re.I), "就业", "growth", 0.3, "10:00", "JTSJOL", "level_m"),
    (re.compile(r"ism\s+(?:manufacturing|services|non-manufacturing)\s+pmi", re.I), "增长与消费", "growth", 1.0, "10:00", None, ""),
    (re.compile(r"s&p\s+global.*pmi", re.I), "增长与消费", "growth", 1.0, "09:45", None, ""),
    (re.compile(r"gdp\s+growth\s+rate", re.I), "增长与消费", "growth", 0.3, "08:30", "A191RL1Q225SBEA", "level"),
    (re.compile(r"retail\s+sales", re.I), "增长与消费", "growth", 0.3, "08:30", "RSAFS", "mom_pct"),
    (re.compile(r"durable\s+goods\s+orders", re.I), "增长与消费", "growth", 1.0, "08:30", "DGORDER", "mom_pct"),
    (re.compile(r"personal\s+(?:income|spending)", re.I), "增长与消费", "growth", 0.2, "08:30", None, ""),
    (re.compile(r"cb\s+consumer\s+confidence", re.I), "增长与消费", "growth", 3.0, "10:00", None, ""),
    (re.compile(r"michigan\s+consumer\s+sentiment", re.I), "增长与消费", "growth", 2.0, "10:00", "UMCSENT", "level"),
    (re.compile(r"fomc|fed\s+interest\s+rate|federal\s+funds\s+rate", re.I), "央行政策", "policy", 0.01, "14:00", "DFEDTARU", "level"),
    (re.compile(r"(?:10|20|30)-year\s+(?:note|bond)\s+auction", re.I), "财政与能源", "neutral", 0.05, "13:00", None, ""),
    (re.compile(r"eia\s+crude\s+oil\s+stocks", re.I), "财政与能源", "neutral", 2.0, "10:30", None, ""),
)

_EMPTY_TOKENS = {"", "-", "--", "na", "n/a", "待发布", "未公布"}
_NUM_RE = re.compile(r"([+-]?\d[\d,]*(?:\.\d+)?)\s*(%|K|M|B|T)?", re.I)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_TIME_12H_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*([AP]M)\s*$", re.I)
_TIME_24H_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
_MACRO_NEWS_KW_RE = re.compile(
    r"\b(cpi|pce|ppi|nfp|nonfarm|payroll|unemployment|jobless claims|ism|pmi|gdp|retail sales|fomc|powell|consumer confidence|durable goods)\b|"
    r"消费者信心|核心PCE|核心CPI|非农|初请失业金|失业率|零售销售|耐用品|美联储|议息|会议纪要|制造业PMI|服务业PMI|GDP",
    re.I,
)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def _atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    _atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2))


def format_title_en(raw: str) -> str:
    """Title-case TE lowercase `data-event` while preserving financial acronyms (CB, CPI, PCE, MoM, FOMC)."""
    s = re.sub(r"\s+", " ", str(raw or "").strip())
    if not s:
        return ""
    tokens = s.split(" ")
    out: List[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in _ACRONYMS:
            out.append(_ACRONYMS[low])
        elif "-" in tok:
            parts = []
            for p in tok.split("-"):
                pl = p.lower()
                parts.append(_ACRONYMS[pl] if pl in _ACRONYMS else p.capitalize())
            out.append("-".join(parts))
        else:
            out.append(tok.capitalize())
    return " ".join(out)


def extract_prev_rev(revised_title: str) -> str:
    """Extract numeric previous-before-revision string from `#revised[title]` (e.g. '先前修订自 103.3' -> '103.3')."""
    txt = str(revised_title or "").strip()
    if not txt:
        return ""
    m = _NUM_RE.search(txt)
    if not m:
        return ""
    num_part = m.group(1).replace(",", "")
    unit_part = (m.group(2) or "").upper()
    return f"{num_part}{unit_part}"


def parse_numeric_value(raw: str) -> Tuple[Optional[float], str]:
    """Parse a TE cell value (e.g. '92.2', '0.4%', '245K', '-0.5%') into (float_val, unit_str)."""
    txt = str(raw or "").strip().replace("®", "").strip()
    if txt.lower() in _EMPTY_TOKENS:
        return None, ""
    m = _NUM_RE.search(txt)
    if not m:
        return None, ""
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None, ""
    unit = (m.group(2) or "").upper()
    return val, unit


def infer_unit(*values: str) -> str:
    for v in values:
        _, unit = parse_numeric_value(v)
        if unit:
            return unit
    return ""


def _match_indicator_rule(event_en: str) -> Optional[Tuple[str, str, float, Optional[str], Optional[str], str]]:
    text = str(event_en or "").strip()
    for pat, cat, bias_kind, thr, hhmm, fred_sid, fred_mode in _INDICATOR_RULES:
        if pat.search(text):
            return (cat, bias_kind, thr, hhmm, fred_sid, fred_mode)
    return None


def _parse_hhmm(time_label: str) -> Optional[Tuple[int, int]]:
    s = str(time_label or "").strip()
    if not s:
        return None
    m12 = _TIME_12H_RE.match(s)
    if m12:
        hh = int(m12.group(1))
        mm = int(m12.group(2))
        ampm = m12.group(3).upper()
        if ampm == "AM":
            hh = 0 if hh == 12 else hh
        else:
            hh = 12 if hh == 12 else hh + 12
        return hh, mm
    m24 = _TIME_24H_RE.match(s)
    if m24:
        return int(m24.group(1)), int(m24.group(2))
    return None


def normalize_event_timestamp(
    date_str: str,
    time_label: str,
    source_tz_offset_min: int = 0,
    event_en: str = "",
) -> Dict[str, Any]:
    """Convert TE page date+time under `source_tz_offset_min` to canonical UTC & US ET with official-window check.

    `source_tz_offset_min` follows standard UTC+offset convention (0 for UTC, +480 for Asia/Shanghai, -300 for EST).
    Canonical `date` is aligned to US Eastern release date (e.g. 2026-12-22 12:30 AM CST -> 2026-12-21 11:30 ET).
    """
    clean_date = ""
    m_iso = _ISO_DATE_RE.search(str(date_str or ""))
    if m_iso:
        clean_date = m_iso.group(1)
    else:
        m_dmy = _DMY_DATE_RE.search(str(date_str or ""))
        if m_dmy:
            clean_date = f"{int(m_dmy.group(3)):04d}-{int(m_dmy.group(2)):02d}-{int(m_dmy.group(1)):02d}"

    if not clean_date:
        return {
            "date": "",
            "time_utc": "",
            "time_et": "",
            "time_cst": "",
            "clock_warning": "missing_date",
        }

    hhmm = _parse_hhmm(time_label)
    if hhmm is None:
        return {
            "date": clean_date,
            "time_utc": "",
            "time_et": f"{clean_date} --:-- ET",
            "time_cst": "",
            "clock_warning": None,
        }

    src_tz = timezone(timedelta(minutes=int(source_tz_offset_min)))
    y, mo, d = (int(x) for x in clean_date.split("-"))
    local_dt = datetime(y, mo, d, hhmm[0], hhmm[1], 0, tzinfo=src_tz)
    utc_dt = local_dt.astimezone(timezone.utc)
    et_dt = utc_dt.astimezone(ET_TZ)
    cst_dt = utc_dt.astimezone(ZoneInfo("Asia/Shanghai"))

    clock_warning: Optional[str] = None
    rule = _match_indicator_rule(event_en)
    if rule and rule[3]:
        exp_h, exp_m = (int(x) for x in rule[3].split(":"))
        actual_mins = et_dt.hour * 60 + et_dt.minute
        expected_mins = exp_h * 60 + exp_m
        if abs(actual_mins - expected_mins) > 35:
            clock_warning = (
                f"时钟核验提示：解析得 {et_dt.strftime('%H:%M')} ET，"
                f"与该指标常规官方公布窗 {rule[3]} ET 偏差超过 35 分钟，请核对页面时区。"
            )

    return {
        "date": et_dt.strftime("%Y-%m-%d"),
        "time_utc": utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "time_et": et_dt.strftime("%Y-%m-%d %H:%M ET"),
        "time_cst": cst_dt.strftime("%Y-%m-%d %H:%M CST"),
        "clock_warning": clock_warning,
    }


def compute_event_surprise(
    event_en: str,
    actual: str,
    consensus: str,
    prev: str = "",
    prev_rev: str = "",
) -> Dict[str, Any]:
    """Deterministically compute Actual-vs-Consensus surprise, market bias direction, and prior revision."""
    act_v, act_u = parse_numeric_value(actual)
    con_v, con_u = parse_numeric_value(consensus)
    prev_v, _ = parse_numeric_value(prev)
    rev_v, _ = parse_numeric_value(prev_rev)

    has_actual = act_v is not None
    rule = _match_indicator_rule(event_en)
    category = rule[0] if rule else "其他"
    bias_kind = rule[1] if rule else "neutral"
    sig_thr = rule[2] if rule else 0.5

    surprise_delta: Optional[float] = None
    significant = False
    market_bias = "inline_or_pending"
    surprise_label = "待公布" if not has_actual else "已公布（无预期对比）"

    if act_v is not None and con_v is not None:
        surprise_delta = round(act_v - con_v, 4)
        significant = abs(surprise_delta) >= sig_thr
        u_disp = act_u or con_u
        if abs(surprise_delta) < 1e-9:
            market_bias = "inline"
            surprise_label = f"符合预期 ({actual} vs {consensus})"
        elif bias_kind == "inflation":
            if surprise_delta > 0:
                market_bias = "hawkish_inflation_hot"
                surprise_label = f"通胀超预期偏热 ({surprise_delta:+.2f}{u_disp}，偏鹰)"
            else:
                market_bias = "dovish_inflation_cool"
                surprise_label = f"通胀低于预期回落 ({surprise_delta:+.2f}{u_disp}，偏鸽)"
        elif bias_kind == "labor_claims":
            if surprise_delta > 0:
                market_bias = "labor_cooling"
                surprise_label = f"就业转弱/失业升 ({surprise_delta:+.2f}{u_disp}，衰退警惕)"
            else:
                market_bias = "labor_tight"
                surprise_label = f"就业强于预期 ({surprise_delta:+.2f}{u_disp}，偏鹰)"
        elif bias_kind == "growth":
            if surprise_delta > 0:
                market_bias = "hawkish_or_growth_beat"
                surprise_label = f"景气超预期走强 ({surprise_delta:+.2f}{u_disp})"
            else:
                market_bias = "dovish_or_growth_miss"
                surprise_label = f"景气不及预期走弱 ({surprise_delta:+.2f}{u_disp})"
        elif bias_kind == "policy":
            market_bias = "hawkish_policy" if surprise_delta > 0 else "dovish_policy"
            surprise_label = f"政策偏离预期 ({surprise_delta:+.2f}{u_disp})"
        else:
            market_bias = "beat" if surprise_delta > 0 else "miss"
            surprise_label = f"偏离预期 ({surprise_delta:+.2f}{u_disp})"

    prev_revision_delta: Optional[float] = None
    prev_revision_note = ""
    if prev_v is not None and rev_v is not None and abs(prev_v - rev_v) > 1e-9:
        prev_revision_delta = round(prev_v - rev_v, 4)
        dir_zh = "上修" if prev_revision_delta > 0 else "下修"
        prev_revision_note = f"前值{dir_zh}：{prev_rev} → {prev} ({prev_revision_delta:+.2f})"

    return {
        "category": category,
        "has_actual": has_actual,
        "surprise_delta": surprise_delta,
        "significant": significant,
        "market_bias": market_bias,
        "surprise_label": surprise_label,
        "prev_revision_delta": prev_revision_delta,
        "prev_revision_note": prev_revision_note,
    }


def _read_fred_series_latest(fred_path: Path, mode: str) -> Tuple[Optional[float], str]:
    if not fred_path.exists():
        return None, ""
    pts: List[Tuple[str, float]] = []
    try:
        with fred_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for row in csv.reader(fh):
                if len(row) < 2 or row[0].lower().startswith(("date", "observation")):
                    continue
                v_s = row[1].strip()
                if not v_s or v_s == ".":
                    continue
                try:
                    pts.append((row[0].strip(), float(v_s)))
                except ValueError:
                    continue
    except Exception:
        return None, ""
    if not pts:
        return None, ""

    obs_date, latest = pts[-1]
    if mode == "level":
        return round(latest, 4), obs_date
    if mode == "level_k":
        return round(latest / 1000.0, 2), obs_date
    if mode == "level_m":
        return round(latest / 1000.0, 3), obs_date
    if mode == "diff_k" and len(pts) >= 2:
        return round(latest - pts[-2][1], 2), obs_date
    if mode == "mom_pct" and len(pts) >= 2 and pts[-2][1] != 0:
        return round((latest / pts[-2][1] - 1.0) * 100.0, 2), obs_date
    if mode == "yoy_pct" and len(pts) >= 13 and pts[-13][1] != 0:
        return round((latest / pts[-13][1] - 1.0) * 100.0, 2), obs_date
    return round(latest, 4), obs_date


def crosscheck_events_with_fred(
    events: Sequence[Dict[str, Any]],
    fred_raw_dir: Path,
) -> List[Dict[str, Any]]:
    """Cross-check released TE US events against official FRED CSVs; official FRED wins on conflict."""
    results: List[Dict[str, Any]] = []
    for ev in events:
        title_en = str(ev.get("title_en") or ev.get("event") or "")
        actual_raw = str(ev.get("actual") or "").strip()
        te_val, _ = parse_numeric_value(actual_raw)
        rule = _match_indicator_rule(title_en)
        if te_val is None or not rule or not rule[4]:
            continue
        fred_sid, fred_mode = rule[4], rule[5]
        fred_val, obs_date = _read_fred_series_latest(fred_raw_dir / f"fred_{fred_sid}.txt", fred_mode)
        if fred_val is None:
            continue
        # Tolerance accounts for rounding (e.g. 0.15pp for %/rates, 5K for weekly claims)
        tol = 5.0 if fred_mode in ("level_k", "diff_k") else 0.15
        conflict = abs(te_val - fred_val) > tol
        note = (
            f"[CONFLICT] TE={actual_raw} vs 官方 FRED `{fred_sid}` ({obs_date})={fred_val}（冲突一律以官方/FRED 为准）"
            if conflict
            else f"与官方 FRED `{fred_sid}` ({obs_date}={fred_val}) 口径一致"
        )
        results.append(
            {
                "data_id": str(ev.get("data_id") or ""),
                "date": str(ev.get("date") or ""),
                "title_en": title_en,
                "fred_series": fred_sid,
                "fred_obs_date": obs_date,
                "fred_value": fred_val,
                "te_raw": actual_raw,
                "te_value": te_val,
                "conflict": conflict,
                "authoritative": "FRED_OFFICIAL",
                "note": note,
            }
        )
    return results


class _TeCalendarHtmlParser(HTMLParser):
    """Depth-aware HTML parser for TradingEconomics `#calendar` table (ignores nested US flag inner tables)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_target_tr = False
        self.tr_depth = 0
        self.td_index = -1
        self.td_depth = 0
        self.cur_row: Optional[Dict[str, Any]] = None
        self.rows: List[Dict[str, Any]] = []

        self.in_date_hdr = False
        self.cur_date_hdr = ""
        self.hdr_buf: List[str] = []

        # Active inner capture target inside current top-level US <tr>
        self._cap_stack: List[str] = []
        self._td3_span_captured = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()

        if t == "th" and not self.in_target_tr:
            self.in_date_hdr = True
            self.hdr_buf = []
            return

        if t == "tr":
            if self.in_target_tr:
                self.tr_depth += 1
                return
            data_id = attr_map.get("data-id", "").strip()
            country = attr_map.get("data-country", "").strip().lower()
            if data_id and country == "united states":
                self.in_target_tr = True
                self.tr_depth = 1
                self.td_index = -1
                self.td_depth = 0
                self._cap_stack = []
                self._td3_span_captured = False
                self.cur_row = {
                    "data_id": data_id,
                    "country": country,
                    "event": attr_map.get("data-event", "").strip(),
                    "category": attr_map.get("data-category", "").strip(),
                    "symbol": attr_map.get("data-symbol", "").strip(),
                    "url": attr_map.get("data-url", "").strip(),
                    "date_hdr": self.cur_date_hdr,
                    "date_cell_class": "",
                    "imp_class": "",
                    "time_text": "",
                    "title_zh": "",
                    "period": "",
                    "actual": "",
                    "prev": "",
                    "prev_rev_title": "",
                    "consensus": "",
                    "forecast": "",
                }
            return

        if not self.in_target_tr or self.cur_row is None:
            return

        if t == "td":
            self.td_depth += 1
            if self.tr_depth == 1 and self.td_depth == 1:
                self.td_index += 1
                if self.td_index == 0:
                    self.cur_row["date_cell_class"] = attr_map.get("class", "")
            return

        if self.tr_depth != 1:
            return

        cls = attr_map.get("class", "")
        el_id = attr_map.get("id", "").lower()

        if t == "span" and "calendar-date-" in cls:
            self.cur_row["imp_class"] = cls
            self._cap_stack.append("time_text")
        elif t == "a" and "calendar-event" in cls:
            if not self.cur_row["url"] and attr_map.get("href"):
                self.cur_row["url"] = attr_map["href"].strip()
            self._cap_stack.append("title_zh")
        elif t == "span" and "calendar-reference" in cls:
            self._cap_stack.append("period")
        elif t == "span" and self.td_index == 2 and not self._td3_span_captured and "calendar-reference" not in cls:
            self._td3_span_captured = True
            self._cap_stack.append("title_zh_fallback")
        elif el_id == "actual":
            self._cap_stack.append("actual")
        elif el_id == "previous":
            self._cap_stack.append("prev")
        elif el_id == "revised":
            title_attr = attr_map.get("title", "").strip()
            if title_attr:
                self.cur_row["prev_rev_title"] = title_attr
            self._cap_stack.append("_ignore")
        elif el_id == "consensus":
            self._cap_stack.append("consensus")
        elif el_id == "forecast":
            self._cap_stack.append("forecast")
        else:
            self._cap_stack.append("")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "th" and self.in_date_hdr:
            self.in_date_hdr = False
            txt = " ".join("".join(self.hdr_buf).split())
            if _DMY_DATE_RE.search(txt) or _ISO_DATE_RE.search(txt):
                self.cur_date_hdr = txt
            return

        if not self.in_target_tr:
            return

        if t == "tr":
            self.tr_depth -= 1
            if self.tr_depth <= 0:
                if self.cur_row is not None:
                    self.rows.append(self.cur_row)
                self.cur_row = None
                self.in_target_tr = False
                self._cap_stack = []
            return

        if t == "td":
            self.td_depth = max(0, self.td_depth - 1)
            return

        if self.tr_depth == 1 and self._cap_stack:
            self._cap_stack.pop()

    def handle_data(self, data: str) -> None:
        if self.in_date_hdr:
            self.hdr_buf.append(data)
            return
        if not self.in_target_tr or self.cur_row is None or not self._cap_stack:
            return
        target = next((x for x in reversed(self._cap_stack) if x), "")
        if not target or target == "_ignore":
            return
        if target == "title_zh_fallback":
            if not self.cur_row["title_zh"]:
                self.cur_row["title_zh"] += data
        else:
            self.cur_row[target] += data


def _map_importance(raw_imp: str, imp_class: str = "") -> str:
    low = str(raw_imp or "").strip().lower()
    if low in ("high", "3"):
        return "high"
    if low in ("medium", "med", "2"):
        return "medium"
    if low in ("low", "1", "0"):
        return "low"
    m = re.search(r"calendar-date-(\d)", str(imp_class or ""))
    if m:
        return {"3": "high", "2": "medium", "1": "low"}.get(m.group(1), "low")
    return "low"


def normalize_te_row(
    raw: Dict[str, Any],
    source_tz_offset_min: int = 0,
    source_tag: str = "",
) -> Dict[str, Any]:
    """Normalize either an HTML-parsed row or a Chromium CDP JSON row into canonical schema."""
    data_id = str(raw.get("data_id") or raw.get("id") or "").strip()
    event_raw = str(raw.get("event") or raw.get("title_en") or "").strip()
    title_en = raw.get("title_en") if (raw.get("title_en") and raw.get("title_en") != event_raw.lower()) else format_title_en(event_raw)
    title_zh = re.sub(r"\s+", " ", str(raw.get("title_zh") or "").strip())
    period = re.sub(r"\s+", " ", str(raw.get("period") or "").strip())

    # Strip trailing period token if it got appended into title_zh
    if period and title_zh.endswith(period):
        title_zh = title_zh[: -len(period)].strip()

    imp = _map_importance(str(raw.get("imp") or ""), str(raw.get("imp_class") or raw.get("impCls") or ""))

    date_candidate = str(raw.get("date") or raw.get("date_cell_class") or raw.get("date_hdr") or "")
    time_label = str(raw.get("time_text") or raw.get("time") or "").strip()
    if raw.get("time_utc") and raw.get("date") and not time_label:
        # Already normalized ISO timestamp
        ts_info = {
            "date": str(raw["date"])[:10],
            "time_utc": str(raw["time_utc"]),
            "time_et": str(raw.get("time_et") or ""),
            "time_cst": str(raw.get("time_cst") or ""),
            "clock_warning": raw.get("clock_warning"),
        }
        if not ts_info["time_et"] and ts_info["time_utc"]:
            try:
                u_dt = datetime.fromisoformat(ts_info["time_utc"].replace("Z", "+00:00"))
                ts_info["time_et"] = u_dt.astimezone(ET_TZ).strftime("%Y-%m-%d %H:%M ET")
                ts_info["time_cst"] = u_dt.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M CST")
            except Exception:
                pass
    else:
        ts_info = normalize_event_timestamp(
            date_str=date_candidate,
            time_label=time_label,
            source_tz_offset_min=source_tz_offset_min,
            event_en=title_en,
        )

    actual = re.sub(r"\s+", " ", str(raw.get("actual") or "").replace("®", "")).strip()
    prev = re.sub(r"\s+", " ", str(raw.get("prev") or raw.get("previous") or "").replace("®", "")).strip()
    prev_rev = str(raw.get("prevRev") or "").strip() or extract_prev_rev(
        str(raw.get("prev_rev_title") or raw.get("prevTitle") or "")
    )
    consensus = re.sub(r"\s+", " ", str(raw.get("consensus") or "").replace("®", "")).strip()
    forecast = re.sub(r"\s+", " ", str(raw.get("forecast") or "").replace("®", "")).strip()
    unit = str(raw.get("unit") or "").strip() or infer_unit(actual, consensus, prev, forecast)

    surprise = compute_event_surprise(
        event_en=title_en,
        actual=actual,
        consensus=consensus,
        prev=prev,
        prev_rev=prev_rev,
    )

    return {
        "data_id": data_id,
        "date": ts_info["date"],
        "time_utc": ts_info["time_utc"],
        "time_et": ts_info["time_et"],
        "time_cst": ts_info["time_cst"],
        "clock_warning": ts_info["clock_warning"],
        "imp": imp,
        "title_en": title_en,
        "title_zh": title_zh,
        "symbol": str(raw.get("symbol") or "").strip(),
        "unit": unit,
        "actual": actual,
        "prev": prev,
        "prevRev": prev_rev,
        "consensus": consensus,
        "forecast": forecast,
        "period": period,
        "url": str(raw.get("url") or "").strip(),
        "source": str(raw.get("source") or source_tag or "te-calendar").strip(),
        **surprise,
    }


def parse_te_table_html(html: str, source_tz_offset_min: int = 0) -> List[Dict[str, Any]]:
    """Parse raw TradingEconomics calendar HTML and return normalized US event dicts."""
    parser = _TeCalendarHtmlParser()
    parser.feed(html or "")
    parser.close()
    return [normalize_te_row(r, source_tz_offset_min=source_tz_offset_min) for r in parser.rows]


class UsMacroCalendarAdapter(ExternalFeedAdapter):
    """TradingEconomics US major economic calendar ingest, Surprise analysis & FRED cross-check adapter."""

    adapter_id = "us_macro_calendar_te"
    display_name = "美国主要经济数据日历监测（TradingEconomics · 盘前/盘后双采）"

    def __init__(self, feeds_dir: Optional[str | Path] = None):
        self.feeds_dir = Path(feeds_dir) if feeds_dir is not None else Path(settings.user_feeds_dir)
        self.store_dir = self.feeds_dir / "macro_calendar"
        self.state_path = self.store_dir / "us_macro_calendar_state.json"
        self.daily_brief_workdir = self.feeds_dir / "daily_brief_workdir"
        self.daily_brief_raw_dir = self.daily_brief_workdir / "data" / "daily_brief"

    def is_enabled(self) -> bool:
        return True

    def load_latest(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return {
                "ok": False,
                "status": "NO_DATA",
                "events": [],
                "fred_crosscheck": [],
                "fallback_news": [],
                "error": "尚未采集 TradingEconomics 美国经济日历（工作日 08:00 ET / 17:05 ET 自动同步）",
            }
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "status": "ERROR", "events": [], "error": str(exc)}

    def status_summary(self) -> Dict[str, Any]:
        data = self.load_latest()
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "enabled": True,
            "ok": bool(data.get("ok")),
            "status": data.get("status") or ("OK" if data.get("ok") else "NO_DATA"),
            "last_synced_at": data.get("fetched_at_utc"),
            "last_slot": data.get("slot"),
            "us_events_count": len(data.get("events") or []),
            "released_count": data.get("released_count", 0),
            "fred_conflicts_count": len([c for c in (data.get("fred_crosscheck") or []) if c.get("conflict")]),
            "schedule": "Mon-Fri 08:00 ET (盘前排期与预期) & 17:05 ET (收市后实值与偏差)",
        }

    def scan_breaking_news_fallback(self, limit: int = 8) -> List[Dict[str, Any]]:
        """Fallback scan against local 5-source CapitalMarketNews cache when TE is blocked/unavailable."""
        news_path = self.feeds_dir / "capital_news" / "latest_news.json"
        if not news_path.exists():
            return []
        try:
            payload = json.loads(news_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        hits: List[Dict[str, Any]] = []
        for it in payload.get("items") or []:
            blob = f"{it.get('headline', '')} {it.get('summary', '')}"
            if _MACRO_NEWS_KW_RE.search(blob):
                hits.append(
                    {
                        "source": it.get("source"),
                        "headline": it.get("headline"),
                        "summary": it.get("summary"),
                        "published_at": it.get("published_at"),
                        "url": it.get("url") or "",
                    }
                )
                if len(hits) >= limit:
                    break
        return hits

    def _write_increment_tsv(self, events: Sequence[Dict[str, Any]], day_et: str, slot: str) -> Path:
        self.daily_brief_workdir.mkdir(parents=True, exist_ok=True)
        tsv_path = self.daily_brief_workdir / f"us_te_calendar_2026-11-28_increment_{day_et}.tsv"
        lines = [
            f"# 自动增量快照：抓取自 zh.tradingeconomics.com/calendar (TZ=UTC, slot={slot}, day_et={day_et})",
            "# schema: " + " ".join(TSV_COLUMNS),
            "\t".join(TSV_COLUMNS),
        ]
        for ev in events:
            row_vals = [str(ev.get(col) or "").replace("\t", " ").replace("\n", " ").strip() for col in TSV_COLUMNS]
            lines.append("\t".join(row_vals))
        _atomic_write_text(tsv_path, "\n".join(lines) + "\n")
        return tsv_path

    def _run_calendar_tool(self) -> Tuple[bool, str]:
        script = ENGINE_DIR / "calendar_tool.py"
        if not script.exists():
            return False, f"calendar_tool.py missing: {script}"
        try:
            proc = subprocess.run(
                [sys.executable, str(script), "--workdir", str(self.daily_brief_workdir)],
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            ok = proc.returncode == 0
            out = (proc.stdout or proc.stderr or "").strip()
            return ok, out[:600]
        except Exception as exc:
            return False, str(exc)

    def ingest_te_rows(
        self,
        rows: Sequence[Dict[str, Any]],
        slot: str = "manual",
        fetched_at_utc: Optional[datetime | str] = None,
        source_tz_offset_min: int = 0,
        status: str = "ok",
        error: Optional[str] = None,
        source_url: str = "https://zh.tradingeconomics.com/calendar",
    ) -> Dict[str, Any]:
        """Silently normalize, archive, merge via calendar_tool.py, and cross-check TE US macro events."""
        if isinstance(fetched_at_utc, str) and fetched_at_utc.strip():
            now_u = datetime.fromisoformat(fetched_at_utc.strip().replace("Z", "+00:00"))
        elif isinstance(fetched_at_utc, datetime):
            now_u = fetched_at_utc.astimezone(timezone.utc)
        else:
            now_u = datetime.now(timezone.utc)
        now_et = now_u.astimezone(ET_TZ)
        day_et = now_et.strftime("%Y-%m-%d")
        ts_iso = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")

        prev_state = self.load_latest()
        prev_seen_released = set(prev_state.get("seen_released_keys") or [])

        # Graceful anti-bot / blocked fallback (never bypass challenges; keep previous valid rows intact)
        if str(status or "ok").lower() in ("blocked_or_captcha", "error", "timeout"):
            fallback_news = self.scan_breaking_news_fallback(limit=8)
            degraded_state = {
                "ok": False,
                "status": "TE_MANUAL_CHECK",
                "silent_mode": True,
                "fallback_used": True,
                "slot": slot,
                "day_et": day_et,
                "fetched_at_utc": ts_iso,
                "source_url": source_url,
                "error": error or "TradingEconomics page returned captcha/error; fell back to news & FRED.",
                "events": prev_state.get("events") or [],
                "fred_crosscheck": prev_state.get("fred_crosscheck") or [],
                "seen_released_keys": sorted(prev_seen_released),
                "fallback_news": fallback_news,
            }
            _atomic_write_json(self.state_path, degraded_state)
            return degraded_state

        source_tag = f"te-calendar-{day_et}"
        normalized: List[Dict[str, Any]] = []
        seen_ids = set()
        for raw in rows or []:
            if not isinstance(raw, dict):
                continue
            ctry = str(raw.get("country") or "united states").strip().lower()
            if ctry and ctry not in ("united states", "us", "usa"):
                continue
            ev = normalize_te_row(raw, source_tz_offset_min=source_tz_offset_min, source_tag=source_tag)
            if not ev["date"] or not ev["title_en"]:
                continue
            dedup_key = ev["data_id"] or f"{ev['date']}|{ev['time_utc']}|{ev['title_en'].lower()}"
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)
            normalized.append(ev)

        normalized.sort(key=lambda e: (e["date"], e["time_utc"], -IMP_RANK.get(e["imp"], 0), e["title_en"]))

        # Track newly released events idempotently (no duplicate reporting)
        newly_released: List[Dict[str, Any]] = []
        released_events: List[Dict[str, Any]] = []
        updated_seen_released = set(prev_seen_released)
        for ev in normalized:
            if ev["has_actual"]:
                released_events.append(ev)
                rkey = f"{ev['data_id'] or ev['title_en'].lower()}|{ev['date']}|{ev['actual']}"
                if rkey not in updated_seen_released:
                    updated_seen_released.add(rkey)
                    newly_released.append(ev)

        tsv_path = self._write_increment_tsv(normalized, day_et=day_et, slot=slot)
        cal_ok, cal_out = self._run_calendar_tool()
        fred_checks = crosscheck_events_with_fred(released_events, fred_raw_dir=self.daily_brief_raw_dir)
        conflicts = [c for c in fred_checks if c.get("conflict")]

        # Attach FRED crosscheck note directly onto matching event dicts for easy downstream reading
        chk_by_id = {c["data_id"]: c for c in fred_checks if c.get("data_id")}
        for ev in normalized:
            c = chk_by_id.get(ev.get("data_id") or "")
            if c:
                ev["fred_crosscheck"] = c

        state_payload: Dict[str, Any] = {
            "ok": True,
            "status": "OK",
            "silent_mode": True,
            "fallback_used": False,
            "slot": slot,
            "day_et": day_et,
            "fetched_at_utc": ts_iso,
            "source_url": source_url,
            "us_rows_ingested": len(normalized),
            "high_count": sum(1 for e in normalized if e["imp"] == "high"),
            "medium_count": sum(1 for e in normalized if e["imp"] == "medium"),
            "released_count": len(released_events),
            "newly_released_count": len(newly_released),
            "significant_surprises_count": sum(1 for e in released_events if e.get("significant")),
            "fred_conflicts_count": len(conflicts),
            "tsv_path": str(tsv_path),
            "calendar_tool_ok": cal_ok,
            "calendar_tool_summary": cal_out,
            "events": normalized,
            "newly_released": newly_released,
            "fred_crosscheck": fred_checks,
            "seen_released_keys": sorted(updated_seen_released)[-500:],
            "fallback_news": [],
        }
        _atomic_write_json(self.state_path, state_payload)
        return state_payload

    def get_scoped_view(
        self,
        scope: str = "today",
        importance: str = "medium",
        as_of_date: Optional[str] = None,
        include_fred_crosscheck: bool = True,
    ) -> Dict[str, Any]:
        """Return compact role-scoped calendar slice for MCP #23 and Secretary briefings."""
        data = self.load_latest()
        clean_scope = str(scope or "today").strip().lower()
        if clean_scope not in ("today", "upcoming_10d", "surprises", "all"):
            clean_scope = "today"
        min_rank = {"high": 3, "medium": 2, "all": 1}.get(str(importance or "medium").strip().lower(), 2)

        ref_day = str(as_of_date or data.get("day_et") or datetime.now(ET_TZ).strftime("%Y-%m-%d"))[:10]
        try:
            ref_d = date.fromisoformat(ref_day)
        except ValueError:
            ref_d = datetime.now(ET_TZ).date()
            ref_day = ref_d.isoformat()
        fwd_end = (ref_d + timedelta(days=14)).isoformat()

        all_events = [e for e in (data.get("events") or []) if IMP_RANK.get(str(e.get("imp") or ""), 0) >= min_rank]
        if clean_scope == "today":
            selected = [e for e in all_events if e.get("date") == ref_day]
        elif clean_scope == "upcoming_10d":
            selected = [e for e in all_events if ref_day <= str(e.get("date") or "") <= fwd_end]
        elif clean_scope == "surprises":
            selected = [
                e
                for e in all_events
                if e.get("has_actual") and (e.get("significant") or e.get("prev_revision_note") or e.get("imp") == "high")
            ]
        else:
            selected = all_events

        out: Dict[str, Any] = {
            "ok": bool(data.get("ok")),
            "status": data.get("status") or ("OK" if data.get("ok") else "NO_DATA"),
            "scope": clean_scope,
            "importance_min": importance,
            "as_of_date": ref_day,
            "fetched_at_utc": data.get("fetched_at_utc"),
            "slot": data.get("slot"),
            "total_cached_events": len(data.get("events") or []),
            "matched_count": len(selected),
            "events": selected[:40],
            "fallback_used": bool(data.get("fallback_used")),
            "fallback_news": (data.get("fallback_news") or [])[:5],
            "error": data.get("error"),
        }
        if include_fred_crosscheck:
            out["fred_crosscheck"] = data.get("fred_crosscheck") or []
            out["fred_conflicts_count"] = sum(1 for c in out["fred_crosscheck"] if c.get("conflict"))
        return out

    def find_nearby_macro_events(
        self,
        now_utc: Optional[datetime] = None,
        window_minutes: int = 30,
        min_importance: str = "medium",
    ) -> List[Dict[str, Any]]:
        """Find US medium/high economic events within ±`window_minutes` of `now_utc` for Intraday Sentinel attribution."""
        data = self.load_latest()
        events = data.get("events") or []
        if not events:
            return []
        ref_u = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        min_rank = IMP_RANK.get(min_importance, 2)
        window_sec = max(60, int(window_minutes) * 60)
        matched: List[Dict[str, Any]] = []
        for ev in events:
            if IMP_RANK.get(str(ev.get("imp") or ""), 0) < min_rank:
                continue
            t_utc = str(ev.get("time_utc") or "").strip()
            if not t_utc:
                continue
            try:
                ev_dt = datetime.fromisoformat(t_utc.replace("Z", "+00:00"))
            except ValueError:
                continue
            diff_min = round((ref_u - ev_dt).total_seconds() / 60.0, 1)
            if abs(ref_u - ev_dt).total_seconds() <= window_sec:
                matched.append(
                    {
                        "data_id": ev.get("data_id"),
                        "title_en": ev.get("title_en"),
                        "title_zh": ev.get("title_zh"),
                        "imp": ev.get("imp"),
                        "time_et": ev.get("time_et"),
                        "actual": ev.get("actual"),
                        "consensus": ev.get("consensus"),
                        "surprise_label": ev.get("surprise_label"),
                        "minutes_since_release": diff_min,
                    }
                )
        return matched

    def sync_now(self) -> Dict[str, Any]:
        """Read-only status/fallback refresh inside risk-desk container (live Chromium capture runs from NAS collector)."""
        data = self.load_latest()
        if data.get("ok"):
            return data
        fallback_news = self.scan_breaking_news_fallback(limit=8)
        return {
            "ok": False,
            "status": data.get("status") or "AWAITING_COLLECTOR_PUSH",
            "message": "TE 采集由 NAS qoder-desktop 定时脚本（工作日 08:00 ET / 17:05 ET）经 POST /api/v1/risk/calendar/ingest-te 静默推送。",
            "fallback_news": fallback_news,
        }


US_MACRO_CALENDAR_ADAPTER = UsMacroCalendarAdapter()
ADAPTER_REGISTRY.register(US_MACRO_CALENDAR_ADAPTER)
