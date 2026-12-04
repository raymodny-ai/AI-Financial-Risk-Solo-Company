# 1人AI财经风险分析公司（Solo AI Risk Desk）Web 工作台实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有 FastAPI + Vanilla Vite 前端底座上，构建一套面向美股与主流贵金属 ETF 的 1 人 AI 入场前风险评估 Web 工作台（1+5 虚拟部门、确定性 Python 量化、多智能体对抗与溯源、HITL 终审、周度复盘及 NAS 单容器部署）。

**Architecture:** 后端新增独立命名空间 `app/risk_company/`，按“数据接入层 → 第1部门确定性量化引擎 → LLM 路由与降级网关 → 第2-4部门多智能体与行级溯源 → 同构 StateGraph 编排与 SQLite 检查点 → 第5部门成熟期复盘与定时调度 → FastAPI 接口层”分层；前端在 `frontend/` 原生 ES Modules + CSS 基础上拆分为 5 大视图与真实日志终端；部署层新增 `Dockerfile.nas` + `docker-compose.nas.yml` + `requirements-nas.txt`，不破坏原有代码。

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy (SQLite WAL), APScheduler, NumPy, Pandas, SciPy, Statsmodels, exchange_calendars, httpx, google-generativeai, pytest; Vanilla HTML/CSS/JS + Vite 5; Docker multi-stage build.

**Spec:** `docs/superpowers/specs/2026-12-02-solo-ai-risk-company-design.md`

---

## Global Constraints

- 所有新增配置、接口、页面文案与输出优先使用简体中文（代码标识符按 Python/JS 规范），遵守 [AGENTS.md](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/.agents/AGENTS.md)。
- 严禁大模型心算任何定量指标；第 1 部门计算结果冻结在 `QuantSnapshot` 中作为下游唯一数值真值。
- 交易日历统一使用 `exchange_calendars` 的 `XNYS`，时区统一 `America/New_York`，货币统一 `USD`，时间粒度仅限日线（1D）。
- 任一硬否决红线命中时，第 4 部门综合评级强制为 `HIGH_RED`，AI 不可推翻。
- 前端严格保持 Vanilla HTML + CSS + JavaScript（Vite 5 构建），严禁引入 React/Vue/Streamlit。
- NAS 镜像严禁引入 `torch`、`tensorflow`、`streamlit`、`celery`、`redis`、`psycopg2`；旧有 `app/api/routes.py` 改为可选挂载以兼容缺少旧依赖的运行环境。
- 测试运行基线：因现有工作区缺少旧依赖 `vaderSentiment`，验证新模块时运行 `python -m pytest tests/risk_company/ --no-cov -v`；工作区当前非 git 仓库，完成任务以测试通过与核对清单为准。

## Review Focus

- **短历史与可选字段缺失**：新上市标的历史少于 250 个 XNYS 交易日，或缺少 `nav`/`bid`/`ask`/`DFII10`/`us_ff3.csv` 时，第 1 部门不得抛出 `NaN`/`ZeroDivisionError`，必须降级计算并将对应字段标为 `SHORT_HISTORY` 或 `UNAVAILABLE_DEGRADED`。
- **AI 违规降级与幻觉引用**：当 AI 试图给 `[配置]` 标签的杠杆 ETF 或审计异常股评为 `LOW_GREEN`，或引用不存在的 `Q-XXX`/`DOC-XXX` 时，第 4 部门必须强制覆盖为 `HIGH_RED` 并触发打回重写或标记 `[⚠️ 溯源未通过]`。
- **未成熟标的反污染周度复盘**：签发不满 5 个交易日（`[波段]`）或 20 个交易日（`[配置]`）的体检卡在周度复盘时必须停留在 `PENDING_MATURITY`，严禁生成阈值调参建议。
- **断电恢复与并发上限**：深度体检在节点间中断重启时，必须从最后一次 SQLite Checkpoint 续跑且不重跑已完成节点；并发触发多个深检时受信号量限制同时最多运行 2 个。
- **离线规则降级与数据过期告警**：未配置 API Key 或外网不可达时，必须自动降级为 `RULE_BASED_FALLBACK` 并在体检卡标示“离线规则模式”；最新日线早于上一个已完成 XNYS 交易日时，雷达接口与界面必须标示“数据过期”。

