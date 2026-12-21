#!/usr/bin/env python3
"""Turn raw data/daily_brief/ inputs into brief_data.json plus charts, and print a digest.

Outputs (all under <workdir>/data/daily_brief/):
  brief_data.json          every number the report and the interpretation step use
  gamma_profile.png        net dealer $gamma vs level, per chain
  returns.png              last 10 sessions of NDX / GLD / RUT daily moves
Convention: dollar gamma per 1% spot move, dealers assumed long calls / short puts,
implied vol held constant (standard). Nothing here is a published figure.
"""
import argparse
import csv
import datetime as dt
import json
import math
import os
from math import exp, log, sqrt
from zoneinfo import ZoneInfo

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


ROOT = resolve_workdir()
RAW = os.path.join(ROOT, "data", "daily_brief")
SQ2PI = math.sqrt(2 * math.pi)
MINI_PREFIX = ("B1", "R1", "B2", "R2", "M1")  # mini/micro contracts, exclude

YAHOO_FILE = {
    "NDX": "NDX", "SPX": "GSPC", "RUT": "RUT", "VIX": "VIX", "GLD": "GLD",
    "GC": "GCF", "SI": "SIF", "CL": "CLF", "BTC": "BTC", "TNX": "TNX", "FVX": "FVX",
    "NVDA": "NVDA", "SPY": "SPY", "QQQ": "QQQ", "TSLA": "TSLA", "MSFT": "MSFT",
    "DXY": "DX-YNYB",
}


def npdf(x):
    return exp(-0.5 * x * x) / SQ2PI


def bs_gamma(S, K, T, sig):
    if T <= 0 or sig <= 0 or S <= 0:
        return 0.0
    d1 = (log(S / K) + 0.5 * sig * sig * T) / (sig * sqrt(T))
    return npdf(d1) / (S * sig * sqrt(T))


def parse_opt(sym):
    """ROOT + YYMMDD + C/P + 8-digit strike (strike*1000). Root may hold digits."""
    if len(sym) < 16:
        return None
    root, e, cp, st = sym[:-15], sym[-15:-9], sym[-9], sym[-8:]
    if cp not in ("C", "P") or not e.isdigit() or not st.isdigit():
        return None
    try:
        d = dt.date(2000 + int(e[0:2]), int(e[2:4]), int(e[4:6]))
    except ValueError:
        return None
    return root, d, cp, int(st) / 1000.0


def load_chain(name, raw_dir=None):
    rdir = raw_dir or RAW
    with open(os.path.join(rdir, f"opt_{name}.json"), encoding="utf-8") as fh:
        j = json.load(fh)
    d = j["data"]
    spot = d.get("spot_price") or d.get("close")
    ts = j.get("timestamp")
    try:
        asof = dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").date()
    except (TypeError, ValueError):
        asof = dt.date.today()
    opts, skip, roots = [], {"no_oi": 0, "no_iv": 0, "expired": 0, "mini": 0}, {}
    for o in d["options"]:
        p = parse_opt(o["option"])
        if not p:
            continue
        root, expd, cp, K = p
        roots[root] = roots.get(root, 0) + 1
        if root.startswith(MINI_PREFIX):
            skip["mini"] += 1
            continue
        oi = o.get("open_interest") or 0.0
        iv = o.get("iv") or 0.0
        T = (expd - asof).days / 365.0
        if oi <= 0:
            skip["no_oi"] += 1
            continue
        if iv <= 0:
            skip["no_iv"] += 1
            continue
        if T <= 0:
            skip["expired"] += 1
            continue
        opts.append({
            "exp": expd, "T": T, "cp": cp, "K": K, "oi": oi, "iv": iv,
            "cb_gamma": o.get("gamma") or 0.0,
        })
    return spot, ts, asof, opts, skip, roots, len(d["options"])


def dg(g, oi, S, mult=100):
    """gamma per point -> dollars of hedge flow per 1% move in the underlying."""
    return g * oi * mult * S * S * 0.01


