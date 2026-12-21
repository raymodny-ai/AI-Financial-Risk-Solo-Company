#!/usr/bin/env python3
"""Merge, repair, clean, and cross-check US macro calendar TSVs against official FRED & TreasuryDirect data.

Outputs (under <workdir>/data/daily_brief/):
  us_calendar_master.tsv  canonical 15-column deduplicated calendar table (strict schema)
  calendar_digest.md      structured Chinese summary for Step 4 interpretation:
                          - Last 30 days high/medium US releases grouped by Inflation / Labor / Growth / Housing & Fiscal
                          - Official FRED 22-series benchmark & cross-check table
                          - Next 10 trading days US macro events + TreasuryDirect auctions/settlements + liquidity overlap dates
                          - Suspect rows, extraction defects, and revision/conflict audit list

Pure Python standard library; zero external dependencies.
"""
import argparse
import calendar
import csv
import datetime as dt
import glob
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))

COLUMNS = [
    "date", "time_utc", "imp", "title_en", "title_zh", "symbol",
    "unit", "actual", "prev", "prevRev", "consensus", "forecast",
    "period", "url", "source",
]

UNIT_TOKENS = {
    "%", "k", "m", "b", "t", "pts", "$", "$t", "$b", "$m", "bcf", "k/pts", "index", "usd",
}
EMPTY_ACTUAL_TOKENS = {
    "", "-", "--", "na", "n/a", "待发布", "未公布", "k", "m", "b", "k®", "m®", "%",
}
IMP_RANK = {"high": 3, "medium": 2, "low": 1, "": 0}

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
INCREMENT_DATE_RE = re.compile(r"increment_(\d{4}-\d{2}-\d{2})")


def resolve_workdir(workdir=None):
    if workdir:
        return os.path.abspath(workdir)
    env_wd = os.environ.get("DAILY_BRIEF_WORKDIR")
    if env_wd:
        return os.path.abspath(env_wd)
    parent = os.path.basename(os.path.dirname(BASE))
    if os.path.basename(BASE) == "daily_brief" and parent == "scripts":
        return os.path.abspath(os.path.join(BASE, "..", ".."))
    return os.path.abspath(os.getcwd())


def _is_url_like(val):
    v = (val or "").strip().lower()
    return (
        v.startswith("/")
        or v.startswith("http")
        or ".gov" in v
        or ".org" in v
        or ".com" in v
        or v.startswith("gamma-")
    )


def _is_unit_like(val):
    return (val or "").strip().lower() in UNIT_TOKENS


def _clean_val(val):
    v = (val or "").strip()
    if v.lower() in ("k", "m", "k®", "m®"):
        return ""
    return v


def _has_real_actual(val):
    v = (val or "").strip()
    return v.lower() not in EMPTY_ACTUAL_TOKENS


def _clean_row_dict(raw_row, default_source):
    r = {k: (raw_row.get(k) or "").strip() for k in COLUMNS}
    r["actual"] = _clean_val(r["actual"])
    r["prev"] = _clean_val(r["prev"])
    r["prevRev"] = _clean_val(r["prevRev"])
    r["consensus"] = _clean_val(r["consensus"])
    r["forecast"] = _clean_val(r["forecast"])
    if not r["source"]:
        r["source"] = default_source
    imp_low = r["imp"].lower()
    if imp_low in ("3", "high"):
        r["imp"] = "high"
    elif imp_low in ("2", "medium", "med"):
        r["imp"] = "medium"
    elif imp_low in ("1", "0", "low"):
        r["imp"] = "low"
    else:
        r["imp"] = ""
    return r


