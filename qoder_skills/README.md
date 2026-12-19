# Qoder CN 接入 Solo AI Risk Desk v6.0 指南

本目录提供开箱即用的 **Qoder CN Skills 专家套件** 与 **MCP 连接配置**，实现「**Qoder CN（连本地 192.168.1.208 LLM）负责深度投研与自由扩展，NAS 8080 负责确定性量化、8524 实时切片、防幻觉溯源与审计落盘**」的双层解耦架构。

---

## 一、三步接入（NAS / Windows 通用）

### 第 1 步：确认 NAS 风控内核已开启 `/mcp`
默认已在 NAS `/vol1/1002/solo-risk-desk/.env` 开启 `MCP_ALLOW_LAN_NO_AUTH=true`（局域网免鉴权直连；如需启用 Bearer Token 校验，将 `MCP_ALLOW_LAN_NO_AUTH=false` 并在下方 `headers` 加入 `"Authorization": "Bearer <你的 INGEST_TOKEN>"`）。

可通过任意终端快速验证连通性：
```bash
curl -s http://192.168.1.190:8080/mcp
```

### 第 2 步：导入 MCP 服务配置到 Qoder CN
- **在 NAS 本机部署 Qoder CN**：直接将 `mcp_config.nas.json` 中的 `solo-ai-risk-desk` 段落添加到 Qoder CN 的 MCP 配置中（连接 `http://127.0.0.1:8080/mcp`，零跨机延迟、与 Web UI 共享同一个 SQLite 连接无锁冲突）。
- **在 Windows 工作站使用 Qoder CN**：将 `mcp_config.windows.json` 中的段落添加到 Qoder CN 的 MCP 配置中（连接 `http://192.168.1.190:8080/mcp`）。
- *(备选 stdio 模式)* 若需脱离 HTTP 单独调试本地数据库，可使用命令：`python -m app.risk_company.mcp_server`。

### 第 3 步：挂载 `solo-risk-desk` 技能目录
将 `qoder_skills/solo-risk-desk/` 整个文件夹复制或软链到 Qoder CN 的 Skills 目录（例如 `~/.qoder/skills/solo-risk-desk` 或项目 `.agents/skills/solo-risk-desk`）。

---

## 二、日常使用口令示例

在 Qoder CN 对话框中直接输入：
- `给我今天的风控晨报` → 自动调 `risk_get_briefing`
- `全池跑一次轻雷达扫描` → 自动调 `risk_run_light_radar`
- `帮我深度体检 NVDA，配置视角` → 自动执行 6 步闭环（量化 → 历史教训 → 智能编组确认 → 按角色切片拉 8524 → 多空对抗 → 溯源质检 → SQLite 落盘 + Obsidian Markdown 导出）
- `直接全自动深检 GLD，免编组确认，出体检卡` → 跳过 Gate 等待直接落盘
- `批准 CARD-NVDA-XXXXXXXX，小仓 5% 试探，跌破 MA20 止损` → 自动签发终审、封存 SHA-256 哈希并更新 Markdown 档案

---

## 三、零代码扩展指南

1. **新增专家视角**：只需在 `solo-risk-desk/references/` 下新建一个 `.md` 文件（例如 `earnings-options-iv.md`），下次对话直接点名即可生效，无需重启 NAS 或修改代码。
2. **接入 Obsidian 自动同步**：在 NAS `.env` 中配置 `OBSIDIAN_CARDS_DIR=/data/obsidian_cards`（并挂载到你的 Obsidian Vault 路径），每张体检卡在生成与终审时都会自动同步写入带 YAML Frontmatter 的 `.md` 档案。