---

### Task 1: 核心配置、SQLite 数据库模型、单人鉴权与主入口兼容改造

**Files:**
- Modify: `app/core/config.py:10-84`
- Modify: `app/models/database.py:11-47`
- Modify: `main.py:14-172`
- Create: `app/risk_company/__init__.py`
- Create: `app/risk_company/models.py`
- Create: `app/risk_company/auth.py`
- Test: `tests/risk_company/test_config_and_db.py`

**Interfaces:**
- Produces:
  - `app/core/config.py`: `settings`（新增 `user_feeds_dir`, `backups_dir`, `logs_dir`, `desk_password`, `ingest_token`, `llm_provider`, `openai_api_key`, `openai_base_url`, `gemini_api_key`, `fast_model`, `reasoning_model`, `max_concurrent_deep_dives`, `scheduler_timezone`；修复默认 `database_url = "sqlite:///./risk_desk.db"`）
  - `app/risk_company/models.py`: `WatchlistItem`, `WorkflowRun`, `WorkflowCheckpoint`, `RiskCard`, `ReviewAudit`, `WeeklyBacktest`, `RuleConfig`
  - `app/risk_company/auth.py`: `verify_desk_session(request: Request) -> None`, `verify_ingest_token(x_ingest_token: Optional[str]) -> None`, `create_session_cookie(password: str) -> str`

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_config_and_db.py`**

```python
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from app.core.config import Settings
from app.models.database import Base
from app.risk_company.models import WatchlistItem, RiskCard, ReviewAudit
from app.risk_company.auth import verify_ingest_token, create_session_cookie, verify_session_token

def test_default_database_url_is_portable():
    s = Settings(_env_file=None)
    assert "F:/" not in s.database_url
    assert s.database_url.startswith("sqlite:///")
    assert s.scheduler_timezone == "America/New_York"

def test_risk_tables_creation_and_wal(tmp_path):
    db_file = tmp_path / "test_desk.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
    Base.metadata.create_all(bind=engine)
    assert mode.lower() == "wal"
    assert WatchlistItem.__tablename__ == "watchlist_items"
    assert RiskCard.__tablename__ == "risk_cards"
    assert ReviewAudit.__tablename__ == "review_audits"

def test_ingest_token_and_session_cookie():
    with pytest.raises(HTTPException) as exc:
        verify_ingest_token("wrong", expected_token="secret123")
    assert exc.value.status_code == 401
    verify_ingest_token("secret123", expected_token="secret123")
    token = create_session_cookie("pass123", secret="k")
    assert verify_session_token(token, secret="k") is True
    assert verify_session_token("bad.token", secret="k") is False
```

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_config_and_db.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company'`