def gamma_block(name, raw_dir=None):
    spot, ts, asof, opts, skip, roots, ntot = load_chain(name, raw_dir=raw_dir)
    cs = ps = cbs = pbs = 0.0
    per_exp, per_k, oi_k = {}, {}, {}
    for o in opts:
        gbs = bs_gamma(spot, o["K"], o["T"], o["iv"])
        sign = 1 if o["cp"] == "C" else -1
        if o["cb_gamma"] > 0:
            if sign > 0:
                cs += dg(o["cb_gamma"], o["oi"], spot)
            else:
                ps -= dg(o["cb_gamma"], o["oi"], spot)
        v = sign * dg(gbs, o["oi"], spot)
        cbs += v if sign > 0 else 0
        pbs += v if sign < 0 else 0
        per_exp[o["exp"]] = per_exp.get(o["exp"], 0.0) + v
        per_k[(o["cp"], round(o["K"], 2))] = per_k.get((o["cp"], round(o["K"], 2)), 0.0) + v
        oi_k[(o["cp"], round(o["K"], 2))] = oi_k.get((o["cp"], round(o["K"], 2)), 0.0) + o["oi"]
    net = cbs + pbs

    n, lo_f, hi_f = 301, 0.72, 1.22
    rows = []
    for i in range(n):
        S = spot * lo_f + (spot * hi_f - spot * lo_f) * i / (n - 1)
        c = p = 0.0
        for o in opts:
            g = bs_gamma(S, o["K"], o["T"], o["iv"]) * o["oi"]
            if o["cp"] == "C":
                c += g
            else:
                p += g
        rows.append((S, dg(c, 1.0, S) - dg(p, 1.0, S)))
    flips = []
    for i in range(1, n):
        a, b = rows[i - 1][1], rows[i][1]
        if (a < 0 <= b) or (a >= 0 > b):
            f = rows[i - 1][0] + (rows[i][0] - rows[i - 1][0]) * (0 - a) / (b - a)
            flips.append((round(f, 2), "up" if b > a else "down"))
    walls_p = sorted([(k[1], v) for k, v in per_k.items() if k[0] == "P"], key=lambda x: x[1])[:8]
    walls_c = sorted([(k[1], v) for k, v in per_k.items() if k[0] == "C"], key=lambda x: -x[1])[:5]
    near = []
    for K, _ in walls_p + walls_c:
        if any(abs(K - x[0]) < 1e-6 for x in near):
            continue
        near.append([K, oi_k.get(("P", K), 0.0), oi_k.get(("C", K), 0.0)])
    near.sort(key=lambda x: abs(x[0] - spot))
    return {
        "spot": spot, "chain_ts": ts, "asof": asof.isoformat(), "chain_total": ntot,
        "used": len(opts), "skipped": skip, "roots": roots,
        "net_bs": net, "calls_bs": cbs, "puts_bs": pbs, "net_cboe": cs + ps,
        "calls_cboe": cs, "puts_cboe": ps, "flips": sorted(flips),
        "profile": [[round(r[0], 2), r[1]] for r in rows],
        "put_walls": walls_p, "call_walls": walls_c, "oi_near": near,
        "per_expiry": sorted(per_exp.items(), key=lambda kv: kv[1])[:8],
    }


def load_fred(series, raw_dir=None):
    rdir = raw_dir or RAW
    p = os.path.join(rdir, f"fred_{series}.txt")
    out = {}
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8", errors="ignore") as f:
        for r in list(csv.reader(f))[1:]:
            if len(r) < 2:
                continue
            try:
                out[dt.date.fromisoformat(r[0])] = float(r[1])
            except ValueError:
                continue
    return out


def load_yahoo(tag, raw_dir=None):
    rdir = raw_dir or RAW
    fn = YAHOO_FILE.get(tag, tag.replace("^", "").replace("=", "").replace("-USD", "").replace(".", ""))
    p = os.path.join(rdir, f"yh_{fn}.json")
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as fh:
        payload = json.load(fh)
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        return {}
    r = results[0]
    timestamps = r.get("timestamp") or []
    quotes = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quotes.get("close") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    bars = {}
    for i, t in enumerate(timestamps):
        if i >= len(closes) or closes[i] is None:
            continue
        c = closes[i]
        hi = highs[i] if (i < len(highs) and highs[i] is not None) else c
        lo = lows[i] if (i < len(lows) and lows[i] is not None) else c
        bars[dt.datetime.fromtimestamp(t, dt.timezone.utc).date()] = (c, hi, lo)
    return bars


