/** View 5: Risk Rules, NAS Feed Status, Backups & Scheduler Info. */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

export async function renderSettingsView(container) {
  const [rulesRes, sysRes] = await Promise.all([RiskApi.getRules(), RiskApi.getSystemStatus()]);
  const t = rulesRes.thresholds || {};

  container.innerHTML = `
    <div class="two-col">
      <div class="card">
        <h3>⚙️ 三资产风控红线与辩论参数</h3>
        <form id="rules-form" class="stack-form" style="margin-top:12px;">
          <label class="muted">贵金属 ETF 最大收盘溢价警戒 (%)</label>
          <input id="r-pm-prem" type="number" step="0.1" class="input" value="${esc(t.pm_max_premium_pct)}" />

          <label class="muted">贵金属相对 GLD 20日波动率倍数警戒</label>
          <input id="r-pm-vol-ratio" type="number" step="0.1" class="input" value="${esc(t.pm_silver_vol_ratio_max)}" />

          <label class="muted">贵金属 [波段] 宏观窗口警戒天数 (交易日)</label>
          <input id="r-pm-macro" type="number" class="input" value="${esc(t.pm_swing_macro_days)}" />

          <label class="muted">美股高负债+负现金流红线 (资产负债率)</label>
          <input id="r-stk-debt" type="number" step="0.05" class="input" value="${esc(t.stock_debt_to_assets_max)}" />

          <label class="muted">美股内部人净卖出红线 (USD)</label>
          <input id="r-stk-insider" type="number" step="100000" class="input" value="${esc(t.stock_insider_sell_usd_max)}" />

          <label class="muted">美股 [波段] 财报窗口否决天数 (交易日)</label>
          <input id="r-stk-earn" type="number" class="input" value="${esc(t.stock_swing_earnings_days)}" />

          <label class="muted">ETF 溢价一票否决上限 (%)</label>
          <input id="r-etf-prem" type="number" step="0.1" class="input" value="${esc(t.etf_max_premium_pct)}" />

          <label class="muted">ETF 20日日均成交额最低下限 (USD)</label>
          <input id="r-etf-adv" type="number" step="50000" class="input" value="${esc(t.etf_min_adv20_usd)}" />

          <label class="muted">ETF 前十大重仓集中度警戒 CR10 (%)</label>
          <input id="r-etf-cr10" type="number" step="1" class="input" value="${esc(t.etf_max_cr10_pct)}" />

          <label class="muted">ETF 年化跟踪误差警戒 (%)</label>
          <input id="r-etf-te" type="number" step="0.5" class="input" value="${esc(t.etf_max_tracking_error_pct)}" />

          <label class="muted">ETF 与观察池最大持仓重叠警戒 (%)</label>
          <input id="r-etf-overlap" type="number" step="1" class="input" value="${esc(t.etf_max_overlap_pct)}" />

          <label class="muted">第3部门多空对抗辩论轮数 (1 或 2 轮)</label>
          <select id="r-rounds" class="select">
            <option value="1" ${rulesRes.debate_rounds === 1 ? 'selected' : ''}>1 轮（快速）</option>
            <option value="2" ${rulesRes.debate_rounds === 2 ? 'selected' : ''}>2 轮（默认深度）</option>
          </select>

          <label class="muted">日常轻量雷达定时 (美东时间 HH : MM)</label>
          <div class="inline-form">
            <input id="r-cron-hour" type="number" min="0" max="23" class="input" style="width:90px;" value="${esc(rulesRes.radar_cron_hour)}" />
            <span>:</span>
            <input id="r-cron-min" type="number" min="0" max="59" class="input" style="width:90px;" value="${esc(rulesRes.radar_cron_minute)}" />
          </div>

          <button type="submit" class="btn btn-primary">💾 保存规则配置</button>
          <p id="rules-msg" class="muted"></p>
        </form>
      </div>

      <div class="card">
        <h3>🖥️ NAS 运行状态与数据源健康</h3>
        <div class="stack-form" style="margin-top:12px;">
          <div class="metric-tile">
            <div class="m-label">大模型路由</div>
            <p style="margin-top:4px;">Provider: <strong>${esc(sysRes.llm_provider)}</strong> (${sysRes.llm_live_configured ? '🟢 LIVE 已配置密钥' : '🟡 离线规则仿真模式'})</p>
            <p class="muted">Fast: ${esc(sysRes.fast_model)} · Reasoning: ${esc(sysRes.reasoning_model)}</p>
          </div>
          <div class="metric-tile">
            <div class="m-label">NAS 数据投喂目录 (user_feeds)</div>
            <p class="mono" style="font-size:0.78rem;margin-top:4px;word-break:break-all;">${esc(sysRes.feeds_dir)}</p>
            <p class="muted" style="margin-top:4px;">已发现日线标的 (${(sysRes.available_feed_symbols || []).length}): ${esc((sysRes.available_feed_symbols || []).join(', '))}</p>
          </div>
          <div class="metric-tile">
            <div class="m-label">数据库自动备份 (${esc(sysRes.timezone)})</div>
            <p style="margin-top:4px;">现存备份: ${esc(sysRes.backup_count)} 份 · 最新: <span class="mono">${esc(sysRes.latest_backup || '暂无')}</span></p>
            <div class="actions" style="margin-top:8px;">
              <button id="btn-backup-now" class="btn btn-secondary btn-sm">💾 立即备份数据库</button>
              <button id="btn-reseed" class="btn btn-ghost btn-sm">🌱 补充离线测试样本</button>
            </div>
            <p id="sys-msg" class="muted" style="margin-top:6px;"></p>
          </div>
          <div class="metric-tile">
            <div class="m-label">APScheduler 定时任务</div>
            <ul style="padding-left:16px;margin-top:6px;font-size:0.8rem;">
              ${(sysRes.scheduler_jobs || []).map((j) => `<li><strong>${esc(j.id)}</strong> · 下次执行: ${esc(j.next_run_time || '--')}</li>`).join('') || '<li class="muted">调度器当前未开启</li>'}
            </ul>
          </div>
        </div>
      </div>
    </div>
  `;

  container.querySelector('#rules-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const rulesMsg = container.querySelector('#rules-msg');
    const updated = {
      ...t,
      pm_max_premium_pct: parseFloat(container.querySelector('#r-pm-prem').value),
      pm_silver_vol_ratio_max: parseFloat(container.querySelector('#r-pm-vol-ratio').value),
      pm_swing_macro_days: parseInt(container.querySelector('#r-pm-macro').value, 10),
      stock_debt_to_assets_max: parseFloat(container.querySelector('#r-stk-debt').value),
      stock_insider_sell_usd_max: parseFloat(container.querySelector('#r-stk-insider').value),
      stock_swing_earnings_days: parseInt(container.querySelector('#r-stk-earn').value, 10),
      etf_max_premium_pct: parseFloat(container.querySelector('#r-etf-prem').value),
      etf_min_adv20_usd: parseFloat(container.querySelector('#r-etf-adv').value),
      etf_max_cr10_pct: parseFloat(container.querySelector('#r-etf-cr10').value),
      etf_max_tracking_error_pct: parseFloat(container.querySelector('#r-etf-te').value),
      etf_max_overlap_pct: parseFloat(container.querySelector('#r-etf-overlap').value),
    };
    const rounds = parseInt(container.querySelector('#r-rounds').value, 10);
    const radar_cron_hour = parseInt(container.querySelector('#r-cron-hour').value, 10);
    const radar_cron_minute = parseInt(container.querySelector('#r-cron-min').value, 10);
    try {
      await RiskApi.updateRules({ thresholds: updated, debate_rounds: rounds, radar_cron_hour, radar_cron_minute });
      rulesMsg.textContent = '✓ 风控规则与定时调度已保存并即时生效';
    } catch (err) {
      rulesMsg.textContent = `保存失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-backup-now').addEventListener('click', async () => {
    const sysMsg = container.querySelector('#sys-msg');
    try {
      const res = await RiskApi.triggerBackup();
      sysMsg.textContent = `✓ 备份完成: ${res.backup_file}`;
    } catch (err) {
      sysMsg.textContent = `备份失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-reseed').addEventListener('click', async () => {
    const sysMsg = container.querySelector('#sys-msg');
    const res = await RiskApi.reseedSamples();
    sysMsg.textContent = `✓ 样本检查完成（新增观察池 ${res.watchlist_added} 项）`;
  });
}
