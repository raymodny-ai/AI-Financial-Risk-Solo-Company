/** View -1 (Default Home): One-Screen Decision Cockpit (8524 Multi-Resonance Weather + Action Queue + 30s Decision Card). */
import { RiskApi } from '../api.js';
import { assetLabel, esc, horizonLabel, ratingBadge } from '../utils.js';

const SYSTEM_SEAT_LABELS = [
  ['stock_specialist', '美股个股'],
  ['macro_specialist', '宏观联动'],
  ['etf_specialist', '美股ETF'],
  ['pm_etf_specialist', '贵金属ETF'],
  ['options_tail_specialist', '期权尾部'],
];

function fmtBillions(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '--';
  const n = Number(val);
  if (Math.abs(n) >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (Math.abs(n) >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  return n.toFixed(1);
}

export async function renderCockpitView(
  container,
  { onOpenCard = null, onOpenDeepDive = null, onRefreshBadge = null } = {}
) {
  const data = await RiskApi.getCockpitOverview();
  const resObj = data.resonance || {};
  const briefing = data.briefing || {};
  const adapters = data.adapters || [];

  const awaiting = briefing.awaiting_dispatch || [];
  const pendingCards = briefing.pending_cards || [];
  const radarAlerts = briefing.radar_alerts || [];
  const counts = briefing.counts || {};

  // Build unified prioritized action list
  const actionItems = [
    ...awaiting.map((a) => ({ kind: 'dispatch', id: a.run_id, symbol: a.symbol, data: a })),
    ...pendingCards.map((c) => ({ kind: 'card', id: c.card_id, symbol: c.symbol, data: c })),
    ...radarAlerts.map((r) => ({ kind: 'alert', id: `ALERT-${r.symbol}`, symbol: r.symbol, data: r })),
  ];
  let selectedKey = actionItems.length > 0 ? `${actionItems[0].kind}:${actionItems[0].id}` : null;

  // Build top 8524 weather bar
  const rMeta = resObj.resonance || {};
  const dims = resObj.dimensions || {};
  const gex = dims.gex || {};
  const vix = dims.vix || {};
  const dp = dims.darkpool || {};
  const crypto = dims.crypto || {};
  const cross = dims.cross_asset || {};

  const scoreVal = rMeta.total_score ?? '--';
  const maxVal = rMeta.max_score ?? 5.0;
  const pctVal = rMeta.resonance_pct ?? 0;
  const scoreBadgeCls =
    Number(scoreVal) >= 3.0 ? 'badge-red' : Number(scoreVal) >= 1.5 ? 'badge-yellow' : 'badge-green';

  const gexNeg = Number(gex.gex_calibrated ?? gex.gex_local ?? 0) < 0;
  const vixBwd = String(vix.state || '').toUpperCase().includes('BACKWARD');
  const optAwakeHint = gexNeg || vixBwd ? '<span class="badge badge-yellow">⚡ 已触发自动点将</span>' : '<span class="muted">常态待命</span>';
  const macAwakeHint = Number(scoreVal) >= 3.0 ? '<span class="badge badge-yellow">⚡ 高共振点将</span>' : '<span class="muted">常驻盯盘</span>';

  const weatherHtml = resObj.ok
    ? `
      <div class="metric-grid" style="margin-top:10px;">
        <div class="metric-tile">
          <div class="m-label">🌡️ 多源共振总分 (8524)</div>
          <div class="m-val" style="display:flex;align-items:center;gap:8px;">
            <span>${esc(scoreVal)} / ${esc(maxVal)}</span>
            <span class="badge ${scoreBadgeCls}">${esc(rMeta.alert_level || 'OK')} (${esc(pctVal)}%)</span>
          </div>
          <div class="muted" style="font-size:0.74rem;margin-top:4px;">归口：<strong>宏观联动 / 贵金属避险核验</strong> · ${macAwakeHint}</div>
        </div>
        <div class="metric-tile">
          <div class="m-label">🧱 GEX 期权墙 (${esc(gex.state || '--')})</div>
          <div class="m-val mono" style="font-size:1.02rem;">${esc(fmtBillions(gex.gex_calibrated ?? gex.gex_local))}</div>
          <div class="muted" style="font-size:0.74rem;margin-top:4px;">Put ${esc(gex.put_wall_level ?? '--')} · Call ${esc(gex.call_wall_level ?? '--')} · Flip ${esc(gex.flip_zone_lower ?? '--')}</div>
          <div class="muted" style="font-size:0.74rem;margin-top:3px;">归口：<strong>期权尾部专家</strong> · ${optAwakeHint}</div>
        </div>
        <div class="metric-tile">
          <div class="m-label">📈 VIX 期限结构</div>
          <div class="m-val mono" style="font-size:1.02rem;">${esc(vix.vix_spot ?? '--')} <span class="badge ${vixBwd ? 'badge-red' : 'badge-green'}">${esc(vix.state || '--')}</span></div>
          <div class="muted" style="font-size:0.74rem;margin-top:4px;">${esc(vix.details || '正常')} · 归口：<strong>期权尾部 / 宏观</strong></div>
        </div>
        <div class="metric-tile">
          <div class="m-label">🕶️ 暗盘 DIX · 跨资产</div>
          <div class="m-val mono" style="font-size:1.02rem;">DIX ${esc(dp.dix_value ?? '--')}%</div>
          <div class="muted" style="font-size:0.74rem;margin-top:4px;">暗盘归口：<strong>个股/ETF专家</strong> · 加密(${esc(crypto.state || '--')})/跨资产(${esc(cross.state || '--')})归口：<strong>宏观</strong></div>
        </div>
      </div>`
    : `
      <div class="alert-box alert-yellow" style="margin-top:10px;">
        ⚠️ 外部多源共振源 (8524) 当前未连接：${esc(resObj.error || '未启用或不可达')}（系统已优雅降级，所有风控核心功能不受影响）。
      </div>`;

  container.innerHTML = `
    <div class="card" style="margin-bottom:16px;">
      <div class="card-header">
        <div>
          <h3>🧭 大盘宏观与多源共振天气（实时接入 8524 + FRED 适配器）</h3>
          <p class="muted" style="font-size:0.8rem;">
            已挂接数据源：${adapters.map((a) => `${esc(a.display_name)}(${a.enabled ? '已启用' : '关闭'})`).join(' · ') || '无'}
          </p>
        </div>
        <div class="actions">
          <button id="btn-ck-sync-8524" type="button" class="btn btn-secondary btn-sm">🔄 刷新 8524</button>
          <button id="btn-ck-sync-fred" type="button" class="btn btn-secondary btn-sm">🌐 同步 FRED 宏观</button>
          <button id="btn-ck-radar" type="button" class="btn btn-primary btn-sm">⚡ 跑轻量雷达</button>
        </div>
      </div>
      <p id="cockpit-status-msg" class="muted" style="font-size:0.8rem;"></p>
      ${weatherHtml}
    </div>

    <div class="two-col" style="align-items:start;">
      <!-- Left: Today's Prioritized Action Queue -->
      <div class="card">
        <div class="card-header">
          <div>
            <h3>📌 今日行动清单</h3>
            <p class="muted" style="font-size:0.78rem;">待确认编组 ${esc(counts.awaiting_dispatch ?? 0)} · 待终审卡 ${esc(counts.pending_cards ?? 0)} · 红黄异动 ${esc((counts.red_alerts ?? 0) + (counts.yellow_alerts ?? 0))}</p>
          </div>
        </div>
        <div id="ck-action-list" class="stack-form" style="margin-top:10px;max-height:540px;overflow-y:auto;"></div>
      </div>

      <!-- Right: 30-Second Decision Card -->
      <div class="card" id="ck-decision-pane" style="min-height:360px;">
        <p class="muted">请从左侧行动清单选择一项以查看 30 秒决策摘要。</p>
      </div>
    </div>
  `;

  const msgEl = container.querySelector('#cockpit-status-msg');
  const listEl = container.querySelector('#ck-action-list');
  const detailEl = container.querySelector('#ck-decision-pane');

  function renderActionList() {
    if (actionItems.length === 0) {
      listEl.innerHTML = '<div class="metric-tile"><p class="muted">🎉 今日待办已全部清空：无待确认编组、无待终审体检卡、观察池暂无红黄灯异动。</p></div>';
      return;
    }
    listEl.innerHTML = actionItems
      .map((item) => {
        const key = `${item.kind}:${item.id}`;
        const active = key === selectedKey;
        const border = active ? 'var(--color-primary)' : 'var(--color-border)';
        const bg = active ? 'rgba(99,102,241,0.1)' : 'transparent';
        if (item.kind === 'dispatch') {
          return `
            <div class="metric-tile" data-ck-key="${esc(key)}" style="cursor:pointer;border-color:${border};background:${bg};">
              <div style="display:flex;justify-content:space-between;align-items:center;">
                <strong>⏸️ ${esc(item.symbol)}</strong>
                <span class="badge badge-yellow">待确认编组</span>
              </div>
              <div class="muted" style="font-size:0.78rem;margin-top:4px;">${esc(item.id)} · 点击右侧原地放行</div>
            </div>`;
        }
        if (item.kind === 'card') {
          return `
            <div class="metric-tile" data-ck-key="${esc(key)}" style="cursor:pointer;border-color:${border};background:${bg};">
              <div style="display:flex;justify-content:space-between;align-items:center;">
                <strong>📋 ${esc(item.symbol)}</strong>
                ${ratingBadge(item.data.ai_rating)}
              </div>
              <div class="muted" style="font-size:0.78rem;margin-top:4px;">${esc((item.data.executive_summary || '').slice(0, 65))}</div>
            </div>`;
        }
        return `
          <div class="metric-tile" data-ck-key="${esc(key)}" style="cursor:pointer;border-color:${border};background:${bg};">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <strong>📡 ${esc(item.symbol)}${item.data.is_holding ? ' 💼' : ''}</strong>
              ${ratingBadge(item.data.status)}
            </div>
            <div class="muted" style="font-size:0.78rem;margin-top:4px;">观察池异动 · 数据日期 ${esc(item.data.last_data_date || '无')}</div>
          </div>`;
      })
      .join('');

    listEl.querySelectorAll('[data-ck-key]').forEach((el) => {
      el.addEventListener('click', () => {
        selectedKey = el.dataset.ckKey;
        renderActionList();
        renderDecisionCard();
      });
    });
  }

  function renderDecisionCard() {
    const found = actionItems.find((i) => `${i.kind}:${i.id}` === selectedKey);
    if (!found) {
      detailEl.innerHTML = '<p class="muted">暂无选中行动项。你可以点击上方「⚡ 跑轻量雷达」或前往「🧪 点名深检」。</p>';
      return;
    }

    if (found.kind === 'dispatch') {
      const a = found.data;
      const dp = a.dispatch_plan || {};
      const sel = new Set(dp.selected_seats || []);
      const firstCustom = (dp.custom_specialists || [])[0] || {};
      detailEl.innerHTML = `
        <div class="card-header">
          <div>
            <h3>⏸️ 30 秒编组放行 · ${esc(a.symbol)}</h3>
            <p class="muted" style="font-size:0.8rem;">${esc(a.run_id)} · ${esc(assetLabel(a.asset_class))} · ${esc(horizonLabel(a.horizon_tag))}</p>
          </div>
          <button id="btn-ck-open-deep" type="button" class="btn btn-ghost btn-sm">去深检页详调</button>
        </div>
        <div class="alert-box alert-yellow" style="margin:10px 0;">
          <strong>调度官理由：</strong>${esc(dp.rationale || '请确认拟派系统专家与临时专家。')}
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:10px;margin-bottom:10px;">
          ${SYSTEM_SEAT_LABELS.map(
            ([sid, lbl]) => `
            <label style="display:inline-flex;align-items:center;gap:5px;font-size:0.84rem;cursor:pointer;">
              <input type="checkbox" class="ck-dp-seat" value="${esc(sid)}" ${sel.has(sid) ? 'checked' : ''} />
              <span>${esc(lbl)}</span>
            </label>`
          ).join('')}
        </div>
        ${
          firstCustom.role_name
            ? `<div class="metric-tile" style="margin-bottom:10px;">
                <div class="m-label">✨ AI 临时增派专家</div>
                <div style="font-size:0.86rem;margin-top:4px;"><strong>${esc(firstCustom.role_name)}</strong>：${esc(firstCustom.focus_area || '')}</div>
              </div>`
            : ''
        }
        <div class="actions">
          <button id="btn-ck-confirm-dispatch" type="button" class="btn btn-primary">🚀 立即放行第 2~5 部门深检</button>
          <span id="ck-card-msg" class="muted" style="font-size:0.8rem;"></span>
        </div>
      `;
      detailEl.querySelector('#btn-ck-open-deep')?.addEventListener('click', () => {
        if (onOpenDeepDive) onOpenDeepDive({ focusRunId: a.run_id });
      });
      detailEl.querySelector('#btn-ck-confirm-dispatch')?.addEventListener('click', async () => {
        const seats = Array.from(detailEl.querySelectorAll('.ck-dp-seat:checked')).map((el) => el.value);
        const cMsg = detailEl.querySelector('#ck-card-msg');
        if (seats.length === 0 && !firstCustom.role_name) {
          if (cMsg) cMsg.textContent = '请至少勾选 1 位系统专家';
          return;
        }
        if (cMsg) cMsg.textContent = '正在放行深检...';
        try {
          await RiskApi.confirmDispatch(a.run_id, {
            selected_seats: seats,
            custom_specialists: dp.custom_specialists || [],
            rationale: dp.rationale || '',
            wait: false,
          });
          if (onRefreshBadge) await onRefreshBadge();
          await renderCockpitView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
        } catch (err) {
          if (cMsg) cMsg.textContent = `放行失败: ${err.message}`;
        }
      });
      return;
    }

    if (found.kind === 'card') {
      const c = found.data;
      const isRed = c.ai_rating === 'HIGH_RED';
      detailEl.innerHTML = `
        <div class="card-header">
          <div>
            <h3>📋 30 秒体检卡决策 · ${esc(c.symbol)}</h3>
            <p class="muted" style="font-size:0.8rem;">${esc(c.card_id)} · ${esc(assetLabel(c.asset_class))} · ${esc(horizonLabel(c.horizon_tag))}</p>
          </div>
          ${ratingBadge(c.ai_rating)}
        </div>
        <div class="metric-tile" style="margin:12px 0;">
          <div class="m-label">第4部门核心风控结论</div>
          <p style="font-size:0.9rem;line-height:1.55;margin-top:6px;">${esc(c.executive_summary || '请打开完整体检卡查看细节。')}</p>
          <div style="margin-top:8px;">
            ${c.provenance_passed ? '<span class="badge badge-green">✓ 溯源核验通过</span>' : '<span class="badge badge-red">⚠️ 溯源未通过</span>'}
          </div>
        </div>
        <div class="actions" style="flex-wrap:wrap;">
          <button id="btn-ck-open-full-card" type="button" class="btn btn-primary">🎯 打开完整体检卡与多空辩论</button>
          ${
            !isRed
              ? `
                <button type="button" class="btn btn-approve btn-sm" data-quick-dec="APPROVE">✅ 快速放行</button>
                <button type="button" class="btn btn-watch btn-sm" data-quick-dec="WATCH">👀 谨慎观察</button>
                <button type="button" class="btn btn-reject btn-sm" data-quick-dec="REJECT">⛔ 否决</button>
              `
              : `<span class="muted" style="font-size:0.78rem;">⚠️ 红灯卡片如需强制覆写放行，请点击左侧按钮进入完整卡片填写归因与止损计划。</span>`
          }
        </div>
        <p id="ck-card-msg" class="muted" style="font-size:0.8rem;margin-top:8px;"></p>
      `;
      detailEl.querySelector('#btn-ck-open-full-card')?.addEventListener('click', () => {
        if (onOpenCard) onOpenCard(c.card_id);
      });
      detailEl.querySelectorAll('[data-quick-dec]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const dec = btn.dataset.quickDec;
          const cMsg = detailEl.querySelector('#ck-card-msg');
          if (cMsg) cMsg.textContent = '正在封存创始人裁决...';
          try {
            await RiskApi.submitDecision(c.card_id, dec, '决策驾驶舱快速签发');
            if (onRefreshBadge) await onRefreshBadge();
            await renderCockpitView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
          } catch (err) {
            if (cMsg) cMsg.textContent = `签发失败: ${err.message}`;
          }
        });
      });
      return;
    }

    // Watchlist alert item
    const ra = found.data;
    const s = ra.summary || {};
    detailEl.innerHTML = `
      <div class="card-header">
        <div>
          <h3>📡 观察池异动速览 · ${esc(ra.symbol)}</h3>
          <p class="muted" style="font-size:0.8rem;">${esc(ra.display_name || ra.symbol)} · ${esc(assetLabel(ra.asset_class))} · 数据日期 ${esc(ra.last_data_date || '无')}</p>
        </div>
        ${ratingBadge(ra.status)}
      </div>
      <div class="metric-grid" style="margin:12px 0;">
        <div class="metric-tile"><div class="m-label">20D 波动率</div><div class="m-val mono">${esc(s.vol20 ?? '--')}%</div></div>
        <div class="metric-tile"><div class="m-label">最大回撤 MDD</div><div class="m-val mono">${esc(s.mdd ?? '--')}%</div></div>
        <div class="metric-tile"><div class="m-label">95% 单日 VaR</div><div class="m-val mono">${esc(s.var95 ?? '--')}%</div></div>
        <div class="metric-tile"><div class="m-label">红线 / 黄灯</div><div class="m-val mono">${esc(s.red_count ?? 0)} / ${esc(s.yellow_count ?? 0)}</div></div>
      </div>
      <div class="actions">
        <button id="btn-ck-fetch-sym" type="button" class="btn btn-secondary btn-sm">🌐 拉取最新日线</button>
        <button id="btn-ck-deep-sym" type="button" class="btn btn-primary btn-sm">🚀 发起带编组门禁深检</button>
      </div>
      <p id="ck-card-msg" class="muted" style="font-size:0.8rem;margin-top:8px;"></p>
    `;
    detailEl.querySelector('#btn-ck-fetch-sym')?.addEventListener('click', async () => {
      const cMsg = detailEl.querySelector('#ck-card-msg');
      if (cMsg) cMsg.textContent = `正在联网拉取 ${ra.symbol} 日线行情...`;
      try {
        const res = await RiskApi.fetchFeed({ symbol: ra.symbol, asset_class: ra.asset_class, force: true });
        if (res.fetched) {
          await RiskApi.runRadar({ symbols: [ra.symbol] });
          await renderCockpitView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
        } else if (cMsg) {
          cMsg.textContent = `未拉取到新数据（${res.reason || '上游不可用'}）`;
        }
      } catch (err) {
        if (cMsg) cMsg.textContent = `拉取失败: ${err.message}`;
      }
    });
    detailEl.querySelector('#btn-ck-deep-sym')?.addEventListener('click', () => {
      if (onOpenDeepDive) {
        onOpenDeepDive({ symbol: ra.symbol, asset_class: ra.asset_class, horizon_tag: 'ALLOCATION', autoStart: true });
      }
    });
  }

  renderActionList();
  renderDecisionCard();

  container.querySelector('#btn-ck-sync-8524')?.addEventListener('click', async () => {
    msgEl.textContent = '正在实时刷新 8524 多源共振数据...';
    try {
      const r = await RiskApi.syncAdapter('multi_resonance_8524');
      msgEl.textContent = r.ok ? '✓ 已刷新 8524 最新共振快照。' : `⚠️ 刷新失败: ${r.error || '不可达'}`;
      await renderCockpitView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
    } catch (err) {
      msgEl.textContent = `刷新失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-ck-sync-fred')?.addEventListener('click', async () => {
    msgEl.textContent = '正在从 FRED 拉取 DFII10 / DTWEXBGS / VIXCLS 宏观序列...';
    try {
      const r = await RiskApi.syncAdapter('fred_macro_public');
      const keys = Object.keys(r.synced || {});
      msgEl.textContent = r.ok ? `✓ FRED 同步成功：${keys.join(', ')}` : `⚠️ FRED 同步失败: ${JSON.stringify(r.errors || {})}`;
    } catch (err) {
      msgEl.textContent = `FRED 同步失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-ck-radar')?.addEventListener('click', async () => {
    msgEl.textContent = '正在执行全池第1部门轻量雷达扫描...';
    try {
      const r = await RiskApi.runRadar({});
      msgEl.textContent = `✓ 轻量雷达完成（共扫描 ${r.count} 只标的）。`;
      await renderCockpitView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
    } catch (err) {
      msgEl.textContent = `雷达失败: ${err.message}`;
    }
  });
}
