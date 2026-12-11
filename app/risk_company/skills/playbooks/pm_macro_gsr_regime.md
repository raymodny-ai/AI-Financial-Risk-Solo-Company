---
skill_id: pm_macro_gsr_regime
name: 贵金属宏观驱动拆解、金银比均值回归与结构排雷框架
departments: [specialists, debate]
asset_classes: [PM_ETF]
trigger_alerts: [R-PM-GSR-EXTREME, R-PM-PULSE-OVERHEAT, R-PM-FUT-ROLL]
max_chars: 1400
---
### 贵金属专项四维排雷框架
1. **宏观驱动 Regime 拆解**：优先调用 `pm_regime_diagnostics` 工具并结合 `Q-PM-TIPS-CORR60` 与 `Q-PM-DXY-CORR60`，明确区分当前行情属于 **「实际利率主导」** 还是 **「央行购金/地缘避险脱钩驱动」**；若属纯地缘避险溢价，必须警示事件缓和后的快速回吐风险。
2. **金银比极端均值回归与白银工业属性切换**：核查金银比代理（`Q-PM-GSR`）及 60 日 Z-Score（`Q-PM-GSR-Z60`）；对白银/高波标的同步核查相对 GLD 波动率倍数（`Q-PM-VOL-RATIO-GLD`），警惕经济衰退预期下白银工业属性引发的杀跌放大。
3. **脉冲过热与均线回撤防线**：核查 20 日均线乖离率（`Q-TECH-MA20-DEV`）与 5D/60D 波动率突增倍数（`Q-PM-VOL-SPIKE`），一旦触发 `R-PM-PULSE-OVERHEAT`，坚决提示分批低吸、禁止高位追涨。
4. **底层载体结构性陷阱**：严格区分实物交割型 ETF（`PHYSICAL`，如 GLD/SLV）、期货展期型（`FUTURES`，核查 `Q-PM-ROLL-COST`）、杠杆反向型（`LEVERAGED`，严禁长线配置）与矿业股 ETF（`MINING`，叠加股市 Beta 与矿企成本风险）。