def nyse_sessions(back_days=500, ref_date=None):
    try:
        import pandas_market_calendars as mcal
        cal = mcal.get_calendar("NYSE")
        end = (ref_date or dt.date.today()) + dt.timedelta(days=1)
        start = end - dt.timedelta(days=back_days)
        return [d.date() for d in cal.schedule(start_date=start, end_date=end).index]
    except Exception:
        return None


def _get_ny_now():
    try:
        return dt.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=-5)))


def resolve_as_of_session(bars, now_et=None, use_mcal=True):
    """Determine most recent COMPLETED US equity trading session in America/New_York time.

    Uses actual completed equity benchmark bars (NDX/SPX/SPY/QQQ) up to the post-close
    cutoff (16:15 ET), so weekends, NYSE holidays, mid-session runs, and non-US machine
    timezones never pick an incomplete or non-trading day even without pandas_market_calendars.
    """
    now_ny = now_et or _get_ny_now()
    today_ny = now_ny.date()
    market_closed_today = (now_ny.hour, now_ny.minute) >= (16, 15)
    cutoff = today_ny if market_closed_today else (today_ny - dt.timedelta(days=1))

    eq_dates = sorted({
        d
        for t in ("NDX", "SPX", "SPY", "QQQ")
        for d in bars.get(t, {})
        if d <= cutoff and d.weekday() < 5
    })
    if eq_dates:
        return eq_dates[-1]

    if use_mcal:
        sessions = nyse_sessions(ref_date=today_ny)
        if sessions:
            valid = [s for s in sessions if s <= cutoff]
            if valid:
                return valid[-1]

    d = cutoff
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def detect_session_status(asof, root, now_et=None):
    """Detect whether the current run has a new US equity close or is a holiday/weekend carryover."""
    now_ny = now_et or _get_ny_now()
    today_ny = now_ny.date()
    existing_pdf = os.path.join(root, "reports", f"daily-brief-{asof.isoformat()}.pdf")
    pdf_exists = os.path.exists(existing_pdf)
    market_closed_today = (now_ny.hour, now_ny.minute) >= (16, 15)

    if pdf_exists and today_ny > asof and (today_ny.weekday() >= 5 or market_closed_today):
        status = "no_new_session"
    elif today_ny.weekday() >= 5:
        status = "weekend_carryover"
    else:
        status = "new_session"

    return {
        "session_status": status,
        "run_date_ny": today_ny.isoformat(),
        "existing_report": existing_pdf if pdf_exists else None,
    }


def pct(a, b):
    return (a / b - 1) * 100 if a and b else None


def pct_rank(sorted_vals, target):
    if not sorted_vals or target is None:
        return None
    if len(sorted_vals) == 1:
        return 50.0
    below = sum(1 for x in sorted_vals if x < target)
    return 100.0 * below / (len(sorted_vals) - 1)


def drets(bars, cutoff):
    ks = [k for k in sorted(bars) if k <= cutoff]
    return {ks[i]: bars[ks[i]][0] / bars[ks[i - 1]][0] - 1 for i in range(1, len(ks))}


def corr(x, y, window=None):
    ks = sorted(set(x) & set(y))
    if window:
        ks = ks[-window:]
    if len(ks) < 5:
        return None
    a = [x[k] for k in ks]
    b = [y[k] for k in ks]
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    num = sum((u - ma) * (v - mb) for u, v in zip(a, b))
    da = math.sqrt(sum((u - ma) ** 2 for u in a))
    db = math.sqrt(sum((v - mb) ** 2 for v in b))
    return num / (da * db) if da and db else None


