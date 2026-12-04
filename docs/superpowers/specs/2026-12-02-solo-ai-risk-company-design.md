# 1人AI财经风险分析公司（Solo AI Risk Desk）系统设计文档

- **日期**：2026-12-02（v2：已纳入市场范围、数据粒度与 NAS 部署决策）
- **规模定位**：完整轻量级项目改造（Project）
- **使用对象**：100% 创始人本人自用（唯一人类总控与终审官）
- **业务范围**：**美股个股 + 美股上市 ETF（含主流贵金属 ETF）** 的**潜在标的入场前风险评估**
- **运行形态**：部署在创始人的 NAS 上 24 小时运行的本地 Web 工作台

---

## 1. 背景与建设意图（Intent & Why）

创始人要以“1人公司”形态建立一套聚焦**美股、美股 ETF 与主流贵金属 ETF** 的入场前风险排雷体系。数据由创始人自行安排（日线行情 + 资讯/财务摘要），本项目负责公司架构、部门职能与端到端工作流，并落地为 NAS 上常驻运行的 Web 工作台。

两大痛点决定了架构：
1. **单人精力有限**：跨资产排雷（宏观驱动的贵金属 ETF、基本面驱动的个股、结构复杂的 ETF）容易漏掉尾部回撤、流动性错配与事件跳空窗口。
2. **单一聊天大模型不可靠**：心算指标易错，且存在“顺从偏差”（顺着提问找利好）与无出处幻觉。

因此采用 **“1名人类总控 + 确定性 Python 量化 + 多智能体（并行分析 / 多空对抗 / 三视角溯源）”** 的分层主管架构：数字 100% 由代码计算，归因与漏洞挖掘交给对抗式多智能体，最终裁决权留给创始人（HITL）。

---

## 2. 目标、非目标与反目标

### 2.1 目标（Goals）
1. **落地 1+5 虚拟公司架构**：总控决策部（创始人）+ ①量化风控计算部 + ②专项情报分析部 + ③多空对抗辩论部 + ④独立风控与溯源质检部 + ⑤体检卡归档与周度复盘部。
2. **ABC 三合一、两档深度工作流**：
   - **A 点名深检**：随时输入任意美股/ETF 代码，跑完 5 部门全链路，产出《入场风险体检卡》。
   - **B 观察池周度全盘体检**：每周对观察池全部标的批量深检。
   - **C 日常轻量雷达**：每个美股交易日收盘后只跑第 1 部门（纯 Python、零 Token），越过阈值才亮灯，并可一键升级为深检。
3. **双周期口径**：默认中长线 **`[配置]`**，可打标签切换 **`[波段]`**，各部门自动切换权重与红线。
4. **承接创始人自有数据**：NAS 共享文件夹投喂 + HTTP 推送接口两种方式，指标缺失时自动降级，内置离线种子样本。
5. **NAS 常驻 Web 工作台**：观察池雷达、深检进度、一页纸体检卡终审签发、决策档案与周度复盘。

### 2.2 非目标（Non-Goals）
- **不做行情/新闻采集**：数据由创始人自行安排；原 [news_collector.py](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/app/services/news_collector.py) 等旧模块保留但不进入主链路与 NAS 镜像。
- **不做盘中/分钟级分析**：只处理日线（1D）数据；盘中类风险信号不在范围内。
- **不覆盖 A 股、港股或其他市场**；不做外汇折算。
- **不做自动下单**：系统只输出风险评级与依据。
- **不做对外运营**：无多用户、无水印、无对外合规文案、无外包管理。

### 2.3 反目标（出现即视为失败）
- **大模型心算任何定量指标**：波动率、回撤、VaR/ES、折溢价、相关性、因子 β 必须由第 1 部门代码算出并冻结在快照中。
- **放行无出处的结论**：关键数字与事件必须锚定快照指标 ID（如 `Q-ETF-PREM`）或资讯 ID（如 `DOC-003`），否则拦截或标 `[⚠️ 溯源未通过]`。
- **日常雷达调用大模型**：日常巡检必须零 Token。
- **把 NAS 拖垮**：不得在 NAS 镜像中引入 PyTorch/TensorFlow/Streamlit/Celery/Redis/PostgreSQL 等重依赖或多容器栈。
- **引入前端重框架**：遵守 [AGENTS.md](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/.agents/AGENTS.md)，前端保持 Vanilla HTML/CSS/JS（Vite 构建）。