- [ ] **Step 3: Update `app/core/config.py`, `app/models/database.py`, `app/risk_company/models.py`, `app/risk_company/auth.py`, and `main.py`**
- 在 `app/core/config.py` 修复 `database_url` 并增加 NAS/风控配置项；在 `app/models/database.py` 为 SQLite 连接自动启用 `PRAGMA journal_mode=WAL` 与 `PRAGMA busy_timeout=5000`；在 `app/risk_company/models.py` 定义 7 张 ORM 表并在 `create_tables()` 前导入以确保建表；在 `app/risk_company/auth.py` 基于 HMAC-SHA256 实现会话 Cookie 签发/校验与 `INGEST_TOKEN` 校验；在 `main.py` 改为 `try/except ImportError` 可选挂载旧 `app.api.routes`，并支持 `frontend/dist` 静态资源托管（当目录存在时）。

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_config_and_db.py --no-cov -v`
Expected: PASS (3 passed)

---

### Task 2: 自有数据源接入层、XNYS 新鲜度检查与内置种子样本

**Files:**
- Create: `app/risk_company/data_providers/__init__.py`
- Create: `app/risk_company/data_providers/schemas.py`
- Create: `app/risk_company/data_providers/provider.py`
- Create: `app/risk_company/data_providers/seed_data.py`
- Test: `tests/risk_company/test_data_provider.py`

**Interfaces:**
- Consumes: `app/core/config.py` (`settings.user_feeds_dir`), `app/models/models.py` (`GoldPrice`, `MacroIndicators`, `MarketFlows`, `News`)
- Produces:
  - `schemas.py`: `AssetClass` (`STOCK`, `ETF`, `PM_ETF`), `HorizonTag` (`ALLOCATION`, `SWING`), `FeedEvent`, `AssetMetadata`, `MarketDataBundle`, `IngestFeedRequest`
  - `provider.py`: `UserFeedDataProvider(feeds_dir: Path, db_session: Optional[Session] = None)`, `load_bundle(symbol: str, asset_class: AssetClass, as_of_date: Optional[date] = None) -> MarketDataBundle`, `load_reference_series(name: str) -> pd.DataFrame`, `load_factors() -> Optional[pd.DataFrame]`, `check_freshness(last_bar_date: Optional[date], as_of_date: Optional[date] = None) -> tuple[bool, Optional[date]]`, `save_ingested_feed(payload: IngestFeedRequest) -> Path`
  - `seed_data.py`: `ensure_seed_samples(feeds_dir: Path) -> List[str]`（生成 `GLD`, `SLV`, `UGL`, `SPY`, `IWM`, `IWD`, `IWF`, `AAPL`, `REDFLAG`, `HPREM` 及 `XAUUSD`, `DFII10`, `DTWEXBGS`, `VIX`, `events/macro.json`）

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_data_provider.py`**

```python
from datetime import date
import pandas as pd
from app.risk_company.data_providers.schemas import AssetClass, IngestFeedRequest
from app.risk_company.data_providers.provider import UserFeedDataProvider, check_freshness
from app.risk_company.data_providers.seed_data import ensure_seed_samples

def test_seed_samples_and_load_bundle(tmp_path):
    seeded = ensure_seed_samples(tmp_path)
    assert "GLD" in seeded and "REDFLAG" in seeded and "HPREM" in seeded
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    assert len(bundle.bars) >= 250
    assert bundle.metadata.structure_type == "PHYSICAL"
    assert len(bundle.events) >= 1

def test_freshness_check_xnys_calendar():
    # 2026-12-02 is Wednesday; previous completed session on 2026-12-02 before close or 2026-12-03 is 2026-12-02
    is_stale, expected = check_freshness(last_bar_date=date(2026, 11, 20), as_of_date=date(2026, 12, 2))
    assert is_stale is True
    is_fresh, _ = check_freshness(last_bar_date=date(2026, 12, 2), as_of_date=date(2026, 12, 2))
    assert is_fresh is False

def test_http_ingest_writes_atomic_files(tmp_path):
    provider = UserFeedDataProvider(tmp_path)
    req = IngestFeedRequest(
        symbol="NVDA",
        asset_class=AssetClass.STOCK,
        bars=[{"date": "2026-12-01", "open": 130, "high": 135, "low": 129, "close": 134, "adj_close": 134, "volume": 50000000}],
        metadata={"name": "NVIDIA Corp", "sector": "Semiconductors"},
        events=[{"doc_id": "DOC-NVDA-1", "date": "2026-12-01", "title": "Guidance update", "summary": "Strong AI demand", "source": "Feed"}]
    )
    provider.save_ingested_feed(req)
    assert (tmp_path / "bars" / "NVDA.csv").exists()
    assert (tmp_path / "metadata" / "NVDA.json").exists()
    assert (tmp_path / "events" / "NVDA.json").exists()
```

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_data_provider.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.data_providers'`

