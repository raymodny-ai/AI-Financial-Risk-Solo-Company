---
skill_id: gold_premium_arbitrage
name: 贵金属 ETF 溢价与逼空排雷框架
departments: [specialists, debate]
asset_classes: [PM_ETF]
trigger_alerts: [R-PM-PREM, R-PM-ZSCORE, R-PM-VOL-RATIO]
max_chars: 1200
---
### 核查清单
1. 核查收盘折溢价率（`Q-PM-PREM`）与 20 日 MAD 偏离倍数（`Q-ETF-PREM-Z`），判断是否偏离常态区间。
2. 区分“实物交割紧缺/白银逼空导致的持续性溢价”与“短线情绪冲高后的均值回归风险”。
3. 若与美股 SPY 60 日相关性转正（`Q-PM-HAVEN-BREAKDOWN = 1`），必须在 `key_risks` 明确提示避险对冲属性失效风险。
4. 涉及实际利率与美元驱动时，严格引用 `Q-PM-TIPS-CORR60` 与 `Q-PM-DXY-CORR60`，严禁脱离量化快照推断汇率或利率点位。