def parse_tsv_file(path, source_label=None):
    """Parse baseline or increment TSV with automatic column-shift repair."""
    fname = os.path.basename(path)
    src_default = source_label or fname
    rows = []
    comments = []
    stats = {"file": fname, "parsed": 0, "repaired": 0, "skipped": 0}
    header = None

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.rstrip("\r\n")
            if not s.strip():
                continue
            if s.lstrip().startswith("#"):
                comments.append(s.lstrip("# ").strip())
                continue

            cols = s.split("\t")
            c0 = cols[0].strip().lower()
            if c0 == "date" and len(cols) >= 5:
                header = [c.strip().lower() for c in cols]
                continue
            if not DATE_RE.match(cols[0].strip()):
                stats["skipped"] += 1
                continue

            # Map columns using header + structural tail anchors
            has_source_hdr = bool(header and "source" in header)
            has_unity_hdr = bool(header and "unity" in header)
            has_unit_hdr = bool(header and "unit" in header)

            # Standard 14-column baseline without source
            if not has_source_hdr and len(cols) == 14 and _is_url_like(cols[13]):
                rec = dict(zip(COLUMNS[:14], cols))
                rec["source"] = src_default
                rows.append(_clean_row_dict(rec, src_default))
                stats["parsed"] += 1
                continue

            # Standard 15-column canonical file
            if len(cols) == 15 and _is_url_like(cols[13]):
                rec = dict(zip(COLUMNS, cols))
                if has_unity_hdr or (header and not has_unit_hdr):
                    stats["repaired"] += 1
                rows.append(_clean_row_dict(rec, src_default))
                stats["parsed"] += 1
                continue

            # Tail-anchored adaptive repair for 14-col no-unit, 16-col unity, or truncated rows
            if len(cols) >= 12 and (has_source_hdr or _is_url_like(cols[-2])):
                source_val = cols[-1]
                url_val = cols[-2]
                period_val = cols[-3]
                head = cols[:6]  # date, time_utc, imp, title_en, title_zh, symbol
                mid = cols[6:-3]
                unit = actual = prev = prev_rev = consensus = forecast = ""

                if len(mid) == 6:
                    unit, actual, prev, prev_rev, consensus, forecast = mid
                elif len(mid) == 5:
                    if not has_unit_hdr and not has_unity_hdr:
                        # Clean 14-col schema without unit (12-10, 12-11, 12-12)
                        actual, prev, prev_rev, consensus, forecast = mid
                    elif _is_unit_like(mid[0]):
                        # Buggy 12-03/12-04 row missing one empty column (usually prevRev)
                        unit, actual, prev, consensus, forecast = mid
                    else:
                        actual, prev, prev_rev, consensus, forecast = mid
                elif len(mid) == 4:
                    if _is_unit_like(mid[0]):
                        unit, actual, prev, forecast = mid
                    else:
                        actual, prev, consensus, forecast = mid
                elif len(mid) > 6:
                    # Extra duplicated unity column (16-col row)
                    if _is_unit_like(mid[0]) and _is_unit_like(mid[1]):
                        unit = mid[1]
                        rest = mid[2:7]
                        while len(rest) < 5:
                            rest.append("")
                        actual, prev, prev_rev, consensus, forecast = rest
                    else:
                        unit, actual, prev, prev_rev, consensus, forecast = mid[:6]
                else:
                    padded = mid + [""] * (6 - len(mid))
                    unit, actual, prev, prev_rev, consensus, forecast = padded[:6]

                rec = {
                    "date": head[0], "time_utc": head[1], "imp": head[2],
                    "title_en": head[3], "title_zh": head[4], "symbol": head[5],
                    "unit": unit, "actual": actual, "prev": prev, "prevRev": prev_rev,
                    "consensus": consensus, "forecast": forecast,
                    "period": period_val, "url": url_val, "source": source_val or src_default,
                }
                rows.append(_clean_row_dict(rec, src_default))
                stats["parsed"] += 1
                if has_unity_hdr or len(cols) != 15:
                    stats["repaired"] += 1
                continue

            stats["skipped"] += 1

    return rows, comments, stats


def canonical_key(row):
    """Build stable deduplication key for a calendar release on a given date."""
    d = row["date"]
    t = row["title_en"].lower()
    # Strip parenthetical reference periods like (Nov), (Dec, Prelim), (wk Nov/28)
    t_clean = re.sub(r"\([^)]*\)", "", t)
    t_clean = re.sub(r"\b(final|prelim|advance|flash|rev|q[1-4]|dec/\d+|nov/\d+|oct/\d+)\b", "", t_clean)
    t_clean = re.sub(r"[^a-z0-9]+", " ", t_clean).strip()

    # Normalize known TE vs hand-written aliases to prevent duplicate lines on same date
    alias_map = [
        ("non farm payrolls", "nfp"),
        ("nonfarm payrolls", "nfp"),
        ("inflation rate yoy", "cpi_yoy"),
        ("cpi yoy", "cpi_yoy"),
        ("inflation rate mom", "cpi_mom"),
        ("cpi mom", "cpi_mom"),
        ("core inflation rate yoy", "core_cpi_yoy"),
        ("core cpi yoy", "core_cpi_yoy"),
        ("core inflation rate mom", "core_cpi_mom"),
        ("core cpi mom", "core_cpi_mom"),
        ("core pce price index mom", "core_pce_mom"),
        ("core pce price index yoy", "core_pce_yoy"),
        ("core pce price index annual change", "core_pce_yoy"),
        ("pce price index yoy", "pce_yoy"),
        ("pce price index annual change", "pce_yoy"),
        ("u michigan consumer sentiment", "umich_sentiment"),
        ("u michigan sentiment", "umich_sentiment"),
        ("michigan consumer sentiment", "umich_sentiment"),
        ("fed interest rate decision", "fomc_rate"),
        ("initial jobless claims", "initial_claims"),
        ("continuing jobless claims", "continuing_claims"),
        ("jobless claims 4 week average", "claims_4wk"),
        ("jobless claims 4 wk avg", "claims_4wk"),
        ("jobless claims 4 week avg", "claims_4wk"),
        ("retail sales mom", "retail_sales_mom"),
        ("gdp growth rate", "gdp_qoq"),
        ("fed balance sheet", "fed_balance_sheet"),
        ("central bank balance sheet", "fed_balance_sheet"),
        ("reserve balances", "reserve_balances"),
        ("monthly budget statement", "monthly_budget"),
        ("challenger hiring cuts", "challenger_cuts"),
        ("challenger job cuts", "challenger_cuts"),
        ("quarterly options expiry", "quarterly_opex"),
    ]
    for prefix, canon in alias_map:
        if t_clean == prefix or t_clean.startswith(prefix + " "):
            return (d, canon)
    return (d, t_clean or row["symbol"].lower() or row["title_zh"][:24])


