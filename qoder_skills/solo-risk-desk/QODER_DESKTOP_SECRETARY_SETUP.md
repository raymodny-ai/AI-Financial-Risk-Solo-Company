# Qoder CN Desktop「首席执行秘书」专属智能体融合与配置指南

本指南帮助你把 **Solo AI Risk Desk v7.0** 的 **0 号位首席执行秘书** 以 **独立专属智能体（`chief-secretary`）** 形态原生接入 Qoder CN（支持文件级子智能体 + Desktop UI 侧边栏独立智能体 + 智能体团队 Agent Team）。

---

## 一、双层融合架构（为什么这样分最稳）

| 层级 | 载体 | 职责边界 | 工具层硬隔离（安全锁） |
| :--- | :--- | :--- | :--- |
| **专属智能体层（日常中枢）** | **`chief-secretary`**（0 号位首席执行秘书） | 盘前晨报(`08:45 ET`)、盘中 20 分钟哨兵播报、盘后复盘(`18:15 ET`)、贵金属全栈刷新与新视角、观察池维护、轻量雷达、24h 新闻/PDF | **允许**：仅 14 个秘书只读/行政类 MCP 工具 + `Read`<br>**硬禁用**：`Write` / `Edit` / `Bash` / `risk_submit_decision` / `risk_save_card` / `risk_mirofish_submit_sim` |
| **主投研会话层（深检与终审）** | **默认主智能体 + `solo-risk-desk` 技能** | 单标的四道门禁深度体检（第 1–4 部门 6 席专家、多空对抗、数字溯源）、MiroFish 沙盘推演、创始人 Gate 4 终审签发与红灯覆写归因 | 拥有完整 22 个 `solo-ai-risk-desk` MCP + `trendradar` + `worldmonitor` 工具 |

**三大收益**：
1. **上下文零污染**：日常早晚报、盘中盯盘和观察池闲聊全部沉淀在「首席执行秘书」独立上下文里，绝不把深度投研会话撑爆；
2. **安全铁律从“靠提示词”升级为“工具层锁死”**：秘书智能体物理层面没有 `risk_submit_decision`、`Write`、`Bash` 权限，不可能越权代签、改红线或改代码；
3. **模型灵活解耦**：不写死 `model`（继承当前会话选择），平时秘书可挂轻量 **35B（`qwen4-35b-a3b`）** 秒级回应，需要深度交叉解读贵金属或宏观时切 **125B（`qwen38-flash-next`）**。

---

## 二、文件级自定义智能体（已自动同步到三端）

标准定义文件已自动部署至以下 4 处，打开 Qoder CLI / IDE 或在对话中直接 `@chief-secretary` / 委派给「首席执行秘书」即可生效：

1. **项目仓库（Git 版本控制）**：`.qoder/agents/chief-secretary.md`（镜像备份于 `qoder_skills/solo-risk-desk/agents/chief-secretary.md`）
2. **本机 Win11 全局**：`C:\Users\raylan\.qoder-cn\agents\chief-secretary.md` 与 `C:\Users\raylan\.qoder\agents\chief-secretary.md`
3. **NAS Qoder Desktop 全局**：`/vol1/1002/qoder-desktop/config/.qoder-cn/agents/chief-secretary.md` 与 `/vol1/1002/qoder-desktop/config/.qoder/agents/chief-secretary.md`

---

## 三、在 Qoder CN Desktop UI 里新建独立「首席执行秘书」侧边栏智能体（2 分钟）

> **工程说明**：Qoder CN Desktop 的侧边栏智能体档案（`agent_profiles`）带云端账号同步 `server_agent_id` 与发件箱队列，**切勿手改 `main.sqlite` 硬插记录**；按以下 4 步在 UI 新建即可双端（Win11 + NAS）自动同步：

1. 打开 Qoder CN Desktop → 进入 **设置 / 智能体（Agents）→ 新建智能体**；
2. 填写基础信息：
   - **名称**：`首席执行秘书 · Solo Risk Desk`
   - **简介**：`0号位专职秘书：美股盘前/盘后分时段简报、盘中20分钟异动哨兵播报、贵金属全栈底数刷新与新视角、观察池行政与轻量雷达（只读与汇报，绝不越权终审）`
   - **模型**：保持默认 / 继承会话（或按需选本地 `qwen38-flash-next` / `qwen4-35b-a3b`）
   - **关联 MCP**：仅勾选 **`solo-ai-risk-desk`**（不勾选 `pcsx2`、`nanolize`、`worldmonitor` 避免 107 工具噪音）
   - **关联技能（Skills）**：勾选 **`solo-risk-desk`**
   - **工具权限（如 UI 支持细粒度勾选）**：关闭文件写入 / 终端执行，以及 `risk_submit_decision`、`risk_save_card`、`risk_mirofish_submit_sim`
3. **系统提示词（System Prompt）**：直接复制 `.qoder/agents/chief-secretary.md` 中 `---` 分隔线以下的正文粘贴即可；
4. **进阶 · 组建「智能体团队（Agent Team）」**：
   - 在 **设置 → 智能体团队** 中新建团队 `Solo AI Risk Desk 投研公司`：
     - **负责人（Leader）**：设为刚才建好的 **`首席执行秘书 · Solo Risk Desk`**；
     - **成员**：加入你现有的默认通用/投研主智能体（拥有完整 22 个 MCP + TrendRadar + WorldMonitor）；
     - **协作指令**：
       > 日常早晚报、盘中异动、贵金属底数同步、观察池维护由 Leader（首席执行秘书）直接闭环答复；凡涉及单标的四道门禁深度体检、MiroFish 沙盘推演或 Gate 4 终审归档，由 Leader 整理第 1 部门底数与背景后派发给投研成员执行，且每道部门出口必须暂停等待创始人验收。

---

## 四、常用唤醒口令（直接对「首席执行秘书」说）

- `看盘前晨报` → 调 `risk_get_briefing(edition="pre_market")`
- `看盘后复盘` → 调 `risk_get_briefing(edition="post_close")`
- `盘中有什么异动` / `巡逻一下盘面` → 调 `risk_get_intraday_sentinel(refresh=True)`
- `同步一下贵金属情报数据` / `把央行购金更新为 XXX 吨、AISC 更新为 XXXX 美元` → 自动刷新并输出三段式新视角简报
- `看看过去 24 小时资本市场新闻` → 调 `risk_get_capital_market_news`（零方向判断 + 动态 PDF 路径）
- `看看投送时刻表` → 展示完整 9 节点美东/北京全天候自动运行与投送表