- [ ] **Step 3: Implement schemas, `UserFeedDataProvider`, XNYS freshness check, SQLite legacy fallback, and `seed_data.py`**

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_data_provider.py --no-cov -v`
Expected: PASS (3 passed)

---

### Task 3: 第 1 部门 — 确定性量化风险计算引擎与三资产规则引擎

**Files:**
- Create: `app/risk_company/quant/__init__.py`
- Create: `app/risk_company/quant/schemas.py`
- Create: `app/risk_company/quant/calculator.py`
- Create: `app/risk_company/quant/rules.py`
- Test: `tests/risk_company/test_quant_engine.py`

**Interfaces:**
- Consumes: `app/risk_company/data_providers/schemas.py` (`MarketDataBundle`, `AssetClass`, `HorizonTag`), `UserFeedDataProvider`
- Produces:
  - `quant/schemas.py`: `MetricStatus`, `QuantMetric`, `QuantSnapshot`, `RuleTrigger`, `RuleEvaluationResult`, `RuleThresholdsConfig`
  - `quant/calculator.py`: `compute_quant_snapshot(bundle: MarketDataBundle, provider: UserFeedDataProvider, horizon: HorizonTag, watchlist_holdings: Optional[Dict[str, Dict[str, float]]] = None, as_of_date: Optional[date] = None) -> QuantSnapshot`
  - `quant/rules.py`: `evaluate_rules(snapshot: QuantSnapshot, bundle: MarketDataBundle, horizon: HorizonTag, config: Optional[RuleThresholdsConfig] = None) -> RuleEvaluationResult`

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_quant_engine.py`**
  覆盖所有 3 类资产的数学计算（含手算校验）、短历史降级（Review Focus 1）、缺失字段降级（Corwin-Schultz 代理与缺失因子回退）、以及 `[配置]` vs `[波段]` 硬红线一票否决。

```python
from datetime import date, timedelta
import pandas as pd
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag, MarketDataBundle, AssetMetadata
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules

def test_short_history_and_missing_optional_fields_never_crash(tmp_path):
    bars = pd.DataFrame([
        {"date": (date(2026, 10, 1) + timedelta(days=i)).isoformat(), "open": 100+i*0.2, "high": 101+i*0.2, "low": 99+i*0.2, "close": 100.5+i*0.2, "adj_close": 100.5+i*0.2, "volume": 1_000_000}
        for i in range(45)
    ])
    bundle = MarketDataBundle(
        symbol="NEWIPO",
        asset_class=AssetClass.STOCK,
        bars=bars,
        metadata=AssetMetadata(symbol="NEWIPO", asset_class=AssetClass.STOCK, name="New IPO"),
        events=[],
        macro_events=[],
        is_stale=False,
    )
    provider = UserFeedDataProvider(tmp_path)
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 11, 15))
    assert snap.metrics["Q-GEN-VOL250"].status.value == "SHORT_HISTORY"
    assert snap.metrics["Q-GEN-SPREAD"].status.value == "UNAVAILABLE_DEGRADED"
    assert snap.metrics["Q-GEN-SPREAD"].value is not None  # Corwin-Schultz fallback

def test_leveraged_pm_etf_and_troubled_stock_veto(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    ugl_bundle = provider.load_bundle("UGL", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    ugl_snap = compute_quant_snapshot(ugl_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    ugl_rules = evaluate_rules(ugl_snap, ugl_bundle, HorizonTag.ALLOCATION)
    assert ugl_rules.forced_high_red is True
    assert any("杠杆" in v.message for v in ugl_rules.red_vetoes)

    red_bundle = provider.load_bundle("REDFLAG", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    red_snap = compute_quant_snapshot(red_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    red_rules = evaluate_rules(red_snap, red_bundle, HorizonTag.ALLOCATION)
    assert red_rules.forced_high_red is True

def test_swing_earnings_and_macro_window_alerts(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    aapl_bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    aapl_bundle.metadata.next_earnings_date = date(2026, 12, 4)  # within 5 XNYS trading days
    snap = compute_quant_snapshot(aapl_bundle, provider, HorizonTag.SWING, as_of_date=date(2026, 12, 2))
    res = evaluate_rules(snap, aapl_bundle, HorizonTag.SWING)
    assert res.forced_high_red is True
```

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_quant_engine.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.quant'`