def charts(out, asof):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print(f"charts skipped: {e}")
        return
    g = out["gamma"]
    valid_g = [(k, v) for k, v in g.items() if "profile" in v]
    if valid_g:
        fig, ax = plt.subplots(1, len(valid_g), figsize=(4.6 * len(valid_g), 3.2))
        axes = [ax] if len(valid_g) == 1 else list(ax)
        for a, (name, v) in zip(axes, valid_g):
            xs = [p[0] for p in v["profile"]]
            ys = [p[1] / 1e9 for p in v["profile"]]
            a.plot(xs, ys, lw=1.4)
            a.axhline(0, color="#888", lw=0.8)
            if v["spot"]:
                a.axvline(v["spot"], color="#c0392b", lw=0.9, ls="--")
            for f, _ in v["flips"][:3]:
                a.axvline(f, color="#2e86c1", lw=0.9, ls=":")
            a.set_title(f"{name} net $gamma (B per 1%)")
        fig.tight_layout()
        p = os.path.join(RAW, "gamma_profile.png")
        fig.savefig(p, dpi=130)
        plt.close(fig)
        out["chart_gamma"] = p

    series = [(t, out["prices"].get(t, {}).get("last10", [])) for t in ("NDX", "GLD", "RUT")]
    series = [s for s in series if s[1]]
    if series:
        fig, ax = plt.subplots(figsize=(9, 2.8))
        labels = [x[0][:10] for x in series[0][1]]
        w = 0.8 / len(series)
        for i, (t, rows) in enumerate(series):
            ax.bar([k + i * w for k in range(len(rows))], [v for _, v in rows], width=w, label=t)
        ax.axhline(0, color="#888", lw=0.8)
        ax.set_xticks(range(len(labels)))
        ax.set_xticklabels(labels, rotation=45, fontsize=7)
        ax.set_title("daily % change, last 10 sessions")
        ax.legend(fontsize=7)
        fig.tight_layout()
        p = os.path.join(RAW, "returns.png")
        fig.savefig(p, dpi=130)
        plt.close(fig)
        out["chart_returns"] = p


def fmt(v, nd=2):
    return "-" if v is None else f"{v:,.{nd}f}"


def signed(v, nd=2, unit=""):
    return "-" if v is None else f"{v:+,.{nd}f}{unit}"


def print_digest(o):
    p, r, gam = o["prices"], o["rates"], o["gamma"]
    print(f"### as-of {o['as_of_session']}  generated {o['generated']}")
    if o.get("session_status") in ("no_new_session", "weekend_carryover"):
        print(
            f"[休市/无新收盘日模式] 状态={o['session_status']} 运行日(ET)={o.get('run_date_ny')} "
            f"｜ 盘面与期权链沿用 {o['as_of_session']}，照常更新 FRED 流动性与宏观日历"
        )
    for t in ("NDX", "SPX", "RUT", "GLD", "GC", "SI", "CL", "BTC", "NVDA", "VIX"):
        d = p.get(t)
        if not d:
            continue
        stale_tag = f" [滞后:{d['date']}]" if d.get("stale") else ""
        ytd_tag = f" YTD({d['ytd_year']}) {signed(d.get('dd_from_hi_ytd'), 1, '%')}" if d.get("ytd_days", 0) >= 20 else ""
        print(
            f"{t:5s} {fmt(d['close'], 2):>12} 1d {signed(d['chg1'], 2, '%'):>7} "
            f"5d {signed(d['chg5'], 2, '%'):>7} 20d {signed(d['chg20'], 2, '%'):>7} "
            f"52w回撤 {signed(d.get('dd_from_hi_52w'), 1, '%'):>7}{ytd_tag} "
            f"RV20 {fmt(d['rv20'], 1)}%{stale_tag}"
        )
    print("相关性: " + "  ".join(f"{k}={fmt(v, 2)}" for k, v in o["cross"].items()))
    print(
        f"利率: SOFR {fmt(r['SOFR'])} ({r.get('SOFR_date') or '-'}) IORB {fmt(r['IORB'])} "
        f"利差 {signed(r['spread_bp'], 0, 'bp')} 当前连续 {r['run_days']} 日; "
        f"近120日最长连续 {r['longest_run_days']} 日 ({r['longest_run_start']}~{r['longest_run_end']}) "
        f"峰值 {signed(r['run_peak_bp'], 0, 'bp')} @ {r['run_peak_date']}"
    )
    print(
        f"      WALCL {fmt(r['WALCL_T'], 3)}T ({signed(r['WALCL_chg_4w_B'], 1, 'B')}/4w) "
        f"准备金 {fmt(r['WRESBAL_T'], 3)}T ({signed(r['WRESBAL_chg_4w_B'], 1, 'B')}/4w) "
        f"TGA {fmt(r['TGA_T'], 3)}T ({signed(r['TGA_chg_4w_B'], 1, 'B')}/4w)"
    )
    ytd_hy_note = (
        f"{r.get('ytd_year')}年内分位 {fmt(r.get('HY_pct_rank_ytd'), 0)}%"
        if (r.get("HY_ytd_days") or 0) >= 20
        else f"{r.get('ytd_year')}年初样本仅{r.get('HY_ytd_days') or 0}日,以52w为准"
    )
    print(
        f"      10Y {fmt(r['DGS10'])} 实际 {fmt(r['DFII10'])} 2Y {fmt(r['DGS2'])} "
        f"2s10s {fmt(r['T10Y2Y'])} 盈亏平衡 {fmt(r['T10YIE'])} HY OAS {fmt(r['HY_OAS'])}% "
        f"(52w分位 {fmt(r.get('HY_pct_rank_52w'), 0)}%; {ytd_hy_note})"
    )
    for name, v in gam.items():
        if "error" in v:
            print(f"GAMMA {name}: {v['error']}")
            continue
        print(
            f"GAMMA {name} spot {fmt(v['spot'], 2)} 净 {v['net_bs']/1e9:+.2f}B "
            f"(call {v['calls_bs']/1e9:+.2f} / put {v['puts_bs']/1e9:+.2f}; CBOE 口径 {v['net_cboe']/1e9:+.2f}B) "
            f"翻转 {v['flips']} 用 {v['used']}/{v['chain_total']} 快照 {v['chain_ts']}"
        )
        print("   put 墙: " + ", ".join(f"{k:.0f}({v2/1e9:+.2f}B)" for k, v2 in v["put_walls"][:6]))
        print("   call 墙: " + ", ".join(f"{k:.0f}({v2/1e9:+.2f}B)" for k, v2 in v["call_walls"][:5]))
        print("   到期贡献: " + ", ".join(f"{k} {v2/1e9:+.2f}B" for k, v2 in v["per_expiry"][:5]))
    if "combined" in o:
        c = o["combined"]
        print(
            f"NDX+QQQ 合并 净 {c['net']/1e9:+.2f}B ratio {fmt(c['ratio'], 3)} "
            f"翻转 QQQ {c['flip_qqq']} -> NDX {c['flip_ndx']}"
        )
    cal_digest = os.path.join(RAW, "calendar_digest.md")
    if os.path.exists(cal_digest):
        print(f"宏观日历汇总: {cal_digest}")


