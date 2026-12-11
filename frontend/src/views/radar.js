/** View 2: Watchlist & Daily Lightweight Radar (Zero LLM). */
import { RiskApi } from '../api.js';
import { assetLabel, esc, horizonLabel, ratingBadge } from '../utils.js';

export async function renderRadarView(container, { onNavigateDeepDive = null, onRefreshBadge = null } = {}) {
  const data = await RiskApi.getWatchlist();
  const items = data.items || [];

  container.innerHTML = `
    <div class="card">
      <div class="card-header">
        <div>
          <h3>📡 观察池管理与轻量雷达（第1部门纯 Python · 0 Token）</h3>
          <p class="muted">平时按交易日收盘后仅跑确定性硬指标，仅当异动亮灯或准备下单时升级 5 部门深检。</p>
        </div>
        <div class="actions">
          <button id="btn-run-radar" class="btn btn-primary">⚡ 立即运行轻量雷达</button>
          <button id="btn-run-all-deep" class="btn btn-secondary">🔍 全池深度体检</button>
        </div>
      </div>

      <form id="add-watch-form" class="inline-form" style="margin-bottom:14px;">
        <input id="w-symbol" class="input" placeholder="代码如 NVDA / GLD" style="width:150px;" required />
        <select id="w-asset" class="select">
          <option value="STOCK">美股个股 (STOCK)</option>
          <option value="ETF">美股ETF (ETF)</option>
          <option value="PM_ETF">贵金属ETF (PM_ETF)</option>
        </select>
        <select id="w-horizon" class="select">
          <option value="ALLOCATION">[配置] 中长线默认</option>
          <option value="SWING">[波段] 短周期标签</option>
        </select>
        <input id="w-name" class="input" placeholder="备注名称（可选）" style="width:180px;" />
        <label class="muted" style="display:inline-flex;align-items:center;gap:4px;font-size:0.85rem;">
          <input id="w-holding" type="checkbox" /> 已持仓
        </label>
        <input id="w-weight" class="input" type="number" step="0.1" min="0" max="100" placeholder="仓位%" style="width:90px;" />
        <button type="submit" class="btn btn-secondary">+ 加入观察池</button>
      </form>
      <p id="radar-status-msg" class="muted"></p>
    </div>

    <div class="card" style="overflow-x:auto;">
      <table class="data-table">
        <thead>
          <tr>
            <th>标的</th>
            <th>类别</th>
            <th>持仓标记</th>
            <th>周期标签</th>
            <th>雷达状态</th>
            <th>数据新鲜度</th>
            <th>20D波动率 / MDD / 95%VaR</th>
            <th>折溢价</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody id="radar-tbody"></tbody>
      </table>
    </div>
  `;

  const msgEl = container.querySelector('#radar-status-msg');
  const tbody = container.querySelector('#radar-tbody');

  if (items.length === 0) {
    tbody.innerHTML = '<tr><td colspan="9" class="muted">观察池为空，请先添加标的。</td></tr>';
  } else {
    tbody.innerHTML = items
      .map((item) => {
        const s = item.last_radar_summary || {};
        const fmtPct = (v) => (v !== null && v !== undefined ? `${esc(v)}%` : '--');
        const hasAnyMetric = (s.vol20 !== undefined && s.vol20 !== null) || (s.mdd !== undefined && s.mdd !== null) || (s.var95 !== undefined && s.var95 !== null);
        const metricsStr = hasAnyMetric ? `${fmtPct(s.vol20)} / ${fmtPct(s.mdd)} / ${fmtPct(s.var95)}` : '--';
        const premStr = s.prem !== undefined && s.prem !== null ? `${esc(s.prem)}%` : '--';
        const staleBadge = !item.last_radar_at
          ? '<span class="badge badge-tag">⚪ 待首次巡检</span>'
          : item.is_data_stale
            ? `<span class="badge badge-red">数据过期 (${esc(item.last_data_date || '无')})</span>`
            : `<span class="badge badge-green">最新 (${esc(item.last_data_date || '--')})</span>`;
        const triggerCountHint = (s.red_count || s.yellow_count)
          ? `<div class="muted" style="font-size:0.74rem;margin-top:3px;">红线 ${esc(s.red_count || 0)} · 警戒 ${esc(s.yellow_count || 0)}</div>`
          : '';
        const nextTag = item.horizon_tag === 'ALLOCATION' ? 'SWING' : 'ALLOCATION';
        const weightTag = item.target_weight !== null && item.target_weight !== undefined ? ` (${esc(item.target_weight)}%)` : '';
        const holdingBtn = item.is_holding
          ? `<button class="btn btn-secondary btn-sm" data-toggle-holding="${esc(item.symbol)}" data-next="false" title="点击取消持仓标记">💼 已持仓${weightTag}</button>`
          : `<button class="btn btn-ghost btn-sm" data-toggle-holding="${esc(item.symbol)}" data-next="true" title="点击设为已持仓以启用组合相关性预警">👁 观察中</button>`;

        return `
          <tr>
            <td><strong>${esc(item.symbol)}</strong><div class="muted">${esc(item.display_name)}</div></td>
            <td>${esc(assetLabel(item.asset_class))}</td>
            <td>${holdingBtn}</td>
            <td>
              <button class="btn btn-ghost btn-sm" data-toggle-tag="${esc(item.symbol)}" data-next="${nextTag}" title="点击切换[配置]/[波段]">
                ${esc(horizonLabel(item.horizon_tag))} ⇄
              </button>
            </td>
            <td>${ratingBadge(item.last_radar_status)}${triggerCountHint}</td>
            <td>${staleBadge}</td>
            <td class="mono">${metricsStr}</td>
            <td class="mono">${premStr}</td>
            <td>
              <div class="actions">
                <button class="btn btn-secondary btn-sm" data-fetch="${esc(item.symbol)}" data-ac="${esc(item.asset_class)}" title="从外网拉取最新日线行情并缓存到本地 user_feeds/bars/">🌐 拉取</button>
                <button class="btn btn-primary btn-sm" data-deep="${esc(item.symbol)}" data-ac="${esc(item.asset_class)}" data-hz="${esc(item.horizon_tag)}">深检</button>
                <button class="btn btn-ghost btn-sm" data-del="${esc(item.symbol)}">移除</button>
              </div>
            </td>
          </tr>`;
      })
      .join('');
  }

  container.querySelector('#add-watch-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const symbol = container.querySelector('#w-symbol').value.trim().toUpperCase();
    const asset_class = container.querySelector('#w-asset').value;
    const horizon_tag = container.querySelector('#w-horizon').value;
    const display_name = container.querySelector('#w-name').value.trim();
    const is_holding = Boolean(container.querySelector('#w-holding')?.checked);
    const weightRaw = container.querySelector('#w-weight')?.value.trim();
    const target_weight = weightRaw ? Number(weightRaw) : null;
    try {
      await RiskApi.addWatchlist({ symbol, asset_class, horizon_tag, display_name, is_holding, target_weight });
      await renderRadarView(container, { onNavigateDeepDive, onRefreshBadge });
    } catch (err) {
      msgEl.textContent = `添加失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-run-radar').addEventListener('click', async () => {
    msgEl.textContent = '正在执行第1部门确定性雷达扫描...';
    try {
      const res = await RiskApi.runRadar({});
      msgEl.textContent = `雷达完成，已扫描 ${res.count} 个标的。`;
      await renderRadarView(container, { onNavigateDeepDive, onRefreshBadge });
    } catch (err) {
      msgEl.textContent = `雷达失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-run-all-deep').addEventListener('click', async () => {
    msgEl.textContent = '正在排队全池 5 部门深度体检...';
    try {
      const res = await RiskApi.runAllDeepDive();
      const skippedHint =
        res.skipped && res.skipped > 0
          ? `；已自动跳过 ${res.skipped} 个已在执行/排队中的标的（${(res.skipped_symbols || []).join(', ')}）`
          : '';
      msgEl.textContent = `已入队 ${res.queued} 个深度体检任务${skippedHint}。请前往“点名深检”或展开右下角日志查看进度。`;
      if (onRefreshBadge) await onRefreshBadge();
    } catch (err) {
      msgEl.textContent = `全池深检启动失败: ${err.message}`;
    }
  });

  tbody.querySelectorAll('[data-toggle-tag]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await RiskApi.updateWatchlist(btn.dataset.toggleTag, { horizon_tag: btn.dataset.next });
      await renderRadarView(container, { onNavigateDeepDive, onRefreshBadge });
    });
  });

  tbody.querySelectorAll('[data-toggle-holding]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const nextHolding = btn.dataset.next === 'true';
      await RiskApi.updateWatchlist(btn.dataset.toggleHolding, { is_holding: nextHolding });
      await renderRadarView(container, { onNavigateDeepDive, onRefreshBadge });
    });
  });

  tbody.querySelectorAll('[data-del]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await RiskApi.deleteWatchlist(btn.dataset.del);
      await renderRadarView(container, { onNavigateDeepDive, onRefreshBadge });
    });
  });

  tbody.querySelectorAll('[data-fetch]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sym = btn.dataset.fetch;
      const ac = btn.dataset.ac || 'STOCK';
      btn.disabled = true;
      msgEl.textContent = `正在从外网拉取 ${sym} 最新日线行情并缓存...`;
      try {
        const res = await RiskApi.fetchFeed({ symbol: sym, asset_class: ac, force: true });
        if (res.fetched) {
          msgEl.textContent = `${sym} 拉取成功（来源: ${res.source}，共 ${res.rows} 条日线，最新 ${res.last_bar_date || '--'}），正在刷新雷达指标...`;
          await RiskApi.runRadar({ symbols: [sym] });
          await renderRadarView(container, { onNavigateDeepDive, onRefreshBadge });
        } else {
          msgEl.textContent = `${sym} 未拉取到新行情（原因: ${res.reason || '上游不可用或代码不存在'}）。`;
          btn.disabled = false;
        }
      } catch (err) {
        msgEl.textContent = `${sym} 行情拉取失败: ${err.message}`;
        btn.disabled = false;
      }
    });
  });

  tbody.querySelectorAll('[data-deep]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (onNavigateDeepDive) {
        onNavigateDeepDive({
          symbol: btn.dataset.deep,
          asset_class: btn.dataset.ac,
          horizon_tag: btn.dataset.hz,
          autoStart: true,
        });
      }
    });
  });
}
