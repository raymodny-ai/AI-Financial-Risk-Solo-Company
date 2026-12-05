---
skill_id: concentration_hedge
name: 组合集中度与双层流动性错配框架
departments: [specialists, debate]
asset_classes: [ETF, PM_ETF, STOCK]
trigger_alerts: [PORTFOLIO_CONCENTRATION_RISK, R-ETF-SWING-LIQ-MISMATCH, R-ETF-CR10]
max_chars: 1200
---
### 核查清单
1. 若 `Q-PORT-MAX-CORR >= 0.80` 或触发 `PORTFOLIO_CONCENTRATION_RISK`，必须重点拆解该标的是否与现有持仓高度同源（如同时持有同类贵金属或权重重合科技 ETF）。
2. 对 ETF 标的同时检查 `Q-ETF-CR10` 与 `Q-ETF-OVERLAP`，避免“表面买指数分散，实则重仓单一赛道”。
3. 若出现盘面价差（`Q-GEN-SPREAD`）与折溢价同步放大，警示危机窗口下做市商撤单导致的双层流动性折价。
