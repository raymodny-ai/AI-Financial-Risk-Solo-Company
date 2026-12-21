"""ExternalFeedAdapter for US Daily Market & Macro Liquidity Brief (CBOE 3-chain Gamma + 39 FRED + TreasuryDirect + Calendar).

Runs the vendored zero-LLM deterministic scripts (`fetch.py`, `compute.py`, `calendar_tool.py`)
against `{user_feeds_dir}/daily_brief_workdir`, mirrors fresh FRED series into `user_feeds/reference/{SID}.csv`,
and exposes compact, role-scoped slices (`liquidity`, `gamma`, `calendar`, `all`) without leaking 15 MB raw
option chains or 200-point gamma profile arrays into LLM context.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.provider import _atomic_write_csv

logger = logging.getLogger(__name__)

ENGINE_DIR = Path(__file__).resolve().parents[2] / "daily_brief_engine"

# Core FRED series downloaded by fetch.py that should be mirrored into user_feeds/reference/{SID}.csv
# so Dept 1 calculator.py always receives fresh official FRED data without hitting HTTP 403.
MIRROR_FRED_SERIES = (
    "DFII10",
    "DGS10",
    "DGS2",
    "T10Y2Y",
    "T10YIE",
    "BAMLH0A0HYM2",
    "VIXCLS",
    "WALCL",
    "WRESBAL",
    "WTREGEN",
    "RRPONTSYD",
    "SOFR",
    "IORB",
    "EFFR",
    "DCOILWTICO",
    "DEXCHUS",
    "DTWEXBGS",
)

COMPACT_PRICE_TAGS = ("NDX", "SPX", "RUT", "GLD", "GC", "SI", "CL", "BTC", "VIX", "DXY")


def _round_or_none(val: Any, ndigits: int = 3) -> Optional[float]:
    if val is None:
        return None
    try:
        return round(float(val), ndigits)
    except (TypeError, ValueError):
        return None


def _compact_gamma_chain(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Strip 200-point `profile` array and return crisp institutional dealer gamma summary in $B."""
    if not isinstance(raw, dict):
        return {}
    if "error" in raw:
        return {"error": raw["error"]}

    def _to_b(v: Any) -> Optional[float]:
        if v is None:
            return None
        try:
            return round(float(v) / 1e9, 3)
        except (TypeError, ValueError):
            return None

    put_walls = [
        {"strike": round(float(k), 2), "gamma_B": _to_b(v)}
        for k, v in (raw.get("put_walls") or [])[:4]
    ]
    call_walls = [
        {"strike": round(float(k), 2), "gamma_B": _to_b(v)}
        for k, v in (raw.get("call_walls") or [])[:4]
    ]
    per_expiry = [
        {"expiry": str(k), "gamma_B": _to_b(v)}
        for k, v in (raw.get("per_expiry") or [])[:4]
    ]
    flips = [
        {"level": round(float(f[0]), 2), "direction": str(f[1])}
        if isinstance(f, (list, tuple)) and len(f) >= 2
        else {"level": round(float(f), 2)}
        for f in (raw.get("flips") or [])[:3]
    ]
    return {
        "spot": _round_or_none(raw.get("spot"), 2),
        "chain_ts": raw.get("chain_ts"),
        "used_contracts": raw.get("used"),
        "chain_total": raw.get("chain_total"),
        "net_bs_B": _to_b(raw.get("net_bs")),
        "calls_bs_B": _to_b(raw.get("calls_bs")),
        "puts_bs_B": _to_b(raw.get("puts_bs")),
        "net_cboe_B": _to_b(raw.get("net_cboe")),
        "flips": flips,
        "put_walls": put_walls,
        "call_walls": call_walls,
        "per_expiry": per_expiry,
    }