def apply_cleaning_rules(row, audit):
    """Apply deterministic cleaning rules; returns None if row is an extraction defect."""
    title_low = row["title_en"].lower()
    url_low = row["url"].lower()
    sym_up = row["symbol"].upper()

    # 1. Extraction defect: blank Interest Rate rows (Fed speeches mis-scraped from slug)
    if title_low == "interest rate" and not any(
        _has_real_actual(row[k]) for k in ("actual", "prev", "consensus", "forecast")
    ):
        audit["empty_interest_rate"] += 1
        return None

    # 2. Misnamed U. Michigan Consumer Sentiment
    if (
        ("/consumer-confidence" in url_low and "leading-indicators" not in url_low)
        or sym_up == "CONCCONF"
    ) and "consumer confidence" in title_low and "conference board" not in title_low:
        row["title_en"] = re.sub(
            r"consumer confidence", "U. Michigan Sentiment", row["title_en"], flags=re.IGNORECASE
        )
        if "密歇根" not in row["title_zh"]:
            row["title_zh"] = f"密歇根大学消费者信心（原导出误名 Consumer Confidence；{row['title_zh']}）"
        audit["fixed_umich"] += 1

    # 3. Mark date-estimated ISM / PCE / Monthly Budget rows lacking exact release time
    is_date_guessed = (
        any(k in title_low for k in ("ism ", "pce", "budget"))
        and (not row["time_utc"] or row["time_utc"].endswith("T00:00:00Z") or "推定" in row["source"] or "推定" in row["title_zh"])
    )
    if is_date_guessed and "[日期推定]" not in row["title_zh"]:
        row["title_zh"] = f"{row['title_zh']} [日期推定]".strip()
        audit["date_estimated"].append(f"{row['date']} {row['title_en']}")

    return row


def merge_rows(old, new):
    """Merge newer snapshot into older row without letting blanks overwrite valid actuals."""
    merged = dict(old)
    if IMP_RANK.get(new["imp"], 0) >= IMP_RANK.get(old["imp"], 0):
        merged["imp"] = new["imp"]
    for k in ("time_utc", "title_en", "title_zh", "symbol", "unit", "period", "url", "source"):
        if new[k]:
            # Keep longer informative Chinese description if both exist
            if k == "title_zh" and len(old[k]) > len(new[k]) + 8 and "[日期推定]" not in new[k]:
                continue
            merged[k] = new[k]
    # Actual: never overwrite a real value with empty / pending
    if _has_real_actual(new["actual"]):
        merged["actual"] = new["actual"]
    elif not _has_real_actual(old["actual"]) and new["actual"]:
        merged["actual"] = new["actual"]
    # Consensus / prev / prevRev / forecast: prefer newer non-empty
    for k in ("prev", "prevRev", "consensus", "forecast"):
        if new[k] and new[k].lower() not in ("na", "n/a", "-", "--"):
            merged[k] = new[k]
    return merged


def discover_input_files(root, master_path, append_path=None):
    """Return ordered list of TSV files from oldest baseline to newest increment."""
    files = []
    full_baselines = sorted(glob.glob(os.path.join(root, "us_te_calendar_*_full.tsv")))
    if full_baselines:
        files.extend(full_baselines)
    else:
        legacy = sorted(
            p for p in glob.glob(os.path.join(root, "us_te_calendar_*.tsv"))
            if "increment" not in os.path.basename(p).lower()
        )
        files.extend(legacy)

    increments = glob.glob(os.path.join(root, "us_te_calendar_*increment*.tsv"))

    def _inc_sort_key(p):
        m = INCREMENT_DATE_RE.search(os.path.basename(p))
        return (1, m.group(1)) if m else (0, os.path.basename(p))

    files.extend(sorted(increments, key=_inc_sort_key))

    if os.path.exists(master_path) and os.path.abspath(master_path) not in [os.path.abspath(x) for x in files]:
        files.append(master_path)

    if append_path and os.path.exists(append_path):
        files.append(os.path.abspath(append_path))
    return files


