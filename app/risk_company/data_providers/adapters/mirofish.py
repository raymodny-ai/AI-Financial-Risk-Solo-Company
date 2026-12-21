"""ExternalFeedAdapter & non-blocking async bridge for MiroFish (:5001 API / :3020 UI) swarm simulation engine."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
import uuid

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.schemas import validate_safe_symbol

logger = logging.getLogger(__name__)


class MiroFishAdapter(ExternalFeedAdapter):
    """Non-blocking bridge to MiroFish GraphRAG + multi-agent simulation backend (Tier-1 seed + Tier-2 live API)."""

    adapter_id = "mirofish_simulation"
    display_name = "MiroFish 群体沙盘推演引擎 (:5001)"
    description = (
        "专供第 2 部门「舆情催化与群体推演官」遇重大黑天鹅/政策/地缘冲击时异步提交多智能体沙盘推演，"
        "支持离线自动降级落盘标准种子包（Tier 1）与在线非阻塞提交/轮询报告及对话追问（Tier 2）。"
    )
    category = "simulation"

    def __init__(self) -> None:
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def base_url(self) -> str:
        return str(getattr(settings, "mirofish_base_url", "http://127.0.0.1:5001") or "http://127.0.0.1:5001").rstrip("/")

    @property
    def timeout_seconds(self) -> float:
        return float(getattr(settings, "mirofish_timeout_seconds", 15.0) or 15.0)

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_mirofish_adapter", False))

    def check_health(self) -> Dict[str, Any]:
        """Probe MiroFish /health non-blockingly."""
        try:
            with httpx.Client(timeout=min(4.0, self.timeout_seconds)) as client:
                resp = client.get(f"{self.base_url}/health")
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                self._last_sync_ok = True
                self._last_sync_ts = datetime.now(timezone.utc).isoformat()
                self._last_error = ""
                return {"ok": True, "status": "online", "data": data}
            self._last_sync_ok = False
            self._last_sync_ts = datetime.now(timezone.utc).isoformat()
            self._last_error = f"HTTP {resp.status_code}"
            return {"ok": False, "status": "unhealthy", "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            self._last_sync_ok = False
            self._last_sync_ts = datetime.now(timezone.utc).isoformat()
            self._last_error = str(exc)
            return {"ok": False, "status": "offline", "error": str(exc)}

    def write_seed_file(
        self,
        feeds_dir: Path,
        symbol: str,
        event_title: str,
        seed_markdown: str,
    ) -> Path:
        """Tier 1: Persist a standardized MiroFish seed brief locally (always succeeds even when MiroFish is offline)."""
        clean_sym = validate_safe_symbol(symbol)
        seeds_dir = Path(feeds_dir) / "mirofish_seeds"
        seeds_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        fname = f"{clean_sym}_{stamp}_{uuid.uuid4().hex[:6]}.md"
        target = seeds_dir / fname
        header = (
            f"# MiroFish 沙盘推演种子包：{clean_sym} — {event_title}\n\n"
            f"- 标的：{clean_sym}\n"
            f"- 生成时间：{datetime.now(timezone.utc).isoformat()}\n\n"
            "---\n\n"
        )
        content = seed_markdown if seed_markdown.lstrip().startswith("#") else header + seed_markdown
        target.write_text(content, encoding="utf-8")
        return target

    def submit_simulation(
        self,
        *,
        symbol: str,
        event_title: str,
        seed_markdown: str,
        feeds_dir: Path,
        simulation_requirement: str = "",
        horizon_days: int = 14,
        auto_build_graph: bool = True,
    ) -> Dict[str, Any]:
        """Non-blocking submission: saves Tier-1 seed file, then submits ontology + async graph build if online."""
        clean_sym = validate_safe_symbol(symbol)
        title = str(event_title or f"{clean_sym} 重大催化二阶推演").strip()
        req_text = (
            str(simulation_requirement or "").strip()
            or f"推演未来 {horizon_days} 天内围绕 {clean_sym} 的「{title}」事件在机构、散户、政策与媒体间的二阶博弈及情绪演变路径。"
        )
        seed_path = self.write_seed_file(feeds_dir, clean_sym, title, seed_markdown)

        if not self.is_enabled():
            return {
                "ok": True,
                "mode": "TIER1_SEED_ONLY",
                "symbol": clean_sym,
                "seed_path": str(seed_path),
                "message": "MiroFish 适配器未启用，已降级为 Tier 1 标准种子包落盘，可手动上传至 MiroFish UI (:3020)。",
            }

        health = self.check_health()
        if not health.get("ok"):
            return {
                "ok": True,
                "mode": "TIER1_SEED_ONLY",
                "symbol": clean_sym,
                "seed_path": str(seed_path),
                "message": f"MiroFish 后端离线 ({health.get('error', 'unreachable')})，已降级为 Tier 1 标准种子包落盘。",
            }

        try:
            seed_bytes = seed_path.read_bytes()
            project_name = f"RiskDesk-{clean_sym}-{title[:28]}"
            with httpx.Client(timeout=self.timeout_seconds) as client:
                onto_resp = client.post(
                    f"{self.base_url}/api/graph/ontology/generate",
                    files={"files": (seed_path.name, seed_bytes, "text/markdown")},
                    data={
                        "simulation_requirement": req_text,
                        "project_name": project_name,
                        "additional_context": f"Target symbol={clean_sym}; horizon_days={horizon_days}",
                    },
                )
                if onto_resp.status_code != 200:
                    return {
                        "ok": False,
                        "mode": "TIER1_SEED_ONLY",
                        "symbol": clean_sym,
                        "seed_path": str(seed_path),
                        "error": f"ontology/generate 返回 HTTP {onto_resp.status_code}: {onto_resp.text[:240]}",
                    }
                onto_body = onto_resp.json()
                if not onto_body.get("success"):
                    return {
                        "ok": False,
                        "mode": "TIER1_SEED_ONLY",
                        "symbol": clean_sym,
                        "seed_path": str(seed_path),
                        "error": str(onto_body.get("error") or "ontology generation failed"),
                    }
                onto_data = onto_body.get("data") or {}
                project_id = onto_data.get("project_id")

                task_id = None
                build_status = "ONTOLOGY_READY"
                if auto_build_graph and project_id:
                    build_resp = client.post(
                        f"{self.base_url}/api/graph/build",
                        json={"project_id": project_id, "graph_name": f"{clean_sym}_{title[:24]}"},
                    )
                    if build_resp.status_code == 200:
                        b_body = build_resp.json()
                        if b_body.get("success"):
                            task_id = (b_body.get("data") or {}).get("task_id")
                            build_status = "GRAPH_BUILDING"

            return {
                "ok": True,
                "mode": "TIER2_SUBMITTED",
                "symbol": clean_sym,
                "project_id": project_id,
                "task_id": task_id,
                "status": build_status,
                "seed_path": str(seed_path),
                "ontology_summary": ((onto_data.get("ontology") or {}).get("analysis_summary") or "")[:400],
                "next_step": "请稍后调用 risk_mirofish_poll_report(task_id=..., project_id=...) 非阻塞查询建图/推演进度，或在 MiroFish UI (:3020) 查看可视化沙盘。",
            }
        except Exception as exc:
            logger.warning("MiroFish submission failed (graceful Tier-1 fallback): %s", exc)
            return {
                "ok": True,
                "mode": "TIER1_SEED_ONLY",
                "symbol": clean_sym,
                "seed_path": str(seed_path),
                "warning": f"MiroFish 在线提交异常，已自动保留 Tier-1 种子包: {exc}",
            }

    def poll_or_chat(
        self,
        *,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        simulation_id: Optional[str] = None,
        report_id: Optional[str] = None,
        question: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Non-blocking status check, report fetch, or Report-Agent follow-up Q&A."""
        if not self.is_enabled():
            return {"ok": False, "status": "disabled", "message": "MiroFish 适配器当前未启用。"}

        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                if question and simulation_id:
                    resp = client.post(
                        f"{self.base_url}/api/report/chat",
                        json={"simulation_id": simulation_id, "message": question, "chat_history": []},
                    )
                    body = resp.json() if resp.content else {}
                    return {"ok": resp.status_code == 200 and bool(body.get("success", True)), "kind": "report_chat", "data": body.get("data", body)}

                if report_id:
                    resp = client.get(f"{self.base_url}/api/report/{report_id}")
                    body = resp.json() if resp.content else {}
                    return {"ok": resp.status_code == 200 and bool(body.get("success", True)), "kind": "report", "data": body.get("data", body)}

                if simulation_id:
                    st_resp = client.get(f"{self.base_url}/api/simulation/{simulation_id}/run-status")
                    st_body = st_resp.json() if st_resp.content else {}
                    rep_resp = client.get(f"{self.base_url}/api/report/by-simulation/{simulation_id}")
                    rep_body = rep_resp.json() if rep_resp.status_code == 200 and rep_resp.content else None
                    return {
                        "ok": st_resp.status_code == 200,
                        "kind": "simulation_status",
                        "run_status": st_body.get("data", st_body),
                        "report": (rep_body.get("data", rep_body) if isinstance(rep_body, dict) else None),
                    }

                if task_id:
                    resp = client.get(f"{self.base_url}/api/graph/task/{task_id}")
                    body = resp.json() if resp.content else {}
                    return {"ok": resp.status_code == 200 and bool(body.get("success", True)), "kind": "graph_task", "data": body.get("data", body)}

                if project_id:
                    resp = client.get(f"{self.base_url}/api/graph/project/{project_id}")
                    body = resp.json() if resp.content else {}
                    return {"ok": resp.status_code == 200 and bool(body.get("success", True)), "kind": "project", "data": body.get("data", body)}

                # Default: list recent projects + reports overview
                p_resp = client.get(f"{self.base_url}/api/graph/project/list")
                r_resp = client.get(f"{self.base_url}/api/report/list")
                return {
                    "ok": p_resp.status_code == 200,
                    "kind": "overview",
                    "projects": (p_resp.json().get("data") if p_resp.status_code == 200 else []),
                    "reports": (r_resp.json().get("data") if r_resp.status_code == 200 else []),
                }
        except Exception as exc:
            return {"ok": False, "status": "offline", "error": f"MiroFish 查询失败: {exc}"}

    def sync_now(self) -> Dict[str, Any]:
        return self.check_health()

    def status_summary(self) -> Dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "endpoint": self.base_url,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


MIROFISH_ADAPTER = ADAPTER_REGISTRY.register(MiroFishAdapter())