- [ ] **Step 3: Implement `quant/schemas.py`, `quant/calculator.py`, and `quant/rules.py`**
  严格实现：基础通用指标、FF3/代理 ETF/单因子三级降级、Corwin-Schultz 高低价价差代理、ETF 折溢价/CR10/重叠度/跟踪误差、PM_ETF TIPS/DXY 相关性与避险失效标记、以及 `[配置]`/`[波段]` 规则引擎。

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_quant_engine.py --no-cov -v`
Expected: PASS (3 passed)

---

### Task 4: 高低模型分层路由与离线确定性降级网关

**Files:**
- Create: `app/risk_company/llm/__init__.py`
- Create: `app/risk_company/llm/router.py`
- Test: `tests/risk_company/test_llm_router.py`

**Interfaces:**
- Consumes: `app/core/config.py` (`settings`)
- Produces:
  - `llm/router.py`: `ModelTier` (`FAST`, `REASONING`), `LLMResponse` (`content`, `parsed_json`, `mode`: `"LIVE" | "RULE_BASED_FALLBACK"`, `model_name`, `tokens_used`), `LLMRouter(max_calls_per_run: int = 12, timeout_seconds: float = 30.0)`, `async generate_structured(tier: ModelTier, system_prompt: str, user_prompt: str, schema_cls: Type[BaseModel], fallback_fn: Callable[[], BaseModel]) -> tuple[BaseModel, str]`

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_llm_router.py`**

```python
import pytest
from pydantic import BaseModel
from app.risk_company.llm.router import LLMRouter, ModelTier

class SampleOut(BaseModel):
    summary: str
    score: int

@pytest.mark.asyncio
async def test_router_falls_back_when_no_api_key():
    router = LLMRouter(provider="none", openai_api_key="", gemini_api_key="")
    res, mode = await router.generate_structured(
        tier=ModelTier.FAST,
        system_prompt="test",
        user_prompt="test",
        schema_cls=SampleOut,
        fallback_fn=lambda: SampleOut(summary="offline", score=50),
    )
    assert mode == "RULE_BASED_FALLBACK"
    assert res.summary == "offline"

@pytest.mark.asyncio
async def test_router_enforces_call_cap_and_handles_http_error(monkeypatch):
    router = LLMRouter(provider="openai", openai_api_key="k", max_calls_per_run=1)
    async def broken_call(*args, **kwargs):
        raise TimeoutError("network down")
    monkeypatch.setattr(router, "_call_openai", broken_call)
    res, mode = await router.generate_structured(
        tier=ModelTier.REASONING,
        system_prompt="s",
        user_prompt="u",
        schema_cls=SampleOut,
        fallback_fn=lambda: SampleOut(summary="safe-fallback", score=90),
    )
    assert mode == "RULE_BASED_FALLBACK"
    assert res.summary == "safe-fallback"
```

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_llm_router.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.llm'`

