---
skill_id: etf_style_crowding
name: 美股ETF底层行业、风格暴露与持仓拥挤度核查
departments: [specialists]
asset_classes: [ETF]
trigger_alerts: []
max_chars: 1000
---
### ETF 风格暴露与拥挤度清单
1. **隐性同源重仓排查**：结合前十大持仓占比（`Q-ETF-CR10`）与组合重叠度（`Q-ETF-OVERLAP`），识别“表面分散买多只 ETF、底层实际重仓同一批科技/头部权重股”的伪分散风险。
2. **风格偏移评估**：拆解该 ETF 偏成长、价值、小盘还是单一行业集中暴露，评估在利率或风格轮动切换时的回撤敏感度（参考 `Q-GEN-MDD` 与 `Q-GEN-SPY-BETA`）。
3. **交易拥挤度与流动性**：核查折溢价（`Q-ETF-PREM`）与 20 日日均成交额（`Q-GEN-ADV20`），防范市场情绪退潮时的流动性折价。
4. **暗盘资金面微观结构（归口 8524 暗盘切片）**：结合 `Q-DARKPOOL-DIX` 与暗盘买盘趋势，验证 ETF 反弹/回调背后的机构暗池吸筹或派发方向。
