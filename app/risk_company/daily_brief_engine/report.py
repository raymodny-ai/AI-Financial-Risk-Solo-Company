#!/usr/bin/env python3
"""Render brief_data.json into an HTML report and print it to PDF with headless Chrome/Edge.

Usage:
  report.py                                        -> data-only report (解读 section placeholder)
  report.py --interpret notes.md                   -> injects the agent's written interpretation section
  report.py --workdir /path/to/ws --interpret ...  -> explicit workspace root
Prints the absolute PDF path on the last line so the caller can verify/attach it.
"""
import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))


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


def find_browser():
    env_b = os.environ.get("BRIEF_BROWSER")
    if env_b and os.path.exists(env_b):
        return env_b
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(local_app, r"Google\Chrome\Application\chrome.exe") if local_app else "",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    for cmd_name in (
        "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
        "microsoft-edge", "microsoft-edge-stable", "msedge", "chrome",
    ):
        found = shutil.which(cmd_name)
        if found:
            return found
    return None


def count_pdf_pages(pdf_path):
    try:
        with open(pdf_path, "rb") as fh:
            raw = fh.read()
        return len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))
    except Exception:
        return 0


CSS = """
*{box-sizing:border-box} body{font-family:"Segoe UI","Microsoft YaHei","PingFang SC",Arial,sans-serif;
margin:22px 26px;color:#15171a;font-size:12.5px;line-height:1.45}
h1{font-size:20px;margin:0 0 2px} h2{font-size:14.5px;margin:16px 0 6px;border-bottom:2px solid #1f3a5f;
padding-bottom:3px;color:#1f3a5f} h3{font-size:12.5px;margin:10px 0 4px}
.sub{color:#5b6470;font-size:11px;margin-bottom:10px}
table{border-collapse:collapse;width:100%;margin:5px 0 9px;font-size:11.5px}
th,td{border:1px solid #ccd3da;padding:4px 6px;text-align:right}
th{background:#eef2f6;color:#1f3a5f;text-align:center;font-weight:600}
td:first-child{text-align:left} .neg{color:#b3261e} .pos{color:#1a7f4b}
.kpi{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
.card{border:1px solid #ccd3da;border-radius:5px;padding:6px 9px;min-width:130px;background:#f8fafc}
.card b{display:block;font-size:15px} .card span{font-size:10.5px;color:#5b6470}
img{width:100%;border:1px solid #dde3e9;border-radius:4px;margin:4px 0}
.note{background:#fff8e6;border-left:3px solid #d4a017;padding:6px 9px;font-size:11.5px;margin:8px 0}
.ok{color:#1a7f4b} .bad{color:#b3261e} ul{margin:4px 0 4px 18px} p{margin:5px 0}
.pagebreak{page-break-before:always}
"""


def f(v, nd=2):
    return "-" if v is None else f"{v:,.{nd}f}"


def sf_plain(v, nd=2, unit=""):
    return "-" if v is None else f"{v:+,.{nd}f}{unit}"


def sf(v, nd=2, unit=""):
    if v is None:
        return "-"
    cls = "neg" if v < 0 else "pos"
    return f'<span class="{cls}">{v:+,.{nd}f}{unit}</span>'


