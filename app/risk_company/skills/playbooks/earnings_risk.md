---
skill_id: earnings_risk_checklist
name: 美股财报季与治理排雷清单
departments: [specialists, debate]
asset_classes: [STOCK]
trigger_alerts: [R-STK-SWING-EARN, R-STK-FIN-STRESS, R-STK-INSIDER-SELL]
max_chars: 1200
---
### 核查清单
1. 检查距下次财报交易日数（`Q-STK-EARN-DAYS`）：若处于 `[波段]` 周期且临近 5 个交易日内，重点提示财报前后隐含跳空与流动性滑点风险。
2. 结合资产负债率（`Q-STK-DEBT-ASSETS`）与连续负现金流标记，评估再融资利率上行下的资产负债表脆弱性。
3. 关注内部人净卖出金额（`Q-STK-INSIDER-SELL`）与特质残差波动率（`Q-STK-IDIO-VOL`）是否同步抬升。
4. 多空双方立论均须明确给出业绩不及预期或指引下修时的止损失效触发点。