- [ ] **Step 3: Implement `app/risk_company/llm/router.py`**
  支持 OpenAI 兼容 HTTP 调用、Gemini SDK 调用、JSON 清洗与一次重试、断网/超时/超额调用自动回退 `fallback_fn` 并标记 `RULE_BASED_FALLBACK`。

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_llm_router.py --no-cov -v`
Expected: PASS (2 passed)

---

### Task 5: 第 2、3、4 部门 — 4 路并行专项分析、多空对抗辩论、三视角风控与行级溯源校验器

**Files:**
- Create: `app/risk_company/agents/__init__.py`
- Create: `app/risk_company/agents/schemas.py`
- Create: `app/risk_company/agents/specialists.py`
- Create: `app/risk_company/agents/debate.py`
- Create: `app/risk_company/agents/risk_compliance.py`
- Test: `tests/risk_company/test_agents_and_provenance.py`

**Interfaces:**
- Consumes: `QuantSnapshot`, `RuleEvaluationResult`, `MarketDataBundle`, `LLMRouter`
- Produces:
  - `agents/schemas.py`: `RiskRating` (`LOW_GREEN`, `MEDIUM_YELLOW`, `HIGH_RED`), `SpecialistReport`, `DebateTranscript`, `PerspectiveAssessment`, `ProvenanceIssue`, `RiskAssessmentResult`
  - `agents/specialists.py`: `async run_specialist_briefs(snapshot, bundle, horizon, router, focus_note="") -> tuple[List[SpecialistReport], str]`
  - `agents/debate.py`: `async run_bull_bear_debate(snapshot, briefs, rules, horizon, router, rounds=2) -> tuple[DebateTranscript, str]`
  - `agents/risk_compliance.py`: `verify_provenance(claims_with_refs, snapshot, bundle) -> List[ProvenanceIssue]`, `async run_risk_and_provenance(snapshot, bundle, briefs, debate, rules, horizon, router) -> tuple[RiskAssessmentResult, str]`

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_agents_and_provenance.py`**
  验证：1) 4 路并行执行产出结构化简报；2) 即使 AI 试图给命中硬红线的标的评 `LOW_GREEN`，`run_risk_and_provenance` 必须强制覆写为 `HIGH_RED`（Review Focus 2）；3) `verify_provenance` 能抓出不存在的 `Q-FAKE-999` 与篡改数值并触发重生成或标 `[⚠️ 溯源未通过]`。

```python
import pytest
from datetime import date
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.llm.router import LLMRouter
from app.risk_company.agents.schemas import RiskRating, PerspectiveAssessment, RiskAssessmentDraft, ClaimRef
from app.risk_company.agents.specialists import run_specialist_briefs
from app.risk_company.agents.debate import run_bull_bear_debate
from app.risk_company.agents.risk_compliance import run_risk_and_provenance, verify_provenance

@pytest.mark.asyncio
async def test_provenance_catches_fake_ref_and_hard_veto_overrides_ai(tmp_path, monkeypatch):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("UGL", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    router = LLMRouter(provider="none")

    briefs, _ = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, router)
    assert len(briefs) == 4
    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=2)
    assert len(debate.rounds) == 2

    issues = verify_provenance([ClaimRef(text="Fake claim", evidence_refs=["Q-FAKE-999"])], snap, bundle)
    assert len(issues) == 1

    # Simulate an AI draft returning LOW_GREEN despite forced_high_red=True and a fake ref
    async def fake_generate(*args, **kwargs):
        draft = RiskAssessmentDraft(
            perspectives=[
                PerspectiveAssessment(perspective="conservative", rating=RiskRating.LOW_GREEN, rationale="Looks fine", evidence_refs=["Q-FAKE-999"]),
                PerspectiveAssessment(perspective="neutral", rating=RiskRating.LOW_GREEN, rationale="Looks fine", evidence_refs=["Q-GEN-VOL20"]),
                PerspectiveAssessment(perspective="aggressive", rating=RiskRating.LOW_GREEN, rationale="Looks fine", evidence_refs=["Q-GEN-VOL20"]),
            ],
            executive_summary="Safe to buy",
            claims=[ClaimRef(text="All safe", evidence_refs=["Q-FAKE-999"])],
        )
        return draft, "LIVE"
    monkeypatch.setattr(router, "generate_structured", fake_generate)

    final_risk, _ = await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)
    assert final_risk.final_rating == RiskRating.HIGH_RED
    assert final_risk.provenance_passed is False
    assert "[⚠️ 溯源未通过]" in final_risk.executive_summary
```

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_agents_and_provenance.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.agents'`