def tbl(headers, rows):
    h = "".join(f"<th>{c}</th>" for c in headers)
    b = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{h}</tr>{b}</table>"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render daily market brief HTML and PDF report.")
    ap.add_argument("--workdir", help="Workspace directory containing data/daily_brief/")
    ap.add_argument("--interpret", help="Markdown file with the agent's interpretation section")
    ap.add_argument("--date", help="Override the as-of session date (YYYY-MM-DD)")
    ap.add_argument("--html-only", action="store_true", help="Write HTML only and skip headless browser PDF conversion")
    args = ap.parse_args(argv)

    root = resolve_workdir(args.workdir)
    raw = os.path.join(root, "data", "daily_brief")
    outdir = os.path.join(root, "reports")
    os.makedirs(outdir, exist_ok=True)

    with open(os.path.join(raw, "brief_data.json"), encoding="utf-8") as fh:
        d = json.load(fh)
    asof = args.date or d["as_of_session"]
    yr = asof[:4]
    p, r, gam = d["prices"], d["rates"], d["gamma"]

    # ---- headline cards
    cards = []
    for t, lab in (("NDX", "NDX"), ("GLD", "GLD"), ("VIX", "VIX"), ("BTC", "BTC")):
        if p.get(t):
            cards.append((lab, f(p[t]["close"], 2), f"1日 {sf_plain(p[t].get('chg1'), 2, '%')}"))
    if "NDX" in gam and "net_bs" in gam["NDX"]:
        cards.append(("NDX 净$gamma", f"{gam['NDX']['net_bs']/1e9:+.2f}B", "每 1% 变动"))
        if d.get("combined", {}).get("flip_ndx"):
            cards.append((
                "gamma 翻转位", f"{d['combined']['flip_ndx'][0]:,.0f}",
                f"现价 {gam['NDX']['spot']:,.0f}",
            ))
    cards.append((
        "SOFR−IORB",
        f"{r.get('spread_bp'):+d}bp" if r.get("spread_bp") is not None else "-",
        f"连续 {r.get('run_days')} 日",
    ))
    cards_html = "".join(
        f'<div class="card"><b>{h}</b><span>{v}</span><span> {s}</span></div>'
        for h, v, s in cards
    )

    # ---- price table (52w primary + dynamic YTD)
    prows = []
    for t, lab in (
        ("NDX", "纳斯达克100"), ("SPX", "标普500"), ("RUT", "罗素2000"),
        ("QQQ", "QQQ"), ("GLD", "GLD 黄金"), ("GC", "COMEX 黄金期货"),
        ("SI", "白银"), ("CL", "原油"), ("BTC", "比特币"), ("NVDA", "NVDA"),
    ):
        v = p.get(t)
        if not v:
            continue
        dd_52w = v.get("dd_from_hi_52w", v.get("dd_from_hi"))
        lo_52w = v.get("lo_52w", v.get("lo2026"))
        dd_ytd = v.get("dd_from_hi_ytd")
        ytd_cell = sf(dd_ytd, 1, "%") if (v.get("ytd_days") or 0) >= 5 else "-"
        label_html = f"{lab} <span class='sub'>(截止 {v['date'][5:]})</span>" if v.get("stale") else lab
        prows.append([
            label_html, f(v["close"], 2), sf(v["chg1"], 2, "%"), sf(v["chg5"], 2, "%"),
            sf(v["chg20"], 2, "%"), sf(dd_52w, 1, "%"), f"({f(lo_52w, 0)})",
            ytd_cell, f(v["rv20"], 1),
        ])
    price_tbl = tbl(
        ["标的", "收盘", "1日", "5日", "20日", "距52周高点", "52周低点", f"距{yr}年内高点", "20日年化波动%"],
        prows,
    )

    # ---- rates / liquidity
    hy_52w = r.get("HY_pct_rank_52w")
    hy_ytd = r.get("HY_pct_rank_ytd")
    hy_ytd_days = r.get("HY_ytd_days") or 0
    ytd_yr = r.get("ytd_year") or yr
    if hy_52w is not None:
        hy_desc = f"52周分位 {f(hy_52w, 0)}%（区间 {f(r.get('HY_52w_min'), 2)}–{f(r.get('HY_52w_max'), 2)}）"
        if hy_ytd_days >= 20 and hy_ytd is not None:
            hy_desc += f"；{ytd_yr} 年内分位 {f(hy_ytd, 0)}%（{f(r.get('HY_ytd_min'), 2)}–{f(r.get('HY_ytd_max'), 2)}）"
        elif hy_ytd_days > 0:
            hy_desc += f"；{ytd_yr} 年初样本 {hy_ytd_days} 日（以52周口径为准）"
    else:
        # Backward compatibility if reading older brief_data.json
        hy_legacy = r.get("HY_pct_rank_2026")
        hy_desc = f"分位 {f(hy_legacy, 0)}%"

    rrp = r.get("RRPONTSYD")
    rate_tbl = tbl(
        ["指标", "最新", "近4周变化", "说明"],
        [
            ["SOFR", f(r.get("SOFR"), 3), "-", f"观测日 {r.get('SOFR_date')}"],
            [
                "IORB(利率地板)", f(r.get("IORB"), 3), "-",
                f"目标区间 {f(r['target'][0], 2)}–{f(r['target'][1], 2)}" if r.get("target") else "-",
            ],
            [
                "SOFR − IORB", sf(r.get("spread_bp"), 0, " bp"), "-",
                f"当前连续 {r.get('run_days')} 日高于地板；近120日最长 {r.get('longest_run_days')} 日"
                f"（{r.get('longest_run_start')}~{r.get('longest_run_end')}），峰值 "
                f"{sf(r.get('run_peak_bp'), 0, 'bp')} @ {r.get('run_peak_date')}",
            ],
            [
                "EFFR / ON RRP", f"{f(r.get('EFFR'), 3)} / {f(rrp, 3)}", "-",
                "ON RRP 余额几近枯竭时不再是有效地板；地板应对比 IORB",
            ],
            ["美联储资产 WALCL", f(r.get("WALCL_T"), 3) + " T", sf(r.get("WALCL_chg_4w_B"), 1, " B"), "周均，百万美元折算万亿"],
            ["银行准备金 WRESBAL", f(r.get("WRESBAL_T"), 3) + " T", sf(r.get("WRESBAL_chg_4w_B"), 1, " B"), "与 TGA 反向变动"],
            ["财政部 TGA", f(r.get("TGA_T"), 3) + " T", sf(r.get("TGA_chg_4w_B"), 1, " B"), "TGA 回补=从准备金抽水"],
            ["10Y / 10Y 实际", f"{f(r.get('DGS10'), 2)} / {f(r.get('DFII10'), 2)}", "-", "名义/实际利率"],
            ["2Y / 2s10s / 盈亏平衡", f"{f(r.get('DGS2'), 2)} / {f(r.get('T10Y2Y'), 2)} / {f(r.get('T10YIE'), 2)}", "-", "曲线与通胀预期"],
            ["HY 利差 OAS", f(r.get("HY_OAS"), 2) + " %", "-", hy_desc],
        ],
    )

    spr_rows = [[k, sf(v, 0, "bp")] for k, v in (d["rates"].get("spread_series") or [])][-15:]
    spread_tbl = tbl(["日期", "SOFR−IORB"], spr_rows) if spr_rows else ""

    # ---- gamma
    gtbl = []
    for name in ("NDX", "QQQ", "GLD"):
        v = gam.get(name)
        if not v or "error" in v:
            gtbl.append([name, "计算失败: " + (v or {}).get("error", "?"), "", "", "", ""])
            continue
        fl = ", ".join(f"{x:,.0f}({dd})" for x, dd in v["flips"][:3]) or "网格区间内无翻转"
        gtbl.append([
            name, f(v["spot"], 2), sf(v["net_bs"] / 1e9, 2, "B"),
            f"{v['calls_bs']/1e9:+.2f}B / {v['puts_bs']/1e9:+.2f}B",
            sf(v["net_cboe"] / 1e9, 2, "B"), fl,
        ])
    gamma_tbl = tbl(["链", "现价", "净 $gamma(自算)", "call / put", "CBOE 口径核对", "翻转位"], gtbl)

    walls = ""
    for name, v in gam.items():
        if "put_walls" not in v:
            continue
        oimap = {round(row[0], 2): row for row in v.get("oi_near", [])}
        rows = [
            [
                f"{k:,.0f}", sf(val / 1e9, 2, "B"),
                f(oimap.get(round(k, 2), [0, 0, 0])[1], 0),
                f(oimap.get(round(k, 2), [0, 0, 0])[2], 0),
            ]
            for k, val in v["put_walls"][:8]
        ]
        crows = [
            [
                f"{k:,.0f}", sf(val / 1e9, 2, "B"),
                f(oimap.get(round(k, 2), [0, 0, 0])[1], 0),
                f(oimap.get(round(k, 2), [0, 0, 0])[2], 0),
            ]
            for k, val in v["call_walls"][:5]
        ]
        exps = ", ".join(f"{k} {val/1e9:+.2f}B" for k, val in v["per_expiry"][:5])
        walls += (
            f"<h3>{name} 关键行权价（OI 单位：张）</h3>"
            + tbl(["put 行权价", "put 净gamma", "put OI", "call OI"], rows)
            + tbl(["call 行权价", "call 净gamma", "put OI", "call OI"], crows)
            + f"<div class='sub'>到期日净 gamma 贡献：{exps}</div>"
        )

    comb = d.get("combined", {})
    comb_txt = ""
    if comb:
        comb_txt = (
            f"<p>NDX+QQQ 合并净 $gamma <b>{comb['net']/1e9:+.2f}B</b>"
            f"（比例 NDX/QQQ={f(comb['ratio'], 3)}），"
            f"合并翻转位 QQQ {', '.join('%.2f' % x for x in comb['flip_qqq'])} → "
            f"NDX {', '.join(format(x, ',.0f') for x in comb['flip_ndx'])}</p>"
        )

    corr = d.get("cross", {})
    corr_txt = " ".join(f"{k}={f(v, 2)}" for k, v in corr.items() if v is not None)

    interp_html = (
        "<div class='note'>本节为占位：需要由 agent 依据上面数据写出解读后再运行 "
        "report.py --interpret &lt;file.md&gt;。</div>"
    )
    if args.interpret and os.path.exists(args.interpret):
        with open(args.interpret, encoding="utf-8") as fh:
            md = fh.read()
        try:
            from markdown_it import MarkdownIt
            interp_html = MarkdownIt("js-default").render(md)
        except Exception:
            interp_html = "<pre>" + html.escape(md) + "</pre>"

    snaps = ", ".join(f"{k}:{v.get('chain_ts')}" for k, v in gam.items() if v.get("chain_ts"))
    imgs = ""
    for key, cap in (("chart_returns", "最近 10 个交易日涨跌"), ("chart_gamma", "净 $gamma 随标的水平的剖面")):
        path = d.get(key)
        if path and os.path.exists(path):
            imgs += f"<h3>{cap}</h3><img src='file:///{path.replace(os.sep, '/').lstrip('/')}'/>"

    holiday_badge = ""
    if d.get("session_status") in ("no_new_session", "weekend_carryover"):
        run_d = d.get("run_date_ny") or d["generated"][:10]
        holiday_badge = f" ｜ 休市/非新交易日增量更新（盘面沿用 {asof}，宏观与流动性更新至 {run_d}）"

    doc = f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS}</style></head><body>
