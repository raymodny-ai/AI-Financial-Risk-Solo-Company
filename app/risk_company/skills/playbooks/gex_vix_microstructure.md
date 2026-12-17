---
skill_id: gex_vix_microstructure
name: 期权 GEX 做市商 Gamma 墙与 VIX 期限结构排雷框架
departments: [specialists, debate]
asset_classes: [STOCK, ETF, PM_ETF]
trigger_alerts: [R-GEX-NEG-WALL, R-VIX-BACKWARDATION, R-RES-HIGH]
max_chars: 1300
---
### 期权微观结构与做市商对冲排雷清单（归口：期权尾部风险专家）
1. **正/负 Gamma 状态判定**：核查校准 GEX（`Q-GEX-CAL`）与 Gamma Flip 下沿（`Q-GEX-FLIP-LOW`）。当处于负 Gamma 区域（`Q-GEX-CAL < 0`）时，做市商被迫“顺势追涨杀跌”对冲，日内振幅与尾部跳空显著放大。
2. **Put Wall / Call Wall 关键防线**：对比现货价格与 `Q-GEX-PUT-WALL`、`Q-GEX-CALL-WALL` 的相对位置；若现货已击穿 Put Wall，必须明确提示“下方保护性对冲加速踩踏”的风险与具体止损防线。
3. **VIX 期限结构与恐慌溢价**：结合 `Q-VIX-SPOT` 与 `Q-VIX-BACKWARDATION`（倒挂=1），区分常规 Contango 回调与 Backwardation 系统性恐慌窗口，并在辩论中给出小仓防御或期权保护建议。