def load_fred_csv(raw_dir, series_id):
    p = os.path.join(raw_dir, f"fred_{series_id}.txt")
    if not os.path.exists(p):
        return []
    pts = []
    with open(p, encoding="utf-8", errors="ignore") as fh:
        for row in list(csv.reader(fh))[1:]:
            if len(row) < 2:
                continue
            try:
                pts.append((dt.date.fromisoformat(row[0]), float(row[1])))
            except ValueError:
                continue
    pts.sort(key=lambda x: x[0])
    return pts


def _find_yoy_base(pts, target_date):
    """Find observation ~12 months prior to target_date."""
    want_y, want_m = target_date.year - 1, target_date.month
    for d, v in pts:
        if d.year == want_y and d.month == want_m:
            return d, v
    return None, None


def build_fred_macro_summary(raw_dir):
    """Compute primary-source official US macro metrics from downloaded FRED CSVs."""
    specs = [
        ("通胀", "CPIAUCSL", "CPI 总体（季调）", "index_pct"),
        ("通胀", "CPILFESL", "核心 CPI（季调）", "index_pct"),
        ("通胀", "PCEPI", "PCE 物价指数", "index_pct"),
        ("通胀", "PCEPILFE", "核心 PCE 物价指数", "index_pct"),
        ("通胀", "PPIFIS", "PPI 最终需求（BLS）", "index_pct"),
        ("就业", "PAYEMS", "非农就业增量（NFP）", "diff_k"),
        ("就业", "UNRATE", "失业率", "pct_level"),
        ("就业", "CES0500000003", "私营平均时薪（AHE）", "index_pct"),
        ("就业", "CIVPART", "劳动参与率", "pct_level"),
        ("就业", "ICSA", "初请失业金（周）", "level_k_raw"),
        ("就业", "CCSA", "续请失业金（周）", "level_k_raw"),
        ("就业", "JTSJOL", "JOLTS 职位空缺", "level_k"),
        ("增长与消费", "A191RL1Q225SBEA", "实际 GDP 环比年化", "pct_level"),
        ("增长与消费", "RSAFS", "零售销售（预估）", "index_pct"),
        ("增长与消费", "INDPRO", "工业生产指数", "index_pct"),
        ("增长与消费", "DGORDER", "耐用品订单", "index_pct"),
        ("增长与消费", "UMCSENT", "密歇根消费者信心（FRED 滞后1月）", "raw_level"),
        ("地产与财政", "HOUST", "新屋开工（年化）", "level_m_from_k"),
        ("地产与财政", "PERMIT", "营建许可（年化）", "level_m_from_k"),
        ("地产与财政", "HSN1F", "新屋销售（年化）", "level_m_from_k"),
        ("地产与财政", "BOPGSTB", "商品与服务贸易差额", "level_b_from_m"),
        ("地产与财政", "MTSDS133FMS", "联邦月度财政预算（MTS）", "level_b_from_m"),
    ]
    rows = []
    for grp, sid, label, mode in specs:
        pts = load_fred_csv(raw_dir, sid)
        if len(pts) < 2:
            continue
        d_cur, v_cur = pts[-1]
        d_prev, v_prev = pts[-2]
        period = d_cur.isoformat() if mode == "level_k_raw" else d_cur.strftime("%Y-%m")
        if sid == "A191RL1Q225SBEA":
            q = (d_cur.month - 1) // 3 + 1
            period = f"{d_cur.year}-Q{q}"

        if mode == "index_pct":
            # Guard against missing intermediate month (e.g., 2025/2026 shutdown gap)
            month_gap = (d_cur.year - d_prev.year) * 12 + (d_cur.month - d_prev.month)
            mom = ((v_cur / v_prev) - 1) * 100 if (v_prev and month_gap == 1) else None
            _, v_yoy = _find_yoy_base(pts, d_cur)
            yoy = ((v_cur / v_yoy) - 1) * 100 if v_yoy else None
            mom_s = f"{mom:+.2f}%" if mom is not None else "缺邻月"
            yoy_s = f"{yoy:+.2f}%" if yoy is not None else "缺基期"
            val_str = f"环比 {mom_s} / 同比 {yoy_s}"
            prev_str = f"指数 {v_cur:,.3f}（前 {v_prev:,.3f}）"
        elif mode == "diff_k":
            diff = v_cur - v_prev
            prev_diff = (pts[-2][1] - pts[-3][1]) if len(pts) >= 3 else None
            val_str = f"{diff:+,.0f}K"
            prev_str = f"前月 {prev_diff:+,.0f}K" if prev_diff is not None else "-"
        elif mode == "pct_level":
            val_str = f"{v_cur:.2f}%"
            prev_str = f"{v_prev:.2f}%"
        elif mode == "level_k_raw":
            val_str = f"{v_cur/1000:,.1f}K"
            prev_str = f"{v_prev/1000:,.1f}K"
        elif mode == "level_k":
            val_str = f"{v_cur:,.0f}K"
            prev_str = f"{v_prev:,.0f}K"
        elif mode == "level_m_from_k":
            val_str = f"{v_cur/1000:.3f}M"
            prev_str = f"{v_prev/1000:.3f}M"
        elif mode == "level_b_from_m":
            val_str = f"${v_cur/1000:+,.1f}B"
            prev_str = f"${v_prev/1000:+,.1f}B"
        else:
            val_str = f"{v_cur:.1f}"
            prev_str = f"{v_prev:.1f}"

        rows.append({
            "group": grp, "series": sid, "label": label,
            "period": period, "value": val_str, "prev": prev_str,
        })
    return rows