def _extract_calendar_sections(md_text: str, max_chars: int = 3800) -> Dict[str, Any]:
    """Extract high-signal upcoming 10d macro + TreasuryDirect + FRED benchmark highlights."""
    if not md_text:
        return {"upcoming_10d_markdown": "", "fred_benchmark_markdown": "", "header": ""}

    header_lines = [ln for ln in md_text.splitlines()[:6] if ln.strip()]
    header = "\n".join(header_lines)

    # Split by level-2 headings `## `
    parts = re.split(r"(?m)^(?=## )", md_text)
    fred_sec = ""
    upcoming_sec = ""
    audit_sec = ""
    for p in parts:
        first_line = p.splitlines()[0] if p.splitlines() else ""
        if "一、" in first_line or "FRED" in first_line:
            fred_sec = p.strip()
        elif "三、" in first_line or "未来" in first_line:
            upcoming_sec = p.strip()
        elif "四、" in first_line or "审计" in first_line:
            audit_sec = p.strip()

    # Keep upcoming section filtered to high/medium + Treasury auctions so it stays crisp
    upcoming_compact_lines: List[str] = []
    for ln in upcoming_sec.splitlines():
        if ln.startswith("##") or ln.startswith("###") or ln.startswith("| 公布日") or ln.startswith("| :---") or not ln.startswith("|"):
            upcoming_compact_lines.append(ln)
            continue
        low = ln.lower()
        if "| high |" in low or "auction" in low or "tips" in low or "structural" in low or "pce" in low or "cpi" in low or "gdp" in low or "fomc" in low or "payroll" in low:
            upcoming_compact_lines.append(ln)

    upcoming_compact = "\n".join(upcoming_compact_lines)
    if len(upcoming_compact) > max_chars:
        upcoming_compact = upcoming_compact[:max_chars].rstrip() + "\n...(truncated)"

    fred_compact = fred_sec[: max(1200, max_chars // 2)].rstrip()
    if len(fred_sec) > len(fred_compact):
        fred_compact += "\n...(truncated)"

    return {
        "header": header,
        "upcoming_10d_markdown": upcoming_compact,
        "fred_benchmark_markdown": fred_compact,
        "has_audit_notes": bool(audit_sec),
    }


def _derive_risk_signals(rates: Dict[str, Any], gamma: Dict[str, Any], cross: Dict[str, Any]) -> List[str]:
    """Deterministic institutional risk signals for Secretary & specialists (zero LLM)."""
    signals: List[str] = []
    spread_bp = rates.get("spread_bp")
    run_days = rates.get("run_days") or 0
    if spread_bp is not None and spread_bp > 0:
        signals.append(
            f"美元回购流动性偏紧：SOFR-IORB 利差 +{int(spread_bp)}bp（连续 {run_days} 个交易日高于 IORB，注意 TGA/国债交割抽水叠加）。"
        )
    elif spread_bp is not None and spread_bp <= -2:
        signals.append(f"美元货币市场流动性平稳：SOFR-IORB 利差 {int(spread_bp)}bp。")

    wres_4w = rates.get("WRESBAL_chg_4w_B")
    tga_4w = rates.get("TGA_chg_4w_B")
    if wres_4w is not None and wres_4w <= -60.0:
        signals.append(
            f"美联储准备金近 4 周显著回落 {wres_4w:+.1f}B（TGA 同期 {tga_4w:+.1f}B），处于流动性边际抽水窗口。"
            if tga_4w is not None
            else f"美联储准备金近 4 周显著回落 {wres_4w:+.1f}B。"
        )

    hy_pct = rates.get("HY_pct_rank_52w")
    hy_oas = rates.get("HY_OAS")
    if hy_pct is not None and hy_oas is not None:
        if hy_pct >= 75.0:
            signals.append(f"高收益信用利差 HY OAS {hy_oas:.2f}%（52周 {hy_pct:.0f}% 高分位），信用融资条件趋紧。")
        elif hy_pct <= 25.0:
            signals.append(f"高收益信用利差 HY OAS {hy_oas:.2f}%（52周 {hy_pct:.0f}% 低分位），信用市场尚未对系统性衰退定价。")

    gld_g = gamma.get("GLD") or {}
    if isinstance(gld_g, dict) and gld_g.get("net_bs_B") is not None:
        net_gld = float(gld_g["net_bs_B"])
        flips_gld = [f.get("level") for f in (gld_g.get("flips") or []) if f.get("level") is not None]
        if net_gld < 0:
            signals.append(
                f"CBOE GLD 期权链处于负做市商 Gamma（{net_gld:+.2f}B，翻转位 {flips_gld}），黄金盘中双向波动可能被对冲盘放大。"
            )
        else:
            signals.append(
                f"CBOE GLD 期权链维持正做市商 Gamma（{net_gld:+.2f}B，翻转位 {flips_gld}），做市商对冲倾向压制黄金日内波动。"
            )

    ndx_g = gamma.get("NDX") or {}
    qqq_g = gamma.get("QQQ") or {}
    if isinstance(ndx_g, dict) and isinstance(qqq_g, dict) and ndx_g.get("net_bs_B") is not None and qqq_g.get("net_bs_B") is not None:
        comb_net = round(float(ndx_g["net_bs_B"]) + float(qqq_g["net_bs_B"]), 2)
        if comb_net < 0:
            signals.append(
                f"NDX+QQQ 合并做市商 Gamma 为负（{comb_net:+.2f}B），纳指若下破支撑易触发做市商顺势抛压加速。"
            )

    qg_20 = cross.get("QQQ_GLD_20d")
    if qg_20 is not None and qg_20 >= 0.45:
        signals.append(
            f"近 20 日 QQQ-GLD 相关性升至 {qg_20:+.2f}，黄金与纳指呈现明显同涨同跌特征，需警惕流动性强平下的避险失灵。"
        )
    return signals


class DailyMacroBriefAdapter(ExternalFeedAdapter):
    """Deterministic US post-session market, liquidity, dealer gamma, and fiscal/macro calendar engine."""

    adapter_id = "daily_macro_brief"
    display_name = "美股盘后跨资产·流动性·CBOE Gamma与宏观财政日历引擎"
    description = (
        "零 LLM 确定性拉取 3 条 CBOE 延迟期权链（_NDX/QQQ/GLD）、39 条 FRED 官方宏观与货币市场序列、"
        "17 条 Yahoo 跨资产日线与财政部 TreasuryDirect 21日拍卖/交割日程，输出角色隔离的紧凑摘要并镜像刷新 FRED 基准。"
    )
    category = "macro"

    def __init__(
        self,
        feeds_dir: Optional[str | Path] = None,
        workdir: Optional[str | Path] = None,
        fetch_timeout: int = 120,
        step_timeout: int = 60,
    ):
        self._override_feeds_dir = Path(feeds_dir) if feeds_dir is not None else None
        self._override_workdir = Path(workdir) if workdir is not None else None
        self.fetch_timeout = fetch_timeout
        self.step_timeout = step_timeout
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def feeds_dir(self) -> Path:
        return self._override_feeds_dir if self._override_feeds_dir is not None else Path(settings.user_feeds_dir)

    @property
    def workdir(self) -> Path:
        return self._override_workdir if self._override_workdir is not None else (self.feeds_dir / "daily_brief_workdir")

    @property
    def raw_dir(self) -> Path:
        return self.workdir / "data" / "daily_brief"

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_daily_macro_brief", True))

    def mirror_fred_to_reference(self, series_ids: Sequence[str] = MIRROR_FRED_SERIES, max_rows: int = 600) -> Dict[str, Any]:
        """Convert freshly downloaded `data/daily_brief/fred_{SID}.txt` files into `user_feeds/reference/{SID}.csv`."""
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        mirrored: Dict[str, Any] = {}
        errors: Dict[str, str] = {}
        for sid in series_ids:
            clean_sid = str(sid).strip().upper()
            src = self.raw_dir / f"fred_{clean_sid}.txt"
            if not src.exists():
                continue
            try:
                raw = pd.read_csv(src)
                if raw.shape[1] < 2:
                    errors[clean_sid] = "invalid_columns"
                    continue
                df = pd.DataFrame(
                    {
                        "date": pd.to_datetime(raw.iloc[:, 0], errors="coerce").dt.date,
                        "value": pd.to_numeric(raw.iloc[:, 1], errors="coerce"),
                    }
                ).dropna(subset=["date", "value"])
                df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
                if max_rows > 0 and len(df) > max_rows:
                    df = df.iloc[-max_rows:].reset_index(drop=True)
                if df.empty:
                    errors[clean_sid] = "empty_series"
                    continue
                _atomic_write_csv(ref_dir / f"{clean_sid}.csv", df)
                mirrored[clean_sid] = {
                    "rows": len(df),
                    "last_date": str(df["date"].iloc[-1]),
                    "latest_value": float(df["value"].iloc[-1]),
                }
            except Exception as exc:
                errors[clean_sid] = str(exc)
        return {"mirrored_count": len(mirrored), "mirrored": mirrored, "errors": errors}

    def _run_script(self, script_name: str, timeout: int) -> Dict[str, Any]:
        script_path = ENGINE_DIR / script_name
        if not script_path.exists():
            return {"ok": False, "script": script_name, "error": f"missing script: {script_path}"}
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                [sys.executable, str(script_path), "--workdir", str(self.workdir)],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            stdout_tail = (proc.stdout or "").strip().splitlines()[-12:]
            stderr_tail = (proc.stderr or "").strip().splitlines()[-8:]
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "script": script_name,
                "stdout_tail": "\n".join(stdout_tail),
                "stderr_tail": "\n".join(stderr_tail),
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "script": script_name, "error": f"timeout>{timeout}s"}
        except Exception as exc:
            return {"ok": False, "script": script_name, "error": str(exc)}

    def sync_now(
        self,
        run_fetch: bool = True,
        run_compute: bool = True,
        run_calendar: bool = True,
        mirror_fred: bool = True,
    ) -> Dict[str, Any]:
        """Run full deterministic pipeline: fetch -> compute -> calendar_tool -> mirror FRED to reference/."""
        steps: Dict[str, Any] = {}
        if run_fetch:
            steps["fetch"] = self._run_script("fetch.py", timeout=self.fetch_timeout)
        if run_compute:
            steps["compute"] = self._run_script("compute.py", timeout=self.step_timeout)
        if run_calendar:
            steps["calendar"] = self._run_script("calendar_tool.py", timeout=self.step_timeout)

        mirror_res = self.mirror_fred_to_reference() if mirror_fred else {"mirrored_count": 0}

        brief_exists = (self.raw_dir / "brief_data.json").exists()
        compute_ok = steps.get("compute", {}).get("ok", True)
        ok = bool(brief_exists and compute_ok)

        failed_steps = [k for k, v in steps.items() if not v.get("ok")]
        self._last_sync_ok = ok
        self._last_sync_ts = datetime.now(timezone.utc).isoformat()
        self._last_error = "; ".join(f"{k}:{steps[k].get('error') or steps[k].get('stderr_tail', 'rc!=0')}" for k in failed_steps)

        summary = self.get_compact_summary(scope="all") if brief_exists else {"ok": False}
        return {
            "ok": ok,
            "source": self.adapter_id,
            "workdir": str(self.workdir),
            "steps": steps,
            "fred_mirrored_count": mirror_res.get("mirrored_count", 0),
            "as_of_session": summary.get("as_of_session"),
            "session_status": summary.get("session_status"),
            "error": self._last_error or None,
        }

    def load_latest(self) -> Dict[str, Any]:
        """Load latest persisted `brief_data.json` and `calendar_digest.md` from disk."""
        brief_path = self.raw_dir / "brief_data.json"
        cal_path = self.raw_dir / "calendar_digest.md"
        if not brief_path.exists():
            return {"ok": False, "error": "no_daily_macro_brief_cache"}
        try:
            data = json.loads(brief_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": f"invalid_brief_json:{exc}"}

        cal_md = cal_path.read_text(encoding="utf-8", errors="ignore") if cal_path.exists() else ""
        return {
            "ok": True,
            "brief_data": data,
            "calendar_digest_md": cal_md,
            "brief_path": str(brief_path),
            "calendar_path": str(cal_path) if cal_path.exists() else None,
        }

    def get_compact_summary(self, scope: str = "all", max_calendar_chars: int = 3800) -> Dict[str, Any]:
        """Return role-scoped compact summary (`liquidity` | `gamma` | `calendar` | `all`), never leaking raw chains."""
        clean_scope = str(scope or "all").strip().lower()
        if clean_scope not in ("all", "liquidity", "gamma", "calendar"):
            clean_scope = "all"

        loaded = self.load_latest()
        if not loaded.get("ok"):
            return {"ok": False, "scope": clean_scope, "error": loaded.get("error")}

        data = loaded["brief_data"]
        cal_md = loaded.get("calendar_digest_md") or ""
        rates_raw = data.get("rates") or {}
        cross_raw = data.get("cross") or {}
        gamma_raw = data.get("gamma") or {}
        prices_raw = data.get("prices") or {}

        # Compact rates (strip 45-point spread_series array)
        compact_rates = {
            k: v
            for k, v in rates_raw.items()
            if k != "spread_series"
        }
        compact_prices = {}
        for tag in COMPACT_PRICE_TAGS:
            p = prices_raw.get(tag)
            if isinstance(p, dict):
                compact_prices[tag] = {
                    "close": _round_or_none(p.get("close"), 2),
                    "date": p.get("date"),
                    "chg1_pct": _round_or_none(p.get("chg1"), 2),
                    "chg5_pct": _round_or_none(p.get("chg5"), 2),
                    "chg20_pct": _round_or_none(p.get("chg20"), 2),
                    "dd_from_hi_52w_pct": _round_or_none(p.get("dd_from_hi_52w"), 2),
                    "rv20_pct": _round_or_none(p.get("rv20"), 1),
                    "stale": bool(p.get("stale", False)),
                }

        compact_cross = {k: _round_or_none(v, 3) for k, v in cross_raw.items()}
        compact_gamma = {
            name: _compact_gamma_chain(val)
            for name, val in gamma_raw.items()
        }
        combined_raw = data.get("combined")
        compact_combined = (
            {
                "net_B": round(float(combined_raw["net"]) / 1e9, 3) if combined_raw.get("net") is not None else None,
                "ratio": _round_or_none(combined_raw.get("ratio"), 3),
                "flip_qqq": combined_raw.get("flip_qqq") or [],
                "flip_ndx": combined_raw.get("flip_ndx") or [],
            }
            if isinstance(combined_raw, dict)
            else None
        )

        signals = _derive_risk_signals(compact_rates, compact_gamma, compact_cross)

        out: Dict[str, Any] = {
            "ok": True,
            "scope": clean_scope,
            "as_of_session": data.get("as_of_session"),
            "generated": data.get("generated"),
            "session_status": data.get("session_status"),
            "run_date_ny": data.get("run_date_ny"),
            "risk_signals": signals,
        }

        if clean_scope in ("all", "liquidity"):
            out["rates"] = compact_rates
            out["cross_correlations"] = compact_cross
            out["benchmark_prices"] = compact_prices

        if clean_scope in ("all", "gamma"):
            out["gamma"] = compact_gamma
            if compact_combined is not None:
                out["combined_ndx_qqq"] = compact_combined

        if clean_scope in ("all", "calendar"):
            cap = max_calendar_chars if clean_scope == "calendar" else min(2200, max_calendar_chars)
            out["calendar"] = _extract_calendar_sections(cal_md, max_chars=cap)

        return out

    def status_summary(self) -> Dict[str, Any]:
        brief_path = self.raw_dir / "brief_data.json"
        as_of = None
        if brief_path.exists():
            try:
                as_of = json.loads(brief_path.read_text(encoding="utf-8")).get("as_of_session")
            except Exception:
                pass
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "workdir": str(self.workdir),
            "latest_as_of_session": as_of,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


DAILY_MACRO_BRIEF_ADAPTER = ADAPTER_REGISTRY.register(DailyMacroBriefAdapter())