def main(argv=None):
    global ROOT, RAW
    ap = argparse.ArgumentParser(description="Compute daily brief metrics, gamma profiles, and charts.")
    ap.add_argument("--workdir", help="Workspace directory containing data/daily_brief/")
    ap.add_argument("--as-of", dest="as_of", help="Override as-of trading session date (YYYY-MM-DD)")
    args = ap.parse_args(argv)

    ROOT = resolve_workdir(args.workdir)
    RAW = os.path.join(ROOT, "data", "daily_brief")
    os.makedirs(RAW, exist_ok=True)

    tags = [
        "NDX", "SPX", "RUT", "VIX", "GLD", "GC", "SI", "CL", "BTC", "TNX", "FVX",
        "NVDA", "SPY", "QQQ", "TSLA", "MSFT", "DXY",
    ]
    bars = {t: load_yahoo(t, raw_dir=RAW) for t in tags}

    if args.as_of:
        asof = dt.date.fromisoformat(args.as_of)
    else:
        asof = resolve_as_of_session(bars)

    sess_info = detect_session_status(asof, ROOT)
    out = {
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "as_of_session": asof.isoformat(),
        "session_status": sess_info["session_status"],
        "run_date_ny": sess_info["run_date_ny"],
        "existing_report": sess_info["existing_report"],
        "prices": {},
        "cross": {},
        "rates": {},
        "gamma": {},
    }

    for t, b in bars.items():
        ks = [k for k in sorted(b) if k <= asof]
        if len(ks) < 2:
            continue
        c = b[ks[-1]][0]
        ks_52w = ks[-252:]
        hi_52w_k = max(ks_52w, key=lambda k: b[k][1])
        lo_52w_k = min(ks_52w, key=lambda k: b[k][2])
        hi_52w = b[hi_52w_k][1]
        lo_52w = b[lo_52w_k][2]

        ks_ytd = [k for k in ks if k.year == asof.year]
        hi_ytd_k = max(ks_ytd, key=lambda k: b[k][1]) if ks_ytd else None
        lo_ytd_k = min(ks_ytd, key=lambda k: b[k][2]) if ks_ytd else None
        hi_ytd = b[hi_ytd_k][1] if hi_ytd_k else None
        lo_ytd = b[lo_ytd_k][2] if lo_ytd_k else None

        r = drets(b, asof)
        rs = [r[k] for k in sorted(r)][-20:]
        out["prices"][t] = {
            "close": c,
            "date": ks[-1].isoformat(),
            "stale": ks[-1] < asof,
            "chg1": pct(c, b[ks[-2]][0]),
            "chg5": pct(c, b[ks[-6]][0]) if len(ks) > 6 else None,
            "chg20": pct(c, b[ks[-21]][0]) if len(ks) > 21 else None,
            "hi_52w": hi_52w,
            "hi_52w_date": hi_52w_k.isoformat(),
            "dd_from_hi_52w": pct(c, hi_52w),
            "lo_52w": lo_52w,
            "lo_52w_date": lo_52w_k.isoformat(),
            "ytd_year": asof.year,
            "ytd_days": len(ks_ytd),
            "hi_ytd": hi_ytd,
            "hi_ytd_date": hi_ytd_k.isoformat() if hi_ytd_k else None,
            "dd_from_hi_ytd": pct(c, hi_ytd) if hi_ytd else None,
            "lo_ytd": lo_ytd,
            "lo_ytd_date": lo_ytd_k.isoformat() if lo_ytd_k else None,
            # Legacy compatibility aliases mapped to rolling 52w
            "dd_from_hi": pct(c, hi_52w),
            "rv20": (math.sqrt(sum(x * x for x in rs) / len(rs)) * math.sqrt(252) * 100) if rs else None,
            "last10": [[k.isoformat(), r[k] * 100] for k in sorted(r)[-10:]],
        }

    q, g, ru = drets(bars.get("QQQ", {}), asof), drets(bars.get("GLD", {}), asof), drets(bars.get("RUT", {}), asof)
    n = drets(bars.get("NDX", {}), asof)
    btc = drets(bars.get("BTC", {}), asof)
    out["cross"] = {
        "QQQ_GLD_20d": corr(q, g, 20), "NDX_GLD_20d": corr(n, g, 20), "QQQ_RUT_20d": corr(q, ru, 20),
        "QQQ_GLD_60d": corr(q, g, 60), "QQQ_BTC_20d": corr(q, btc, 20),
        "QQQ_GLD_last10": corr(q, g, 10),
    }

    S, I, E, R = (load_fred(x, raw_dir=RAW) for x in ("SOFR", "IORB", "EFFR", "RRPONTSYD"))
    TARL, TARU = load_fred("DFEDTARL", raw_dir=RAW), load_fred("DFEDTARU", raw_dir=RAW)
    WAL, WRE, TGA = load_fred("WALCL", raw_dir=RAW), load_fred("WRESBAL", raw_dir=RAW), load_fred("WTREGEN", raw_dir=RAW)
    RE10, Y10, Y2, SP = (load_fred(x, raw_dir=RAW) for x in ("DFII10", "DGS10", "DGS2", "BAMLH0A0HYM2"))
    T10Y2Y, T10YIE = load_fred("T10Y2Y", raw_dir=RAW), load_fred("T10YIE", raw_dir=RAW)

    def last(d, upto=None):
        ks = [k for k in d if upto is None or k <= upto]
        return (max(ks), d[max(ks)]) if ks else (None, None)

    def at(d, upto):
        ks = [k for k in d if k <= upto]
        return d[max(ks)] if ks else None

    def chg(d, upto, days=28, scale=1.0):
        a, b = at(d, upto), at(d, upto - dt.timedelta(days=days))
        return None if a is None or b is None else (a - b) / scale

    dSOFR, vSOFR = last(S, asof)
    _, vIORB = last(I, asof)
    spr = {k: round((S[k] - I[k]) * 100) for k in S if k in I and k <= asof}
    runs, cur = [], []
    for k in sorted(spr):  # consecutive trading days with SOFR strictly above IORB
        if spr[k] > 0:
            cur.append(k)
        else:
            if cur:
                runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    recent = [r for r in runs if r[-1] >= asof - dt.timedelta(days=120)]
    longest = max(recent, key=len) if recent else []
    run = runs[-1] if runs and runs[-1][-1] >= asof - dt.timedelta(days=12) else []
    peak = max(((spr[k], k) for k in longest), default=(None, None))

    cur_hy_date, cur_hy = last(SP, asof)
    hy_52w = {k: v for k, v in SP.items() if (asof - dt.timedelta(days=365)) <= k <= asof}
    hv_52w = sorted(hy_52w.values())
    hy_ytd = {k: v for k, v in SP.items() if k.year == asof.year and k <= asof}
    hv_ytd = sorted(hy_ytd.values())

    out["rates"] = {
        "SOFR": vSOFR, "SOFR_date": dSOFR.isoformat() if dSOFR else None,
        "IORB": vIORB, "EFFR": last(E, asof)[1], "RRPONTSYD": last(R, asof)[1],
        "target": [last(TARL, asof)[1], last(TARU, asof)[1]],
        "spread_bp": spr.get(dSOFR),
        "spread_series": [[k.isoformat(), v] for k, v in sorted(spr.items()) if k >= asof - dt.timedelta(days=45)],
        "run_days": len(run), "run_start": run[0].isoformat() if run else None,
        "longest_run_days": len(longest),
        "longest_run_start": longest[0].isoformat() if longest else None,
        "longest_run_end": longest[-1].isoformat() if longest else None,
        "run_peak_bp": peak[0], "run_peak_date": peak[1].isoformat() if peak[1] else None,
        "WALCL_T": (at(WAL, asof) or 0) / 1e6, "WALCL_chg_4w_B": chg(WAL, asof, 28, 1e3),
        "WRESBAL_T": (at(WRE, asof) or 0) / 1e6, "WRESBAL_chg_4w_B": chg(WRE, asof, 28, 1e3),
        "TGA_T": (at(TGA, asof) or 0) / 1e6, "TGA_chg_4w_B": chg(TGA, asof, 28, 1e3),
        "DFII10": last(RE10, asof)[1], "DGS10": last(Y10, asof)[1], "DGS2": last(Y2, asof)[1],
        "T10Y2Y": last(T10Y2Y, asof)[1], "T10YIE": last(T10YIE, asof)[1],
        "HY_OAS": cur_hy,
        "HY_OAS_date": cur_hy_date.isoformat() if cur_hy_date else None,
        "HY_52w_min": hv_52w[0] if hv_52w else None,
        "HY_52w_max": hv_52w[-1] if hv_52w else None,
        "HY_pct_rank_52w": pct_rank(hv_52w, cur_hy),
        "ytd_year": asof.year,
        "HY_ytd_days": len(hv_ytd),
        "HY_ytd_min": hv_ytd[0] if hv_ytd else None,
        "HY_ytd_max": hv_ytd[-1] if hv_ytd else None,
        "HY_pct_rank_ytd": pct_rank(hv_ytd, cur_hy),
    }

    for name in ("NDX", "QQQ", "GLD"):
        if os.path.exists(os.path.join(RAW, f"opt_{name}.json")):
            try:
                out["gamma"][name] = gamma_block(name, raw_dir=RAW)
            except Exception as e:
                out["gamma"][name] = {"error": f"{type(e).__name__}: {e}"}

    if "NDX" in out["gamma"] and "QQQ" in out["gamma"] and "profile" in out["gamma"]["NDX"] and "profile" in out["gamma"]["QQQ"]:
        nd, qq = out["gamma"]["NDX"], out["gamma"]["QQQ"]
        ratio = nd["spot"] / qq["spot"]
        comb = []
        for Sx, v in qq["profile"]:
            i = min(range(len(nd["profile"])), key=lambda k: abs(nd["profile"][k][0] - Sx * ratio))
            comb.append((Sx, v + nd["profile"][i][1]))
        fl = []
        for i in range(1, len(comb)):
            a, b = comb[i - 1][1], comb[i][1]
            if (a < 0 <= b) or (a >= 0 > b):
                f = comb[i - 1][0] + (comb[i][0] - comb[i - 1][0]) * (0 - a) / (b - a)
                fl.append(round(f, 2))
        out["combined"] = {
            "ratio": ratio, "net": nd["net_bs"] + qq["net_bs"],
            "flip_qqq": fl, "flip_ndx": [round(x * ratio) for x in fl],
        }

    charts(out, asof)
    with open(os.path.join(RAW, "brief_data.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, default=str)
    print_digest(out)


if __name__ == "__main__":
    main()
