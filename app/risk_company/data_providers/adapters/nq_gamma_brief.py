"""ExternalFeedAdapter for niubitrader.com NQ 0DTE 30s Gamma / Vanna / Charm / ZGL Brief.

Replaces the legacy Win11 cron (`nq-gamma-brief`, Mon-Fri 17:00 ET) with a zero-LLM,
pure-stdlib/httpx deterministic engine running 7x24 on NAS.

Methodology & Red-Lines (STRICT):
  - Completely independent from `daily-market-brief` (CBOE delayed chains for NDX/QQQ/GLD);
    NEVER mix the two methodologies.
  - Always trust `session-history` over `snapshot` (`snapshot.gamma` can be `null` after close
    even when `session-history` holds 770+ valid frames).
  - Per-frame mathematical invariant `net == sum(profile)` checked on every gamma/vanna/charm frame.
  - Reliable ZGL threshold: `|ZGL - current_forward| <= 300` points only.
  - ATM IV > 50% triggers late-session IV divergence warning.
  - Attribution ("dealer side" vs "total OI net") is undeclared by upstream; interpret signs strictly
    as "net long/short gamma on this side", never as guaranteed dealer hedging direction.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter

logger = logging.getLogger(__name__)

NIUBI_API_BASE = "https://api.niubitrader.com"
NIUBI_SNAPSHOT_URL = f"{NIUBI_API_BASE}/api/gamma/v2/snapshot"
NIUBI_HISTORY_URL = f"{NIUBI_API_BASE}/api/gamma/v2/session-history"
NIUBI_UA = "Mozilla/5.0 (compatible; nq-gamma-brief/1.0)"
NQ_MULTIPLIER = 20.0  # $20 per index point
ZGL_RELIABLE_MAX_DIST = 300.0
MARKER = "<!-- INTERPRETATION HERE -->"
METHODOLOGY_GUARD = (
    "口径声明：本数据来自 api.niubitrader.com NQ 0DTE 盘中 30 秒高频帧（含 Vanna/Charm/ZGL），"
    "与 daily-market-brief 的 CBOE 延迟期权链口径独立，严禁混用；"
    "上游未声明『净』归属（做市商侧或全市场 OI 净和），符号仅解读为该侧净多/净空 gamma，不可当方向预测。"
)


def _et_tz() -> ZoneInfo:
    return ZoneInfo("America/New_York")


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def _fnum(frames: List[Dict[str, Any]], getter) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    for f in frames:
        try:
            v = getter(f)
        except Exception:
            v = None
        if isinstance(v, (int, float)):
            out.append((str(f.get("input_as_of") or ""), float(v)))
    return out


def _stats(pairs: List[Tuple[str, float]]) -> Optional[Dict[str, Any]]:
    vals = sorted(v for _, v in pairs)
    if not vals:
        return None
    n = len(vals)
    return {
        "n": n,
        "min": vals[0],
        "max": vals[-1],
        "median": vals[n // 2] if n % 2 else 0.5 * (vals[n // 2 - 1] + vals[n // 2]),
        "last": pairs[-1][1],
        "share_pos": sum(1 for _, v in pairs if v > 0) / n,
    }


def _usd(x: Optional[float]) -> str:
    if x is None:
        return "—"
    a = abs(x)
    s = f"{a / 1e6:,.2f}M" if a >= 1e6 else (f"{a / 1e3:,.1f}K" if a >= 1e3 else f"{a:,.0f}")
    return ("-$" if x < 0 else "+$") + s


def _pts(x: Optional[float]) -> str:
    return "—" if x is None else f"{x:,.1f}"


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp, target)


def compute_nq_gamma_report(
    snap: Dict[str, Any],
    hist: Dict[str, Any],
    now_utc: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], str]:
    """Run all deterministic arithmetic, invariant checks, regime smoothing, and Markdown generation."""
    now_u = now_utc or datetime.now(timezone.utc)
    tz = _et_tz()
    now_et = now_u.astimezone(tz)

    frames = list(hist.get("frames") or [])
    sid = str(hist.get("trading_session_id") or "")
    gf = [f for f in frames if isinstance(f, dict) and f.get("gamma")]

    notes: List[str] = []
    fatal: List[str] = []

    # 1. Mathematical invariant check: published net == sum(profile) per frame
    bad = 0
    for f in gf:
        for key in ("gamma", "vanna", "charm"):
            blk = f.get(key)
            if not isinstance(blk, dict):
                continue
            prof = blk.get("profile") or {}
            cols = [v for k, v in prof.items() if k != "strikes" and isinstance(v, list)]
            if not cols:
                continue
            net = [v for k, v in blk.items() if k != "profile" and isinstance(v, (int, float))]
            if not net:
                continue
            if abs(sum(cols[0]) - net[0]) > max(0.01, abs(net[0]) * 1e-6):
                bad += 1
    if bad:
        fatal.append(f"SCHEMA 口径漂移：{bad} 处 net != Σ 剖面（上游改了算法，数据不可比）")

    if not gf:
        fatal.append("本节没有任何带 gamma 的帧")
        err_summary = {
            "ok": False,
            "session": sid,
            "day_et": now_et.date().isoformat(),
            "generated_et": now_et.isoformat(),
            "frames": len(frames),
            "gamma_frames": 0,
            "invariant_violations": bad,
            "invariant_ok": bad == 0,
            "notes": notes,
            "fatal": fatal,
            "methodology_guard": METHODOLOGY_GUARD,
        }
        return err_summary, ""

    if snap.get("gamma") is None:
        notes.append(
            "收盘快照 snapshot.gamma=null：网页右上会因此显示『没有发布过 GAMMA 帧』，"
            f"而 history 实有 {len(gf)} 帧带 gamma。这是页面文案只看最后一帧导致的，不是缺数据。"
        )

    first = _parse_iso(frames[0]["input_as_of"])
    last = _parse_iso(frames[-1]["input_as_of"])
    day_et = (
        sid.split("-RTH")[0].split("NQ-")[-1]
        if "NQ-" in sid
        else last.astimezone(tz).date().isoformat()
    )
    if (now_et - last.astimezone(tz)).days > 0:
        notes.append(f"最近一帧是 {day_et}，不是今天（{now_et.date()}）。可能休市或上游未发布，简报要写明。")
    if len(frames) < 300:
        notes.append(f"帧数只有 {len(frames)}（正常一节约 780 帧 / 30 秒一帧），本节数据可能不完整。")

    g_pairs = _fnum(gf, lambda f: (f.get("gamma") or {}).get("net_usd_per_1pct"))
    v_pairs = _fnum(gf, lambda f: (f.get("vanna") or {}).get("net_usd_per_1vol_point"))
    c_pairs = _fnum(gf, lambda f: (f.get("charm") or {}).get("net_usd_per_day"))
    sg, sv, sc = _stats(g_pairs), _stats(v_pairs), _stats(c_pairs)

    # 2. Deadband sign-regime smoothing (2% peak deadband, >=5min blocks)
    peak = max((abs(g) for _, g in g_pairs), default=0.0)
    dead = peak * 0.02

    def nfr(r: Dict[str, Any]) -> int:
        return len(r["own"]) + len(r["gone"])

    runs: List[Dict[str, Any]] = []
    for t, v in g_pairs:
        if abs(v) < dead:
            continue
        s = 1 if v > 0 else -1
        if runs and runs[-1]["sign"] == s:
            runs[-1]["end"] = t
            runs[-1]["own"].append(v)
        else:
            runs.append({"sign": s, "start": t, "end": t, "own": [v], "gone": []})

    def fuse(seq: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for r in seq:
            if out and out[-1]["sign"] == r["sign"]:
                out[-1]["end"] = r["end"]
                out[-1]["own"] = out[-1]["own"] + r["own"]
                out[-1]["gone"] = out[-1]["gone"] + r["gone"]
            else:
                out.append(r)
        return out

    def mag(r: Dict[str, Any]) -> float:
        return max(abs(x) for x in r["own"])

    merged = fuse(runs)
    while len(merged) > 2:
        counts = [nfr(r) for r in merged]
        i = counts.index(min(counts))
        if counts[i] >= 3:
            break
        if i == 0 or (i < len(merged) - 1 and mag(merged[i - 1]) > mag(merged[i + 1])):
            tgt, key = merged[i + 1], "start"
        else:
            tgt, key = merged[min(i, len(merged) - 1) - 1], "end"
        tgt[key] = merged[i][key]
        tgt["gone"] = tgt["gone"] + merged[i]["own"] + merged[i]["gone"]
        del merged[i]
        merged = fuse(merged)

    blocks = [r for r in merged if nfr(r) >= 10]
    flips = sum(1 for a, b in zip(blocks, blocks[1:]) if a["sign"] != b["sign"])
    npos = sum(1 for r in blocks if r["sign"] > 0)
    longest = sorted(blocks, key=lambda r: -nfr(r))[:6]
    impure = [
        i
        for i, r in enumerate(merged)
        if not r["own"]
        or (max(r["own"], key=abs) > 0) != (r["sign"] > 0)
        or (i and merged[i - 1]["sign"] == r["sign"])
    ]
    if impure:
        fatal.append(f"内部一致性：{len(impure)} 个时段的符号纯度被破坏（平滑算法回归，不要发布）")

    def desc(r: Dict[str, Any]) -> str:
        a, b = _parse_iso(r["start"]).astimezone(tz), _parse_iso(r["end"]).astimezone(tz)
        return (
            f"{a:%H:%M}–{b:%H:%M} {'正' if r['sign'] > 0 else '负'} 峰值{_usd(mag(r))} "
            f"({int((b - a).total_seconds()) // 60}min/{nfr(r)}帧)"
        )

    # 3. 30-min timeline sampling
    rows: List[Tuple[Dict[str, Any], Any, Dict[str, Any]]] = []
    want: List[datetime] = []
    t0 = first.astimezone(tz).replace(second=0, microsecond=0)
    end_et_date = last.astimezone(tz).date()
    while t0.date() <= end_et_date and len(want) < 48:
        want.append(t0)
        t0 += timedelta(minutes=30)
    for w in want:
        cand = [f for f in gf if _parse_iso(f["input_as_of"]).astimezone(tz) >= w]
        if not cand:
            continue
        f = cand[0]
        z = (f.get("zgl") or {}).get("baseline_selected_root")
        r_blk = f.get("regime") or {}
        rows.append((f, z, r_blk))

    lf = gf[-1]
    iv_last = lf.get("atm_iv")
    iv_divergent = bool(isinstance(iv_last, (int, float)) and float(iv_last) > 0.5)
    if iv_divergent:
        notes.append(
            f"末帧 ATM IV {float(iv_last) * 100:.1f}% > 50%：页面自己把单位说明改成『临到期 IV 发散』，"
            "这段时间的 gamma/vanna/charm 数值本身不稳，解读要降调，不得当精确量用。"
        )

    rel = [
        f
        for f in gf
        if (f.get("zgl") or {}).get("baseline_selected_root") is not None
        and isinstance(f.get("current_forward"), (int, float))
        and abs(float(f["zgl"]["baseline_selected_root"]) - float(f["current_forward"])) <= ZGL_RELIABLE_MAX_DIST
    ]
    zgl_last_rel = rel[-1] if rel else None

    regime_ct: Dict[str, int] = {}
    for f in gf:
        lbl = str((f.get("regime") or {}).get("label") or "none")
        regime_ct[lbl] = regime_ct.get(lbl, 0) + 1

    prof = (lf.get("gamma") or {}).get("profile") or {}
    strikes = prof.get("strikes") or []
    totals = prof.get("total_usd_per_1pct") or []
    top = sorted(zip(strikes, totals), key=lambda p: -abs(p[1]))[:6]
    fwd = float(lf.get("current_forward") or 0.0)
    last_gamma = float((lf.get("gamma") or {}).get("net_usd_per_1pct") or 0.0)
    dpt = (last_gamma / (fwd * 0.01)) if fwd > 0 else 0.0
    contracts_eq = (abs(last_gamma) / (NQ_MULTIPLIER * fwd * 0.01)) if fwd > 0 else 0.0
    sl = lf.get("structure_levels") or {}

    # Build digest lines (mirrors gamma_brief.py verbatim)
    digest: List[str] = [
        f"SESSION {sid}  帧 {len(frames)}（带 gamma {len(gf)}）  {first.astimezone(tz):%H:%M}–{last.astimezone(tz):%H:%M} ET  生成 {now_et:%Y-%m-%d %H:%M %Z}",
        "FATAL: " + ("; ".join(fatal) if fatal else "无"),
    ]
    for n in notes:
        digest.append("NOTE: " + n)
    digest.append(
        f"末帧 {str(lf.get('input_as_of') or '')[11:16]}Z fwd {fwd:,.1f}  ATM IV {(float(iv_last) * 100):.1f}%  档 {len(strikes)}"
        if isinstance(iv_last, (int, float))
        else f"末帧 {str(lf.get('input_as_of') or '')[11:16]}Z fwd {fwd:,.1f}  档 {len(strikes)}"
    )
    if sg:
        digest.append(
            f"净 Gamma $/1%:  {_usd(sg['last'])}  中位 {_usd(sg['median'])}  区间 {_usd(sg['min'])}…{_usd(sg['max'])}  正帧占比 {sg['share_pos'] * 100:.0f}%"
        )
    if sv:
        digest.append(
            f"净 Vanna $/volpt: {_usd(sv['last'])}  中位 {_usd(sv['median'])}  区间 {_usd(sv['min'])}…{_usd(sv['max'])}  正帧占比 {sv['share_pos'] * 100:.0f}%"
        )
    if sc:
        digest.append(
            f"净 Charm $/day: {_usd(sc['last'])}  中位 {_usd(sc['median'])}  区间 {_usd(sc['min'])}…{_usd(sc['max'])}  正帧占比 {sc['share_pos'] * 100:.0f}%"
        )
    digest.append(
        f"末帧换算: 1% = {fwd * 0.01:,.1f} 点；每点 {_usd(dpt)}；净 gamma 折 {contracts_eq:,.0f} 张 NQ 等价"
    )
    digest.append(
        f"净 gamma 时段 {len(blocks)} 个（正 {npos}/负 {len(blocks) - npos}），相邻符号翻转 {flips} 次（死区±{_usd(dead)}，时段≥5min） 主要时段: "
        + " | ".join(desc(r) for r in longest)
    )
    last_rel_zgl_obj: Optional[Dict[str, Any]] = None
    if zgl_last_rel:
        band = (zgl_last_rel.get("zgl") or {}).get("iv_sensitivity_band")
        root_val = float(zgl_last_rel["zgl"]["baseline_selected_root"])
        rel_fwd = float(zgl_last_rel["current_forward"])
        last_rel_zgl_obj = {
            "level": round(root_val, 1),
            "at_forward": round(rel_fwd, 1),
            "distance_pts": round(root_val - rel_fwd, 1),
            "iv_band": {"low": round(float(band["low"]), 1), "high": round(float(band["high"]), 1)} if isinstance(band, dict) and band.get("low") is not None and band.get("high") is not None else None,
            "at_time_et": _parse_iso(zgl_last_rel["input_as_of"]).astimezone(tz).strftime("%H:%M"),
        }
        digest.append(
            f"ZGL 可靠帧(离价≤300点) {len(rel)}/{len(gf)}  末可靠 ZGL {_pts(root_val)}"
            + (f" 带 {band['low']:,.0f}–{band['high']:,.0f}" if isinstance(band, dict) and band.get("low") is not None else " 无IV带")
            + f" @ fwd {rel_fwd:,.1f}"
        )
    else:
        digest.append(f"ZGL 可靠帧(离价≤300点) 0/{len(gf)}：本节 ZGL 全部远离现价，不可用作结构位")
    digest.append("regime 分布: " + "  ".join(f"{k}={v}" for k, v in sorted(regime_ct.items())))
    digest.append("末帧剖面 top: " + "  ".join(f"{k:,.0f}:{_usd(v)}" for k, v in top))
    digest.append(f"末帧结构位 S {_pts(sl.get('support'))} / R {_pts(sl.get('resistance'))}")

    # Build Markdown skeleton (identical layout to original gamma_brief.py)
    md: List[str] = [
        f"# NQ Gamma 每日简报 · {day_et}（{sid}）",
        "",
        f"- 帧数 {len(frames)}（其中带 gamma {len(gf)}），节奏 30 秒，时段 {first.astimezone(tz):%H:%M}–{last.astimezone(tz):%H:%M} ET",
        f"- 末帧 {last.astimezone(tz):%H:%M} ET：NQ {fwd:,.1f} · ATM IV {(float(iv_last) * 100):.1f}% · 剖面 {len(strikes)} 档"
        if isinstance(iv_last, (int, float))
        else f"- 末帧 {last.astimezone(tz):%H:%M} ET：NQ {fwd:,.1f} · 剖面 {len(strikes)} 档",
        f"- {METHODOLOGY_GUARD}",
        "",
        "## 净暴露全天分布",
        "",
        "| 指标 | 单位 | 末帧 | 中位 | 最小 | 最大 | 正帧占比 |",
        "|---|---|---|---|---|---|---|",
    ]
    if sg:
        md.append(f"| 净 Gamma | 美元/1% | {_usd(sg['last'])} | {_usd(sg['median'])} | {_usd(sg['min'])} | {_usd(sg['max'])} | {sg['share_pos'] * 100:.0f}% |")
    if sv:
        md.append(f"| 净 Vanna | 美元/vol点 | {_usd(sv['last'])} | {_usd(sv['median'])} | {_usd(sv['min'])} | {_usd(sv['max'])} | {sv['share_pos'] * 100:.0f}% |")
    if sc:
        md.append(f"| 净 Charm | 美元/日 | {_usd(sc['last'])} | {_usd(sc['median'])} | {_usd(sc['min'])} | {_usd(sc['max'])} | {sc['share_pos'] * 100:.0f}% |")
    md.extend(
        [
            "",
            f"末帧换算：NQ 乘数 ${NQ_MULTIPLIER:,.0f}/点；1% = {fwd * 0.01:,.1f} 点 = 每张 {fwd * 0.01 * NQ_MULTIPLIER:,.0f} 美元；"
            f"末帧净 gamma 折 {contracts_eq:,.0f} 张 NQ 等价仓位变化。",
            "",
            "## 时间轴抽样（每 30 分钟取其后第一帧）",
            "",
            "| ET | NQ | ATM IV | 净 Gamma $/1% | 净 Vanna | 净 Charm | ZGL | 状态 | 档数 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for f, z, r_blk in rows:
        t = _parse_iso(f["input_as_of"]).astimezone(tz)
        band = (f.get("zgl") or {}).get("iv_sensitivity_band")
        zs = _pts(z) + (f"（带 {band['low']:,.0f}–{band['high']:,.0f}）" if isinstance(band, dict) and band.get("low") is not None and z else "") if z else "—"
        g_val = (f.get("gamma") or {}).get("net_usd_per_1pct")
        v_val = (f.get("vanna") or {}).get("net_usd_per_1vol_point")
        c_val = (f.get("charm") or {}).get("net_usd_per_day")
        iv_f = f.get("atm_iv")
        iv_str = f"{float(iv_f) * 100:.1f}%" if isinstance(iv_f, (int, float)) else "—"
        p_pos = r_blk.get("p_positive_gamma")
        p_str = f"{float(p_pos):.2f}" if isinstance(p_pos, (int, float)) else "—"
        n_stk = len(((f.get("gamma") or {}).get("profile") or {}).get("strikes") or [])
        md.append(
            f"| {t:%H:%M} | {float(f.get('current_forward') or 0):,.1f} | {iv_str} | {_usd(g_val)} | "
            f"{_usd(v_val)} | {_usd(c_val)} | {zs} | {(r_blk.get('label') or '—')} P(正){p_str} | {n_stk} |"
        )
    md.extend(
        [
            "",
            "## 符号翻转与 ZGL",
            "",
            f"- 净 gamma 全天 {len(blocks)} 个有效时段（正 {npos} / 负 {len(blocks) - npos}），相邻时段符号翻转 **{flips}** 次（死区 ±{_usd(dead)} = 峰值 2%，只保留持续 ≥5 分钟的时段）：",
            "",
            "| 时段(ET) | 状态 | 峰值净 Gamma | 时长 |",
            "|---|---|---|---|",
        ]
    )
    compact_blocks: List[Dict[str, Any]] = []
    for r in blocks[:24]:
        a, b = _parse_iso(r["start"]).astimezone(tz), _parse_iso(r["end"]).astimezone(tz)
        mins = int((b - a).total_seconds()) // 60
        pk = mag(r)
        md.append(
            f"| {a:%H:%M}–{b:%H:%M} | {'正 Gamma（踩刹车/倾向震荡）' if r['sign'] > 0 else '负 Gamma（踩油门/易加速）'} | {_usd(pk)} | {mins} 分钟 |"
        )
        compact_blocks.append(
            {
                "window_et": f"{a:%H:%M}-{b:%H:%M}",
                "sign": "positive" if r["sign"] > 0 else "negative",
                "peak_usd_per_1pct": round(pk if r["sign"] > 0 else -pk, 2),
                "minutes": mins,
                "frames": nfr(r),
            }
        )
    zr = (
        f"{_pts(last_rel_zgl_obj['level'])} @ {last_rel_zgl_obj['at_forward']:,.1f}"
        if last_rel_zgl_obj
        else "本节全部远离现价，不可用"
    )
    md.extend(
        [
            f"- ZGL 离价 ≤300 点的可靠帧 {len(rel)}/{len(gf)}；末次可靠 ZGL：{zr}",
            "- 状态分布：" + " / ".join(f"{k} {v} 帧" for k, v in sorted(regime_ct.items())),
            "",
            "## 末帧行权价剖面（净暴露的分解，top 6）",
            "",
            "| 行权价 | 净 Gamma $/1% |",
            "|---|---|",
        ]
    )
    for k, v in top:
        md.append(f"| {k:,.0f} | {_usd(v)} |")
    md.extend(
        [
            "",
            "## 自检",
            "",
            f"- 不变式 `net == Σ 剖面`：{'不通过 ' + str(bad) + ' 处' if bad else '通过（逐帧校验）'}",
        ]
    )
    for n in notes:
        md.append(f"- {n}")
    if fatal:
        md.append("")
        for f_err in fatal:
            md.append(f"- **{f_err}**")
    md.extend(["", MARKER, "", "—— 数据由 NqGammaBriefAdapter 从 api.niubitrader.com 确定性生成。"])

    summary: Dict[str, Any] = {
        "ok": len(fatal) == 0,
        "session": sid,
        "day_et": day_et,
        "generated_et": now_et.isoformat(),
        "window_et": f"{first.astimezone(tz):%H:%M}-{last.astimezone(tz):%H:%M}",
        "frames": len(frames),
        "gamma_frames": len(gf),
        "invariant_violations": bad,
        "invariant_ok": bad == 0,
        "iv_divergent": iv_divergent,
        "stats": {"gamma": sg, "vanna": sv, "charm": sc},
        "last_frame": {
            "input_as_of": lf.get("input_as_of"),
            "current_forward": round(fwd, 2),
            "atm_iv": round(float(iv_last), 4) if isinstance(iv_last, (int, float)) else None,
            "contracts_equivalent": round(contracts_eq, 1),
            "usd_per_point": round(dpt, 2),
        },
        "regime_blocks_count": len(blocks),
        "regime_blocks_pos": npos,
        "regime_blocks_neg": len(blocks) - npos,
        "flips": flips,
        "regime_blocks": compact_blocks[:12],
        "regime_distribution": regime_ct,
        "zgl_reliable_frames": len(rel),
        "last_reliable_zgl": last_rel_zgl_obj,
        "structure_levels": {
            "support": sl.get("support"),
            "resistance": sl.get("resistance"),
        },
        "top_strikes": [{"strike": round(float(k), 1), "net_usd_per_1pct": round(float(v), 2)} for k, v in top],
        "notes": notes,
        "fatal": fatal,
        "digest_lines": digest,
        "methodology_guard": METHODOLOGY_GUARD,
    }
    return summary, "\n".join(md)


class NqGammaBriefAdapter(ExternalFeedAdapter):
    """Deterministic NQ 0DTE intraday gamma/vanna/charm/ZGL engine from api.niubitrader.com."""

    adapter_id = "nq_gamma_niubitrader"
    display_name = "NQ 0DTE 盘中 30 秒 Gamma/Vanna/Charm/ZGL 引擎 (niubitrader)"
    description = (
        "免鉴权零浏览器拉取 api.niubitrader.com 全节 780 帧 NQ 0DTE 数据，逐帧校验 net==Σ剖面 不变式、"
        "平滑正负 Gamma 时段、过滤离价≤300点可靠 ZGL，并与 CBOE 口径严格隔离。"
    )
    category = "microstructure"

    def __init__(self, feeds_dir: Optional[str | Path] = None, timeout_seconds: float = 45.0):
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
        return self.feeds_dir / "reports" / "nq_gamma"

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_nq_gamma_brief", True))

    def _fetch_json(self, client: httpx.Client, url: str, retries: int = 3) -> Dict[str, Any]:
        last_exc: Optional[Exception] = None
        for i in range(retries):
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    return resp.json()
                last_exc = RuntimeError(f"HTTP {resp.status_code}")
            except Exception as exc:
                last_exc = exc
            if i < retries - 1:
                time.sleep(1.5 * (i + 1))
        raise RuntimeError(f"{url}: {last_exc}")

    def sync_now(self) -> Dict[str, Any]:
        """Fetch snapshot + full session-history (~7-10 MB), compute invariants, persist .md + .json atomically."""
        headers = {"User-Agent": NIUBI_UA, "Accept": "application/json"}
        try:
            with httpx.Client(timeout=self.timeout_seconds, follow_redirects=True, headers=headers) as client:
                snap = self._fetch_json(client, NIUBI_SNAPSHOT_URL)
                hist = self._fetch_json(client, NIUBI_HISTORY_URL)
        except Exception as exc:
            self._last_sync_ok = False
            self._last_sync_ts = datetime.now(timezone.utc).isoformat()
            self._last_error = str(exc)
            return {"ok": False, "source": self.adapter_id, "error": str(exc), "methodology_guard": METHODOLOGY_GUARD}

        summary, md_text = compute_nq_gamma_report(snap, hist)
        day_et = summary.get("day_et") or datetime.now(_et_tz()).date().isoformat()

        if summary.get("gamma_frames", 0) > 0:
            self.reports_dir.mkdir(parents=True, exist_ok=True)
            md_path = self.reports_dir / f"nq-gamma-{day_et}.md"
            js_path = self.reports_dir / f"nq-gamma-{day_et}.json"
            latest_path = self.reports_dir / "latest.json"
            if md_text:
                _atomic_write_text(md_path, md_text)
                summary["markdown_path"] = str(md_path)
            summary["json_path"] = str(js_path)
            js_text = json.dumps(summary, ensure_ascii=False, indent=2)
            _atomic_write_text(js_path, js_text)
            if summary.get("ok"):
                _atomic_write_text(latest_path, js_text)

        self._last_sync_ok = bool(summary.get("ok"))
        self._last_sync_ts = datetime.now(timezone.utc).isoformat()
        self._last_error = "; ".join(summary.get("fatal") or [])
        return summary

    def load_latest(self) -> Dict[str, Any]:
        latest_path = self.reports_dir / "latest.json"
        if not latest_path.exists():
            return {"ok": False, "error": "no_nq_gamma_cache", "methodology_guard": METHODOLOGY_GUARD}
        try:
            return json.loads(latest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": f"invalid_cache:{exc}", "methodology_guard": METHODOLOGY_GUARD}

    def status_summary(self) -> Dict[str, Any]:
        latest = self.load_latest()
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "latest_session": latest.get("session") if latest.get("ok") else None,
            "latest_gamma_frames": latest.get("gamma_frames") if latest.get("ok") else 0,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


NQ_GAMMA_BRIEF_ADAPTER = ADAPTER_REGISTRY.register(NqGammaBriefAdapter())