def load_treasury_schedule(raw_dir, start_date, end_date):
    """Extract upcoming Treasury auctions and settlement (issueDate) cash drains."""
    raw_items = []
    for fn in ("treasury_upcoming.json", "treasury_auctioned.json"):
        p = os.path.join(raw_dir, fn)
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                raw_items.extend(data)
        except Exception:
            continue

    seen = set()
    auctions = []
    settlements_by_day = {}

    for it in raw_items:
        cusip = (it.get("cusip") or "").strip()
        stype = (it.get("securityType") or "").strip()
        sterm = (it.get("securityTerm") or "").strip()
        issue_s = (it.get("issueDate") or "")[:10]
        auc_s = (it.get("competitiveAuctionCloseDate") or it.get("auctionDate") or "")[:10]
        amt_raw = (it.get("offeringAmount") or "").strip()
        try:
            amt_b = float(amt_raw) / 1e9 if amt_raw else 0.0
        except ValueError:
            amt_b = 0.0
        key = (cusip or f"{stype}:{sterm}:{amt_raw}", issue_s, auc_s)
        if key in seen:
            continue
        seen.add(key)

        is_coupon = stype.lower() in ("note", "bond", "tips", "frn", "cmb") or "tips" in sterm.lower() or (it.get("tips") == "Yes") or (it.get("floatingRate") == "Yes")
        tag = stype
        if it.get("tips") == "Yes":
            tag = "TIPS"
        elif it.get("floatingRate") == "Yes":
            tag = "FRN"
        label = f"{sterm} {tag}".strip()

        if DATE_RE.match(auc_s):
            ad = dt.date.fromisoformat(auc_s)
            if start_date <= ad <= end_date:
                auctions.append({
                    "auction_date": auc_s,
                    "close_time": (it.get("competitiveAuctionCloseTime") or "").strip(),
                    "issue_date": issue_s,
                    "label": label,
                    "amt_b": amt_b,
                    "is_coupon": is_coupon,
                })

        if DATE_RE.match(issue_s):
            sd = dt.date.fromisoformat(issue_s)
            if start_date <= sd <= end_date:
                entry = settlements_by_day.setdefault(issue_s, {"total_b": 0.0, "coupon_b": 0.0, "items": []})
                entry["total_b"] += amt_b
                if is_coupon:
                    entry["coupon_b"] += amt_b
                entry["items"].append(f"{label} (${amt_b:.0f}B)" if amt_b > 0 else label)

    auctions.sort(key=lambda x: (x["auction_date"], not x["is_coupon"], x["label"]))
    return auctions, settlements_by_day