- [ ] **Step 3: Implement `agents/schemas.py`, `specialists.py`, `debate.py`, `risk_compliance.py`**

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_agents_and_provenance.py --no-cov -v`
Expected: PASS (1 passed)

---

### Task 6: 同构 StateGraph 编排引擎、SQLite Checkpoint 恢复与 HITL 中断签发

**Files:**
- Create: `app/risk_company/orchestrator/__init__.py`
- Create: `app/risk_company/orchestrator/state.py`
- Create: `app/risk_company/orchestrator/graph.py`
- Create: `app/risk_company/orchestrator/runner.py`
- Test: `tests/risk_company/test_orchestrator.py`

**Interfaces:**
- Consumes: `models.py` (`WorkflowRun`, `WorkflowCheckpoint`, `RiskCard`, `ReviewAudit`), `data_providers`, `quant`, `agents`, `llm`
- Produces:
  - `graph.py`: `StateGraph`, `CompiledGraph` (`invoke`, `resume`, checkpoint persistence)
  - `runner.py`: `RiskWorkflowRunner(db_session_factory, feeds_dir, router)`, `async run_radar(symbols, as_of_date=None)`, `async run_deep_dive(symbol, asset_class, horizon, focus_note="", as_of_date=None) -> str (run_id)`, `async resume_interrupted_runs()`, `submit_human_decision(db, card_id, decision, notes) -> RiskCard`

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_orchestrator.py`**
  测试：1) `radar` 模式只跑 `quant_node` 且零大模型调用；2) `deep` 模式中断于 `human_review` 生成 `PENDING_REVIEW` 体检卡，提交人类签发后写入不可变 `ReviewAudit` SHA-256 哈希；3) 模拟中途崩溃重启后从 Checkpoint 恢复时不重复执行已完成节点（Review Focus 4）。

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_orchestrator.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.orchestrator'`

- [ ] **Step 3: Implement `state.py`, `graph.py`, `runner.py`**

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_orchestrator.py --no-cov -v`
Expected: PASS

---

### Task 7: 第 5 部门 — 分层成熟期周度复盘引擎、APScheduler 定时调度与 SQLite 安全备份

**Files:**
- Create: `app/risk_company/review/__init__.py`
- Create: `app/risk_company/review/backtest.py`
- Create: `app/risk_company/scheduler.py`
- Test: `tests/risk_company/test_weekly_backtest.py`

**Interfaces:**
- Consumes: `models.py` (`RiskCard`, `ReviewAudit`, `WeeklyBacktest`, `RuleConfig`), `UserFeedDataProvider`, `RiskWorkflowRunner`
- Produces:
  - `review/backtest.py`: `run_weekly_backtest(db, provider, as_of_date=None) -> WeeklyBacktest`（实现 5D / 20D / 60D 成熟期队列筛选、真实回撤 vs 事前 95% VaR/ES 核验、AI vs 人工双轨对账与阈值校准建议）
  - `scheduler.py`: `backup_sqlite_db(db_path, backups_dir, keep=14) -> Path`, `RiskScheduler`（APScheduler `AsyncIOScheduler` 注册 4 个默认定时任务并支持动态重配时间）

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_weekly_backtest.py`**
  测试：未满 5D（波段）或 20D（配置）的卡片保持 `PENDING_MATURITY` 不参与校准（Review Focus 3）；已到期卡片准确计算排雷命中率、识别“AI 绿灯 + 人工否决 + 事后暴跌”信号并输出收紧阈值建议；验证 SQLite 在线备份保留 14 份裁剪逻辑。

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_weekly_backtest.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.review'`