---

## 3. 现状勘察与约束

1. **前端**：Streamlit `dashboard/` 已不存在，当前前端为 [frontend/](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/frontend/index.html)（Vite 5 + 原生 ES Modules + HSL 暗色主题），直接在此升级。
2. **后端**：[main.py](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/main.py)（FastAPI + SQLAlchemy）。[config.py](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/app/core/config.py) 默认数据库路径硬编码为失效的 `F:` 盘，需改为可配置的本地路径。
3. **旧路由依赖偏重**：[routes.py](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/app/api/routes.py) 在模块加载时实例化新闻采集、情感分析与预测服务（依赖 yfinance、bs4、sklearn 等，情感/预测模块还会引用 transformers/torch 类依赖）。NAS 镜像中旧路由改为**可选加载**（依赖缺失时跳过并记日志），不影响风控主链路。
4. **旧 Docker 栈过重**：现有 [docker-compose.yml](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/docker-compose.yml) 包含 PostgreSQL、Redis、Celery Worker/Beat、Flower、Nginx、Streamlit 共 8 个服务，[Dockerfile](file:///c:/Users/raylan/.gemini/antigravity/scratch/spec-kit-demo/Dockerfile) 基于 Python 3.9 并安装完整 `requirements.txt`（含 torch/tensorflow）。不适合 NAS，**新增独立的精简部署文件，旧文件保持不动**。
5. **开发环境**：Python 3.12 + Node 26，已具备 `fastapi`、`uvicorn`、`SQLAlchemy`、`APScheduler`、`numpy`、`pandas`、`scipy`、`statsmodels`、`exchange_calendars`、`openai`、`google-generativeai`、`httpx`、`pytest`；未安装 `langgraph`。
6. **非 git 仓库**：工作区当前不是 git 仓库，设计文档无法提交（实施阶段可按需初始化）。

---

## 4. 备选方案（Approaches）

| 方案 | 内容 | 权衡 | 结论 |
| :--- | :--- | :--- | :--- |
| 路径 1：纯架构与 SOP 文档 | 组织图、技能表、红线、Prompt 模板，不写代码 | 立即可读，但需自行拼装 | 未采用 |
| 路径 2：CLI 极简引擎 | 命令行触发，输出 Markdown 体检卡 | 省前端，但没有雷达总览与终审界面 | 未采用 |
| **路径 3：本地 Web 工作台** | FastAPI + `frontend/` 落地 5 部门流水线、定时雷达与总控台 | 工程量最大，但实现“AI 跑脏活 + 创始人一页纸终审” | **创始人选定** |

---

## 5. 组织架构与部门职能（1 + 5）

```mermaid
flowchart TD
    CEO["总控决策部: 创始人 (Web 终审台)"]
    ORCH["工作流中枢: 状态图 + SQLite 检查点"]
    D1["1. 量化风控计算部 (Python)"]
    D2["2. 专项情报分析部 (4 路并行 Agent)"]
    D3["3. 多空对抗辩论部 (看多 vs 看空)"]
    D4["4. 风控与溯源质检部 (三视角 + 溯源核验)"]
    D5["5. 体检卡归档与周度复盘部"]

    CEO <-->|"终审中断 / 签发"| ORCH
    ORCH --> D1
    D1 -->|"轻量雷达: 直接返回亮灯结果"| ORCH
    D1 -->|"深检: 进入 AI 流水线"| D2
    D2 --> D3
    D3 --> D4
    D4 --> D5
    D5 --> CEO
```

### 5.0 资产分类口径
| 资产类别代码 | 范围 | 例子 |
| :--- | :--- | :--- |
| `STOCK` | 美股个股（NYSE / NASDAQ / NYSE American） | AAPL、NVDA |
| `ETF` | 美股上市的股票/债券/行业 ETF | SPY、QQQ、XLE、HYG |
| `PM_ETF` | 主流贵金属 ETF：实物支持型、期货型、杠杆/反向型；金矿股 ETF 归入此类但按“权益 + 金价 β”评估 | GLD、IAU、GLDM、SGOL、SLV、SIVR、PPLT、PALL；期货型 DBP；杠杆 UGL/AGQ/ZSL；矿业 GDX/GDXJ/SIL |

> 贵金属现货（XAUUSD、XAGUSD）与 COMEX 期货仅作为**可选参考序列**，用于计算贵金属 ETF 的跟踪偏差与宏观相关性，不作为可评估标的。

### 5.1 总控决策部（创始人）
维护观察池与周期标签；调整红线阈值；审阅 `PENDING_REVIEW` 状态的体检卡，裁决 **放行关注（APPROVE）/ 谨慎观察（WATCH）/ 一票否决（REJECT）** 并写批注；确认周度复盘给出的阈值调整建议。

### 5.2 第 1 部门：量化风控计算部（纯 Python，零大模型）
- **统一口径**：交易日历使用 `exchange_calendars` 的 **XNYS**；时区 **America/New_York**；计价货币 **USD**；数据粒度 **日线**。
- **输出**：`QuantSnapshot`，每个指标有唯一锚点 ID（如 `Q-STK-VAR95`、`Q-PM-TIPS-CORR60`），并记录数据截止日与样本长度。
- **降级规则（架构师决策）**：
  1. 可选字段缺失时计算代理指标（如无买卖价差时用 Corwin-Schultz 高低价估计），并把原字段标为 `UNAVAILABLE_DEGRADED`；不报错、不让 AI 猜测。
  2. 历史长度不足（如新上市 < 250 个交易日）时，按可用样本计算并标注 `SHORT_HISTORY`，相应长窗口指标降级。
  3. **因子数据**：优先读取可选的 `factors/us_ff3.csv`（Fama-French 日频三因子）；没有则用代理 ETF 合成——市场 = SPY，规模 = IWM − SPY，价值 = IWD − IWF（需这些代码的日线在数据中）；仍缺失则只保留市场 β 并标注降级。

**各资产指标**

| 类别 | 基础必算（日线即可） | 有字段才计算（可选） |
| :--- | :--- | :--- |
| 通用（全部标的） | 20/60/250 日年化波动率；历史最大回撤、当前回撤与修复天数；95%/99% 历史模拟 VaR 与 ES；价格偏离 60 日均线的 Z 值；20/250 日均成交额；Amihud 非流动性；与 SPY 的 β 与 60 日相关性 | 买卖价差（`bid`/`ask` 收盘快照） |
| `STOCK` | 三因子 β（市场/规模/价值）与特质波动率；距下次财报的交易日数 | 连续两年自由现金流为负、资产负债率、非标准审计意见/持续经营疑虑、SEC 调查或财务重述、迟交 10-K/10-Q（NT 10-K）、内部人（Form 4）净卖出金额 |
| `ETF` | 收盘折溢价 $\pi_t = (p_t - NAV_t)/NAV_t$ 及 20 日中位数；相对基准的跟踪偏离与年化跟踪误差；晨星式风格回归 $r_{N,i} = \beta_0 + \beta_1 r_{B,i} + \beta_2 r_{S,i} + \beta_3 r_{V,i} + \varepsilon_i$；杠杆/反向结构标记 | 前十大持仓集中度 CR10；与观察池内其他 ETF 的持仓重叠率；成分股未来 5 个交易日内的财报集中度 |
| `PM_ETF` | 收盘折溢价；产品结构标记（实物 / 期货 / 杠杆反向 / 矿业）；与 10 年期 TIPS 实际利率、美元指数（DXY）、SPY 的 60 日滚动相关性及“避险相关性失效”标记；GLD/SLV 价格比（金银比代理）及历史分位；矿业 ETF 对 GLD 的 β | 对现货（XAUUSD 等）的跟踪偏离与年化拖累；ETF 持有量（吨数）变化；CFTC COT 净多头拥挤度分位；期货型产品的展期成本（期限结构） |

> **宏观序列**：TIPS 实际利率、DXY 作为宏观参考序列从数据目录读取（建议提供 FRED 的 `DFII10` 与 `DTWEXBGS`，或创始人自有等价序列）；缺失时相关性指标降级。宏观日历（CPI、非农、FOMC）从 `events/macro.json` 读取。

### 5.3 默认风控红线（第 1 部门规则引擎 + 第 4 部门评级依据，阈值可在配置页调整）

| 类别 | `[配置]` 中长线 | `[波段]` 附加 |
| :--- | :--- | :--- |
| `PM_ETF` | **否决**：杠杆/反向贵金属 ETF（UGL、AGQ、ZSL 等）。<br>**警戒**：实际利率 60 日持续上行且 DXY 走强；COT 拥挤度 > 90% 分位或价格偏离 60 日均线 > 2.5 倍标准差；白银/铂钯类 20 日波动率 > 黄金 ETF 的 2.5 倍；期货型产品展期成本显著（升水深）；收盘溢价 > 1%。 | **高危**：未来 3 个交易日内有 CPI / 非农 / FOMC。<br>**警戒**：收盘折溢价偏离 20 日中位数超过 3 倍 MAD。 |
| `STOCK` | **否决**：非标准审计意见或持续经营疑虑、SEC 调查或财务重述、迟交定期报告、连续两年自由现金流为负且资产负债率高、内部人大额净卖出。<br>**警戒**：最大回撤与 ES 显著劣于同行业 ETF 且无基本面改善。 | **高危**：未来 5 个交易日内发布财报。<br>**警戒**：20 日均成交额过低（默认 < 500 万美元）。 |
| `ETF` | **否决**：杠杆/反向 ETF；收盘溢价 > 3%；20 日均成交额过低（默认 < 100 万美元）。<br>**警戒**：CR10 > 60%；年化跟踪误差超标；与观察池已有 ETF 持仓重叠 > 50%。 | **高危**：前三大权重股在未来 5 个交易日内集中发布财报。<br>**警戒**：收盘折溢价与买卖价差（如有）同时较 20 日中位数翻倍（日线版“双层流动性错配”信号）。 |

### 5.4 第 2 部门：专项情报分析部（4 路并行，快速低价模型）
四个 Agent 并行读取快照与资讯，统一输出 JSON（核心风险点、缓冲因素、关键假设、`evidence_refs`）：
1. **贵金属 Agent**：央行购金、地缘避险持续性、金银分化、ETF 结构与持有量变化。
2. **股票 Agent**：财务质量、商业模式逆风、内部人/诉讼/监管事件、估值与业绩匹配。
3. **ETF Agent**：二级市场成交看似正常但成分流动性差（小盘、高收益债、新兴市场）的错配、重仓股传导、费率与跟踪损耗。
4. **宏观联动 Agent**：利率、美元、VIX 对标的的跨资产挤压。

> 单标深检时，主资产对应 Agent 与宏观 Agent 做完整分析，另外两路做轻量联动扫描（如个股深检时，贵金属 Agent 只看避险信号，ETF Agent 只看所属行业 ETF 资金与折溢价），控制成本与上下文长度。

### 5.5 第 3 部门：多空对抗辩论部（高阶推理模型）
基于同一快照与第 2 部门简报，默认 **2 轮**（可调为 1 轮）：看多方论证下行是否已计价、缓冲在哪；看空方攻击假设、给出尾部情景与流动性断裂触发点。产出《多空核心分歧》与《最大下行 / 流动性断裂触发条件》。

### 5.6 第 4 部门：独立风控与溯源质检部
1. **三视角评级**：保守 / 中性 / 激进三个视角结合周期标签与硬红线分别评级，聚合为 `LOW_GREEN`、`MEDIUM_YELLOW`、`HIGH_RED`。**任一硬否决红线命中，综合评级强制为 `HIGH_RED`**，AI 不能推翻。
2. **溯源核验**：先由 Python 校验所有 `evidence_refs` 是否存在于本次快照与资讯列表、引用数值是否一致；不通过则打回重生成 1 次，仍失败则在体检卡对应段落标 `[⚠️ 溯源未通过]`。

### 5.7 第 5 部门：体检卡归档与周度复盘部
1. **体检卡**：组装一页纸《入场风险体检卡》，状态置为 `PENDING_REVIEW`，进入首页待审队列。
2. **不可变留痕**：签发时把快照、辩论记录、溯源结果、评级与批注计算 SHA-256 后封存，只读。
3. **周度复盘（成熟期结算）**：
   - `[波段]` 标的签发满 **5 个交易日**、`[配置]` 标的满 **20 个交易日（初检）/ 60 个交易日（终检）** 才纳入结算（状态 `PENDING_MATURITY` → `MATURED`）。
   - **风险兑现判定**：窗口内实际最大回撤超过签发时快照的 95% VaR/ES 推算值，或超过配置的固定回撤阈值。
   - **双轨对账**：分别统计 AI 原始评级与创始人裁决的命中情况，重点提取“AI 绿灯但事后兑现风险”（建议收紧）与“AI 红灯但事后平稳”（建议放宽）两类信号，生成阈值调整建议，由创始人确认后生效。

---

## 6. 技术架构

### 6.1 工作流引擎（架构师决策）
不新增 `langgraph` 依赖，在 `app/risk_company/orchestrator/` 用 `asyncio` + SQLAlchemy 实现与 LangGraph 同构的 `StateGraph`：节点为纯函数 `(state) -> dict`；支持并行分支、条件路由（雷达早退 / 深检全流程）、每步检查点落库（断点续跑、历史回放），以及在终审节点的中断与 API 恢复。NAS 重启后，未完成的运行从最后检查点续跑。日后需要时可替换为 `langgraph`。

### 6.2 模型路由与离线降级（`app/risk_company/llm/`）
`LLMRouter` 通过 `.env` 配置：OpenAI 兼容接口（分别指定 `FAST_MODEL` 与 `REASONING_MODEL`）或 Google Gemini。未配置密钥或 NAS 断网时，自动切到 **规则仿真模式（`RULE_BASED_FALLBACK`）**，按快照与资讯生成模板化结论并在体检卡上标注“离线规则模式”，保证流程可跑通、测试可离线执行。单次深检设调用次数上限与超时，NAS 上同时最多运行 2 个深检。

### 6.3 数据接入契约（`app/risk_company/data_providers/`）
**接入方式（架构师决策：两种都支持）**：
1. **NAS 共享文件夹投喂**：容器挂载 NAS 上的 `user_feeds` 共享文件夹，创始人的数据脚本（在 NAS 或其他电脑上，通过 SMB 写入）按约定放文件即可。
2. **HTTP 推送**：`POST /api/v1/risk/feeds/ingest`（带访问令牌）直接推送 JSON，系统写入同一目录结构。

**目录约定（`user_feeds/`）**：
| 路径 | 内容 |
| :--- | :--- |
| `bars/{SYMBOL}.csv` | 日线：`date, open, high, low, close, adj_close, volume`；可选 `nav, bid, ask, shares_outstanding` |
| `reference/{SERIES}.csv` | 参考序列：`date, value`，如 `XAUUSD`、`XAGUSD`、`DFII10`、`DTWEXBGS`、`VIX` |
| `factors/us_ff3.csv` | 可选：`date, mkt_rf, smb, hml, rf` |
| `metadata/{SYMBOL}.json` | 资产类别、名称、行业；个股财务摘要（自由现金流、负债率、审计意见、SEC 事件、迟交报告、内部人交易、下次财报日）；ETF 结构（基准代码、杠杆倍数、是否实物支持、费率、前十大持仓及权重、持有量） |
| `events/{SYMBOL}.json`、`events/macro.json` | 资讯与日历：每条含 `doc_id, date, title, summary, source`；宏观日历条目含事件类型与日期 |

另外：兼容读取现有 SQLite 中的 `gold_prices`、`macro_indicators`、`market_flows`、`news` 表作为参考序列；内置 **种子样本**（GLD、SLV、UGL、SPY、一只健康大盘股、一只财务暴雷样例股、一只高溢价 ETF），首次启动即可体验完整流程。每次运行前做数据新鲜度检查：最新日线早于上一个 XNYS 交易日则在雷达表标记“数据过期”。

### 6.4 NAS 部署（架构师决策）
- **单容器**：新增 `Dockerfile.nas` 与 `docker-compose.nas.yml`，基于 `python:3.12-slim`（同时支持 x86-64 与 ARM64 架构的 NAS）。多阶段构建：Node 阶段构建 `frontend/dist`，运行阶段由 FastAPI 同端口提供静态页面与 API（默认端口 8080），无需 Nginx。
- **精简依赖**：新增 `requirements-nas.txt`，仅含风控主链路所需包（FastAPI、uvicorn、SQLAlchemy、APScheduler、numpy、pandas、scipy、statsmodels、exchange_calendars、httpx、pydantic-settings、LLM SDK 等），不含 torch / tensorflow / streamlit / celery / redis / psycopg2。
- **持久化**：挂载 NAS 卷 `/data`：`/data/risk_desk.db`（SQLite，开启 WAL）、`/data/user_feeds/`、`/data/backups/`、`/data/logs/`。每日自动备份数据库，保留 14 份。
- **常驻与自愈**：`restart: unless-stopped`、健康检查接口、容器时区 `TZ=America/New_York`。
- **定时任务（APScheduler，进程内，时间可在配置页修改）**：
  | 任务 | 默认时间（美东） |
  | :--- | :--- |
  | 日常轻量雷达 C | XNYS 交易日 18:00（留出数据落地时间）；HTTP 推送新数据后也可自动触发 |
  | 观察池周度深检 B | 每周六 09:00 |
  | 周度复盘 | 每周日 18:00 |
  | 数据库备份 | 每日 03:00 |
- **访问安全**：虽为自用，但 NAS 24 小时在线，默认仅局域网访问，并启用**单用户访问密码**（`.env` 中 `DESK_PASSWORD`，登录后发会话 Cookie；HTTP 推送接口使用独立 `INGEST_TOKEN`）。如需外网访问，建议走 NAS 自带 VPN 或 Tailscale，不建议路由器端口转发。
- **开发机兼容**：同一套代码在 Windows 开发机上可直接 `python main.py` 运行，数据库与数据目录走 `.env` 配置。

### 6.5 Web 工作台（`frontend/`，Vanilla HTML/CSS/JS）
沿用暗色金融终端风格，左侧导航 + 顶栏 + 底部实时运行日志窗（替换现有模拟日志为真实运行事件）：
1. **🎯 待审总控台（首页）**：待签发体检卡列表与详情——红/黄/绿评级灯、周期标签、命中红线条、核心量化指标卡、多空分歧双栏、三视角评级徽章、可悬停查看出处的溯源锚点；底部签发区（放行关注 / 谨慎观察 / 一票否决 + 批注）。
2. **📡 观察池与雷达**：增删标的、切换周期标签、显示数据新鲜度；“运行轻量雷达（0 Token）”与“运行全池深检”按钮；指标表格与异动高亮，可一键升级深检。
3. **🧪 点名深检**：输入代码、选择资产类别与周期、可写临时关注点；实时显示 5 部门执行时间轴，完成后打开体检卡。
4. **📜 决策档案与复盘**：已签发体检卡只读详情（含 SHA-256）；复盘面板展示成熟期结算结果、AI 与人工命中对比、阈值调整建议（一键确认）。
5. **⚙️ 规则与系统**：红线阈值、辩论轮数、定时任务时间、LLM 路由状态、数据源健康检查、最近备份。

---

## 7. 留给实施阶段的决定
- 新增数据表（观察池、运行记录、检查点、体检卡、审计留痕、复盘结果、配置）的字段与索引；
- `/api/v1/risk/...` 下各接口的 Pydantic 模型；原 `/api/v1/health` 等接口保持可用；
- 前端模块拆分与原生 SVG 微图表样式；
- 各 Agent 提示词措辞（须服从 JSON 结构与 `evidence_refs` 约束）；
- 种子样本的具体数值构造、APScheduler 重试参数、日志轮转策略。