def compute_structural_events(start_date, end_date):
    """Compute OpEx/Quad-Witching, IRS corporate tax dates, and holiday/early-close markers."""
    events = {}

    def _add(d, msg, stress=True):
        if start_date <= d <= end_date:
            events.setdefault(d.isoformat(), []).append((msg, stress))

    cur = dt.date(start_date.year, start_date.month, 1)
    while cur <= end_date:
        y, m = cur.year, cur.month
        # 3rd Friday of month = monthly OpEx (Mar/Jun/Sep/Dec = Quad Witching)
        cal = calendar.monthcalendar(y, m)
        fridays = [wk[calendar.FRIDAY] for wk in cal if wk[calendar.FRIDAY] != 0]
        if len(fridays) >= 3:
            opex = dt.date(y, m, fridays[2])
            if m in (3, 6, 9, 12):
                _add(opex, "季度四巫日 / Quarterly OpEx（股指期权+期货集中到期）", True)
            else:
                _add(opex, "月度期权到期日 / Monthly OpEx", True)

        # IRS Corporate Estimated Tax Days (Apr 15, Jun 15, Sep 15, Dec 15; weekend -> Mon)
        if m in (4, 6, 9, 12):
            tax_d = dt.date(y, m, 15)
            while tax_d.weekday() >= 5:
                tax_d += dt.timedelta(days=1)
            _add(tax_d, "IRS 企业季度预估税缴款截止（TGA 现金抽水）", True)

        # Key year-end / holiday thin-liquidity markers
        if m == 12:
            _add(dt.date(y, 12, 24), "圣诞前夜（NYSE 13:00 ET 半日市，流动性偏薄）", True)
            _add(dt.date(y, 12, 25), "圣诞节（美股休市）", False)
            _add(dt.date(y, 12, 31), "年末结算日（银行资产负债表窗口期 / 回购摩擦高发）", True)
        if m == 1:
            _add(dt.date(y, 1, 1), "元旦（美股休市）", False)

        # Advance 1 month
        cur = dt.date(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1)

    return events


def classify_macro_group(row):
    txt = f"{row['title_en']} {row['title_zh']} {row['url']}".lower()
    if any(k in txt for k in ("cpi", "pce", "ppi", "inflation", "prices", "通胀", "物价", "deflator")):
        return "通胀"
    if any(k in txt for k in ("payroll", "unemployment", "jobless", "claims", "jolts", "vacancies", "earnings", "adp", "challenger", "labor", "employment", "非农", "失业", "初请", "裁员", "就业")):
        return "就业"
    if any(k in txt for k in ("housing", "home sales", "building permits", "nahb", "mortgage", "budget", "trade", "current account", "treasury", "bill", "bond", "tips", "auction", "新屋", "成屋", "预算", "贸易", "国债", "拍卖")):
        return "地产与财政"
    return "增长与消费"


def add_trading_days(start_date, n_days):
    d = start_date
    added = 0
    while added < n_days:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d