- [ ] **Step 3: Implement `review/backtest.py` and `scheduler.py`**

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_weekly_backtest.py --no-cov -v`
Expected: PASS

---

### Task 8: FastAPI 风控工作台 API 接口层与鉴权集成

**Files:**
- Create: `app/risk_company/schemas.py`
- Create: `app/risk_company/api.py`
- Modify: `main.py`
- Test: `tests/risk_company/test_risk_api.py`

**Interfaces:**
- Consumes: `auth.py`, `models.py`, `data_providers`, `orchestrator/runner.py`, `review/backtest.py`, `scheduler.py`
- Produces: `/api/v1/risk/...` 完整 REST API（鉴权登录、观察池 CRUD、轻量雷达、点名深检、运行流状态、待审体检卡与 HITL 签发、档案、周度复盘与阈值应用、HTTP 数据投喂 `/feeds/ingest`、系统健康与手动备份）。

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_risk_api.py`**
  使用 FastAPI `TestClient` 端到端测试：登录密码保护开启时的 401 拦截与登录后 Cookie 放行；观察池增删与标签切换；触发全池雷达（返回数据过期标记检查）；触发点名深检（`AAPL`）→ 轮询拿到 `PENDING_REVIEW` 体检卡 → 提交 `APPROVE` 裁决并验证不可变 `ReviewAudit` 与不可重复签发 409；`POST /feeds/ingest` 令牌鉴权；运行周度复盘接口。

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_risk_api.py --no-cov -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.risk_company.api'`

- [ ] **Step 3: Implement `app/risk_company/schemas.py`, `app/risk_company/api.py`, and mount router in `main.py`**

- [ ] **Step 4: Run test to verify it passes**
Run: `python -m pytest tests/risk_company/test_risk_api.py --no-cov -v`
Expected: PASS

---

### Task 9: 原生前端 Web 工作台升级（Vanilla HTML/CSS/JS）与 NAS 单容器部署配置

**Files:**
- Modify: `frontend/index.html`
- Modify: `frontend/src/main.js`
- Modify: `frontend/src/api.js`
- Modify: `frontend/src/styles/theme.css`
- Modify: `frontend/src/styles/components.css`
- Create: `frontend/src/components/terminal.js`
- Create: `frontend/src/views/inbox.js`
- Create: `frontend/src/views/radar.js`
- Create: `frontend/src/views/deepDive.js`
- Create: `frontend/src/views/archive.js`
- Create: `frontend/src/views/settings.js`
- Create: `requirements-nas.txt`
- Create: `Dockerfile.nas`
- Create: `docker-compose.nas.yml`
- Create: `.env.example`
- Test: `tests/risk_company/test_frontend_serving.py`

**Interfaces:**
- Consumes: Task 8 `/api/v1/risk/...` 接口
- Produces: 构建后位于 `frontend/dist/` 的完整 5 视图风控总控台 + FastAPI 同端口静态托管与 SPA 回退 + NAS 部署文件。

- [ ] **Step 1: Write the failing test in `tests/risk_company/test_frontend_serving.py`**
  验证 `GET /` 返回构建后的工作台 HTML 页面（含中文标题且不再是旧的 `GoldDash`），且 `/api/v1/risk/system/status` 与静态资源可同端口访问。

- [ ] **Step 2: Run test to verify it fails**
Run: `python -m pytest tests/risk_company/test_frontend_serving.py --no-cov -v`
Expected: FAIL (root `/` returns JSON instead of frontend HTML / old title)

- [ ] **Step 3: Implement 5 frontend views (`inbox`, `radar`, `deepDive`, `archive`, `settings`), real workflow terminal log drawer, auth gate modal, and build `frontend/dist`; create `requirements-nas.txt`, `Dockerfile.nas`, `docker-compose.nas.yml`, `.env.example`; wire static serving in `main.py`**

- [ ] **Step 4: Build frontend and verify tests pass**
Run: `npm run build` (Cwd: `frontend`) and `python -m pytest tests/risk_company/ --no-cov -v`
Expected: Vite build succeeds cleanly (`dist/` generated) and all tests in `tests/risk_company/` PASS.
