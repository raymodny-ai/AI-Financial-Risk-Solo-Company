# 1人AI风控工作台（Solo AI Risk Desk）

面向个人投资者的 **1 名人类总控 + 5 大虚拟 AI 部门** 个人风控分析工作台，聚焦 **美股个股（STOCK）**、**美股 ETF（ETF）** 与 **主流贵金属 ETF（PM_ETF）** 的入场前量化排雷、多智能体对抗辩论、行级溯源校验与不可变终审留痕。

> 本项目默认采用 **单容器 / 单 Worker 进程** 架构运行，内置离线种子数据与纯 Python 确定性兜底引擎，既支持接入云端 OpenAI/Gemini 模型，也针对局域网私有推理服务做了流式保活与单卡排队适配。

---

## 核心架构（1 + 5 部门流水线）

1. **第 1 部门 · 量化风控计算部**（[quant/](file:///app/risk_company/quant/)）：零 LLM 确定性指标计算（20/60/250 日波动率、最大回撤、95%/99% VaR 与 ES、Amihud、Corwin-Schultz、因子归因、ETF 折溢价/CR10/跟踪误差、贵金属 TIPS/DXY 联动）与 `[配置]` / `[波段]` 双周期硬红线引擎。
2. **第 2 部门 · 专项情报分析部**（[agents/specialists.py](file:///app/risk_company/agents/specialists.py)）：4 路并行角色（贵金属、股票、ETF、宏观联动），基于 `QuantSnapshot` 与新闻/公告事件生成简报。
3. **第 3 部门 · 多空对抗辩论部**（[agents/debate.py](file:///app/risk_company/agents/debate.py)）：1–2 轮多空交锋，提炼核心分歧与下行/流动性触发点。
4. **第 4 部门 · 独立风控与溯源质检部**（[agents/risk_compliance.py](file:///app/risk_company/agents/risk_compliance.py)）：输出保守/中性/激进三视角评级与 `ClaimRef` 引文，并执行确定性 `verify_provenance` 行级溯源与硬红线不可推翻拦截。
5. **第 5 部门 · 体检卡归档与复盘部**（[orchestrator/](file:///app/risk_company/orchestrator/) / [review/backtest.py](file:///app/risk_company/review/backtest.py)）：纯 Python `StateGraph` 在 `human_review` 节点断点挂起（支持重启续跑），人工终审签发后生成 SHA-256 `ReviewAudit` 留痕，并支持周度分层成熟期回测校准。

---

## 技术栈与目录结构

- **后端**：FastAPI + SQLAlchemy（SQLite WAL + `busy_timeout=5000`）+ `asyncio.to_thread` 异步卸载 + APScheduler
- **前端**：Vite 5 + Vanilla HTML/CSS/JS（6 大视图：待审总控台、观察池与雷达、点名深检、档案与周度复盘、红线与系统配置、后台日志 + 双标签实时抽屉）
- **核心模块**：
  - `app/risk_company/auth.py`：Fail-Closed 会话 Cookie 鉴权、Double-Submit CSRF（`X-CSRF-Token`）与 `X-Ingest-Token` 校验
  - `app/risk_company/llm/router.py`：`FAST` / `REASONING` 分层路由、跨请求单卡信号量、SSE `: keep-alive` 流式解析、指数退避重试与结构化 Token/Fallback 日志
  - `app/risk_company/routes/`：按领域拆分的子路由（`auth`、`watchlist_radar`、`runs`、`cards_backtest`、`system`）
  - `app/risk_company/orchestrator/`：`graph.py`（状态图）、`repository.py`（仓储与审计）、`workflow.py`（5 部门图装配）、`runner.py`（编排门面）
  - `app/risk_company/log_service.py`：`risk_desk.log` 尾部检索、Traceback 多行聚合、导出与原地清空

---

## 安全与环境配置（`.env`）

复制 `.env.example` 为 `.env`：

- **访问鉴权（默认 Fail-Closed）**：
  - `DESK_PASSWORD`：Web 总控台登录密码（未配置时默认拦截访问，除非显式设置 `DEV_ALLOW_NO_AUTH=true`）
  - `INGEST_TOKEN`：数据投喂接口 `POST /api/v1/risk/feeds/ingest` 的 `X-Ingest-Token` 密钥
  - `ALLOWED_ORIGINS` / `ALLOWED_HOSTS`：逗号分隔的 CORS 与 Host 白名单（NAS 部署需包含 NAS IP/域名）
- **本地/局域网 AI 服务器接入示例**：
  ```env
  LLM_PROVIDER=openai
  OPENAI_BASE_URL=http://192.168.1.208:8095/v1
  OPENAI_API_KEY=
  FAST_MODEL=qwen3.8-flash-next-custom-iq4xs
  REASONING_MODEL=qwen3.8-flash-next-custom-iq4xs
  MAX_CONCURRENT_DEEP_DIVES=1
  LLM_MAX_CONCURRENCY=1
  LLM_MAX_TOKENS=8192
  LLM_TIMEOUT_SECONDS=240
  LLM_STREAM=true
  ```

---

## 本地运行与测试

```bash
# 安装后端依赖（推荐使用 requirements-nas.txt 或 virtualenv）
pip install -r requirements-nas.txt

# 构建原生前端
npm --prefix frontend install
npm --prefix frontend run build

# 启动服务（必须单 Worker 运行以保证调度器与信号量唯一）
uvicorn main:app --host 0.0.0.0 --port 8080 --workers 1

# 运行全量自动化测试
python -m pytest tests/risk_company/ --no-cov -v
```

---

## NAS Docker 部署

使用 `Dockerfile.nas` 与 `docker-compose.nas.yml`（已配置 `public.ecr.aws` 基础镜像、`network_mode: host` 与 `--workers 1`）：

```bash
docker compose -f docker-compose.nas.yml --env-file .env up -d --build
```

数据目录映射至 `./nas_data`（对应容器内 `/data/risk_desk.db`、`/data/user_feeds`、`/data/backups`、`/data/logs`）。