def main(argv=None):
    ap = argparse.ArgumentParser(description="Merge/clean US macro calendar TSVs and generate calendar_digest.md.")
    ap.add_argument("--workdir", help="Workspace directory containing us_te_calendar_*.tsv and data/daily_brief/")
    ap.add_argument("--append", help="Optional new increment TSV to validate and merge into master")
    ap.add_argument("--as-of", dest="as_of", help="Reference date YYYY-MM-DD (defaults to brief_data.json as_of_session or today)")
    args = ap.parse_args(argv)

    root = resolve_workdir(args.workdir)
    raw = os.path.join(root, "data", "daily_brief")
    os.makedirs(raw, exist_ok=True)
    master_path = os.path.join(raw, "us_calendar_master.tsv")
    digest_path = os.path.join(raw, "calendar_digest.md")

    # Resolve reference date
    asof = None
    if args.as_of:
        asof = dt.date.fromisoformat(args.as_of)
    else:
        bd_path = os.path.join(raw, "brief_data.json")
        if os.path.exists(bd_path):
            try:
                with open(bd_path, encoding="utf-8") as fh:
                    asof = dt.date.fromisoformat(json.load(fh)["as_of_session"])
            except Exception:
                asof = None
    if asof is None:
        asof = dt.date.today()

    input_files = discover_input_files(root, master_path, args.append)
    audit = {"empty_interest_rate": 0, "fixed_umich": 0, "date_estimated": [], "file_stats": [], "notes": []}
    merged_map = {}

    for fpath in input_files:
        rows, comments, st = parse_tsv_file(fpath)
        audit["file_stats"].append(st)
        for c in comments:
            if any(k in c for k in ("冲突", "存疑", "更正", "偏差")) and not c.startswith("时区口径"):
                if c not in audit["notes"]:
                    audit["notes"].append(c)
        for r in rows:
            cleaned = apply_cleaning_rules(r, audit)
            if cleaned is None:
                continue
            k = canonical_key(cleaned)
            if k in merged_map:
                merged_map[k] = merge_rows(merged_map[k], cleaned)
            else:
                merged_map[k] = cleaned

    master_rows = sorted(
        merged_map.values(),
        key=lambda r: (r["date"], r["time_utc"] or "99:99", -IMP_RANK.get(r["imp"], 0), r["title_en"]),
    )

    # Write strict 15-column canonical master TSV
    with open(master_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\t".join(COLUMNS) + "\n")
        for r in master_rows:
            vals = [r[c].replace("\t", " ").replace("\n", " ").replace("\r", "") for c in COLUMNS]
            fh.write("\t".join(vals) + "\n")

    # Slice last 30 days released (high/medium) and next 10 trading days forward
    past_start = asof - dt.timedelta(days=32)
    forward_end = add_trading_days(asof, 10)
    today_cal = max(asof, dt.date.today())
    if forward_end < add_trading_days(today_cal, 10):
        forward_end = add_trading_days(today_cal, 10)

    released_groups = {"通胀": [], "就业": [], "增长与消费": [], "地产与财政": []}
    forward_rows = []
    for r in master_rows:
        rd = dt.date.fromisoformat(r["date"])
        if past_start <= rd <= today_cal and _has_real_actual(r["actual"]) and r["imp"] in ("high", "medium"):
            released_groups[classify_macro_group(r)].append(r)
        elif asof <= rd <= forward_end and (not _has_real_actual(r["actual"]) or rd >= today_cal):
            if r["imp"] in ("high", "medium") or any(k in r["title_en"].lower() for k in ("fomc", "auction", "bill", "bond", "tips", "opex", "options")):
                forward_rows.append(r)

    fred_rows = build_fred_macro_summary(raw)
    auctions, settlements = load_treasury_schedule(raw, asof, forward_end)
    structural = compute_structural_events(asof, forward_end)

    # Identify liquidity stress overlap dates
    stress_factors = {}
    for r in forward_rows:
        if r["imp"] == "high" and "options expiry" not in r["title_en"].lower():
            stress_factors.setdefault(r["date"], []).append(f"重磅数据: {r['title_en']}")
    for d_str, s_info in settlements.items():
        if s_info["coupon_b"] > 0 or s_info["total_b"] >= 80:
            desc = f"国债缴款总计 ${s_info['total_b']:.0f}B"
            if s_info["coupon_b"] > 0:
                desc += f"（含附息/TIPS ${s_info['coupon_b']:.0f}B）"
            stress_factors.setdefault(d_str, []).append(desc)
    for d_str, evs in structural.items():
        for msg, is_stress in evs:
            if is_stress:
                stress_factors.setdefault(d_str, []).append(msg)

    overlap_dates = sorted(
        [(d_str, facs) for d_str, facs in stress_factors.items() if len(facs) >= 2],
        key=lambda x: x[0],
    )

    # Render calendar_digest.md
    lines = []
    lines.append(f"# 美国宏观数据与财政日历汇总（基准日 {asof} ｜ 运行日 {dt.date.today()}）")
    lines.append("")
    lines.append(
        f"- **主表归并统计**：合并 {len(input_files)} 个历史/增量 TSV → 标准 15 列主表 `{len(master_rows)}` 行"
        f"（已自动修复错列 {sum(s['repaired'] for s in audit['file_stats'])} 行；"
        f"剔除空白 `Interest Rate` 缺陷 {audit['empty_interest_rate']} 行；"
        f"更正密歇根误名 {audit['fixed_umich']} 行）"
    )
    lines.append(f"- **覆盖窗口**：近 1 个月已公布 `{past_start}` ~ `{today_cal}` ｜ 未来 10 个交易日 `{asof}` ~ `{forward_end}`")
    lines.append("")

    lines.append("## 一、FRED 官方一手宏观基准表（冲突时一律以本表/官方为准）")
    if fred_rows:
        lines.append("| 分组 | 序列 | 指标 | 最新观测期 | 官方最新值 | 对比/前值 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for fr in fred_rows:
            lines.append(f"| {fr['group']} | `{fr['series']}` | {fr['label']} | {fr['period']} | {fr['value']} | {fr['prev']} |")
    else:
        lines.append("（尚未检测到 FRED 宏观序列 CSV，请先运行新版 `fetch.py`。）")
    lines.append("")

    lines.append("## 二、近 1 个月美国已公布高/中重要性数据（TE 归并主表）")
    for grp in ("通胀", "就业", "增长与消费", "地产与财政"):
        lines.append(f"### {grp}")
        grows = released_groups[grp]
        if not grows:
            lines.append("- （该分组在近 30 日主表中暂无高/中重要性已公布条目）")
            continue
        lines.append("| 公布日 | 重要度 | 指标原名 | 实际 | 预期 | 前值(修正) | 期别 | 中文/注记 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for r in grows:
            prev_s = f"{r['prev']} (修:{r['prevRev']})" if r["prevRev"] and r["prevRev"] != r["prev"] else r["prev"]
            exp_s = r["consensus"] or r["forecast"] or "-"
            lines.append(
                f"| {r['date']} | {r['imp']} | {r['title_en']} | {r['actual']} | {exp_s} | {prev_s or '-'} | {r['period'] or '-'} | {r['title_zh']} |"
            )
        lines.append("")

    lines.append(f"## 三、未来 10 个交易日日程（{asof} ~ {forward_end}）")
    lines.append("### 1. 高危流动性压力叠加窗口（自动检出）")
    if overlap_dates:
        for d_str, facs in overlap_dates:
            lines.append(f"- **{d_str}**：" + " ＋ ".join(facs))
    else:
        lines.append("- 当前窗口内未检出多因素叠加日。")
    lines.append("")

    lines.append("### 2. 美国财政部国债/TIPS 缴款结算日（TreasuryDirect 官方直拉，TGA 抽水日）")
    if settlements:
        lines.append("| 缴款日(issueDate) | 当日总规模 | 含附息/TIPS | 明细 |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for d_str in sorted(settlements):
            s_info = settlements[d_str]
            tot_s = f"${s_info['total_b']:,.1f}B" if s_info["total_b"] > 0 else "待公布规模"
            cpn_s = f"${s_info['coupon_b']:,.1f}B" if s_info["coupon_b"] > 0 else ("待公布" if s_info["total_b"] == 0 else "$0.0B")
            lines.append(
                f"| {d_str} | {tot_s} | {cpn_s} | {'; '.join(s_info['items'])} |"
            )
    else:
        lines.append("- （未检测到 TreasuryDirect 缓存，请运行新版 `fetch.py`。）")
    lines.append("")

    lines.append("### 3. 即将举行的国债拍卖（TreasuryDirect 官方直拉）")
    if auctions:
        lines.append("| 拍卖日 | 截止(ET) | 品种 | 发行规模 | 缴款日(issueDate) |")
        lines.append("| :--- | :--- | :--- | :--- | :--- |")
        for a in auctions:
            amt_s = f"${a['amt_b']:,.1f}B" if a["amt_b"] > 0 else "-"
            lines.append(f"| {a['auction_date']} | {a['close_time'] or '-'} | {a['label']} | {amt_s} | {a['issue_date'] or '-'} |")
    else:
        lines.append("- 窗口内暂无待拍条目。")
    lines.append("")

    lines.append("### 4. 宏观发布与结构性事件（TE 归并主表 + 期权到期/税期/休市）")
    lines.append("| 日期 | 重要度 | 事件 | 预期/预测 | 前值 | 说明 |")
    lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
    combined_fwd = []
    for r in forward_rows:
        combined_fwd.append((r["date"], r["imp"], r["title_en"], r["consensus"] or r["forecast"] or "-", r["prev"] or "-", r["title_zh"]))
    for d_str, evs in structural.items():
        for msg, is_stress in evs:
            combined_fwd.append((d_str, "high" if is_stress else "medium", "Structural / Market Calendar", "-", "-", msg))
    combined_fwd.sort(key=lambda x: (x[0], -IMP_RANK.get(x[1], 0), x[2]))
    for d_str, imp, name, exp_s, prev_s, zh in combined_fwd:
        lines.append(f"| {d_str} | {imp} | {name} | {exp_s} | {prev_s} | {zh} |")
    lines.append("")

    lines.append("## 四、数据清洗审计与存疑条目（第 4 步必须如实标注）")
    lines.append(f"1. **空白 `Interest Rate` 抽取缺陷**：已自动隔离 `{audit['empty_interest_rate']}` 条（多为美联储官员讲话误归入利率 slug），绝不当作数据。")
    lines.append(f"2. **密歇根消费者信心误名更正**：已自动将 `{audit['fixed_umich']}` 条旧导出 `Consumer Confidence` 更正为 `U. Michigan Sentiment`。")
    if audit["date_estimated"]:
        lines.append(f"3. **日期推定条目**（{len(audit['date_estimated'])} 条）：" + "；".join(sorted(set(audit["date_estimated"]))[:12]))
    lines.append("4. **历史快照人工交叉核验存疑摘录**（请结合 FRED 官方基准表核对）：")
    for n in audit["notes"][-10:]:
        lines.append(f"   - {n}")

    with open(digest_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    # Concise terminal summary
    print(f"CALENDAR_MASTER {master_path} ({len(master_rows)} rows, 15 cols)")
    print(f"CALENDAR_DIGEST {digest_path}")
    print(
        f"AUDIT inputs={len(input_files)} repaired_rows={sum(s['repaired'] for s in audit['file_stats'])} "
        f"dropped_blank_ir={audit['empty_interest_rate']} fixed_umich={audit['fixed_umich']} "
        f"fred_macro={len(fred_rows)} treasury_settle_days={len(settlements)} overlap_days={len(overlap_dates)}"
    )
    if overlap_dates:
        print("OVERLAP_RISK: " + " | ".join(f"{d}: {' + '.join(f)}" for d, f in overlap_dates))
    return 0


if __name__ == "__main__":
    sys.exit(main())