<h1>每日市场简报 · {asof}</h1>
<div class="sub">生成时间 {d['generated']} ｜ 股票/商品统计基于最近一个完整交易日（{asof}）收盘数据{holiday_badge}
｜ 期权链快照（CBOE 延迟）：{snaps or '-'} ｜ 宏观序列观测日见表中说明</div>
<div class="kpi">{cards_html}</div>
<h2>1. 价格与波动</h2>
{price_tbl}
<div class="sub">日收益相关性：{corr_txt}</div>
{imgs}
<div class="pagebreak"></div>
<h2>2. 利率与美元流动性</h2>
{rate_tbl}
{spread_tbl}
<h2>3. 期权 gamma 结构</h2>
{gamma_tbl}
{comb_txt}
{walls}
<div class="note">口径说明：净 $gamma = Σ(每张合约 Black-Scholes gamma × 未平仓量 × 100 × 现价² × 1%)，
假设做市商买入 call、卖出 put（行业标准假设，不是观测到的真实持仓），隐含波动率保持不变。
CBOE 口径核对列用同一 OI/乘数算法但取链上自带 gamma（仅 4 位小数），差几个百分点属正常。</div>
<h2>4. 解读与判断</h2>
{interp_html}
<div class="sub" style="margin-top:14px">数据源：CBOE delayed_quotes（期权链）· FRED（利率/资产负债表/信用利差）·
Yahoo Finance（2年日线）。本报告不构成投资建议。</div>
</body></html>"""

    stamp = asof
    hp = os.path.join(outdir, f"daily-brief-{stamp}.html")
    pdf = os.path.join(outdir, f"daily-brief-{stamp}.pdf")
    with open(hp, "w", encoding="utf-8") as fh:
        fh.write(doc)

    if args.html_only:
        print(f"HTML {hp}")
        return 0

    browser = find_browser()
    if not browser:
        print(f"NO_BROWSER: html at {hp}")
        return 1
    html_uri = "file:///" + hp.replace(os.sep, "/").lstrip("/")
    cmd = [
        browser, "--headless=new", "--disable-gpu", "--no-sandbox",
        "--allow-file-access-from-files",
        "--no-pdf-header-footer", f"--print-to-pdf={pdf}",
        "--virtual-time-budget=6000", html_uri,
    ]
    subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if not os.path.exists(pdf) or os.path.getsize(pdf) < 5000:
        print(f"PDF FAIL ({os.path.getsize(pdf) if os.path.exists(pdf) else 0} bytes); html at {hp}")
        return 1
    pages = count_pdf_pages(pdf)
    print(f"HTML {hp}")
    print(f"OK {os.path.getsize(pdf)} bytes ({pages} pages)")
    print(pdf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
