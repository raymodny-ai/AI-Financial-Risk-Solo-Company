/** View 1: HITL Pending Review Inbox & Reusable One-Page Risk Card Renderer. */
import { RiskApi } from '../api.js';
import {
  assetLabel,
  decisionLabel,
  esc,
  horizonLabel,
  openProvenanceModal,
  ratingBadge,
} from '../utils.js';

export function renderRiskCardDetail(card, { readOnly = false, onSignedOff = null } = {}) {
  const p = card.card_payload || {};
  const catalog = p.evidence_catalog || {};
  const metrics = p.metrics || {};
  const redVetoes = p.red_vetoes || [];
  const yellowAlerts = p.yellow_alerts || [];
  const briefs = p.specialist_briefs || [];
  const debate = p.debate || {};
  const perspectives = p.perspectives || [];
  const claims = p.claims || [];

  const keyMetricIds = [
    'Q-GEN-VOL20', 'Q-GEN-VOL60', 'Q-GEN-VOL250', 'Q-GEN-MDD', 'Q-GEN-CURDD',
    'Q-GEN-VAR95', 'Q-GEN-ES95', 'Q-GEN-Z60', 'Q-GEN-ADV20', 'Q-GEN-SPREAD',
    'Q-GEN-SPY-BETA', 'Q-GEN-SPY-CORR60',
    'Q-STK-BETA-M', 'Q-STK-BETA-S', 'Q-STK-BETA-V', 'Q-STK-IDIO-VOL', 'Q-STK-EARN-DAYS', 'Q-STK-DEBT-ASSETS', 'Q-STK-INSIDER-SELL',
    'Q-ETF-PREM', 'Q-ETF-PREM-MED20', 'Q-ETF-TE', 'Q-ETF-TD', 'Q-ETF-CR10', 'Q-ETF-OVERLAP', 'Q-ETF-EARN-5D-WEIGHT',
    'Q-PM-PREM', 'Q-PM-VOL-RATIO-GLD', 'Q-PM-TIPS-CORR60', 'Q-PM-DXY-CORR60', 'Q-PM-HAVEN-BREAKDOWN', 'Q-PM-GSR', 'Q-PM-GSR-PCTILE', 'Q-PM-GLD-BETA', 'Q-PM-MACRO-DAYS', 'Q-PM-COT-PCTILE', 'Q-PM-ROLL-COST',
  ];
  const metricTiles = keyMetricIds
    .filter((id) => metrics[id])
    .map((id) => {
      const m = metrics[id];
      const valStr = m.value !== null && m.value !== undefined ? `${esc(m.value)} ${esc(m.unit)}` : '降级不可用';
      const statusHint = m.status !== 'OK' ? ` · ${esc(m.status)}` : '';
      return `
        <div class="metric-tile">
          <div class="m-label">${esc(m.label)} (${esc(id)}${statusHint})</div>
          <div class="m-val">${valStr}</div>
        </div>`;
    })
    .join('');

  const vetoHtml = redVetoes
    .map(
      (v) => `
      <div class="alert-box alert-red">
        <strong>⛔ 一票否决 (${esc(v.rule_id)})：</strong>${esc(v.message)}
        ${(v.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
      </div>`
    )
    .join('');

  const alertHtml = yellowAlerts
    .map(
      (a) => `
      <div class="alert-box alert-yellow">
        <strong>⚠️ 警戒项 (${esc(a.rule_id)})：</strong>${esc(a.message)}
        ${(a.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
      </div>`
    )
    .join('');

  const perspHtml = perspectives
    .map((ps) => {
      const rawP = String(ps.perspective || '').toLowerCase();
      const pLabel = rawP.includes('conserv') || rawP.includes('保守')
        ? '保守视角'
        : rawP.includes('neutr') || rawP.includes('中性')
          ? '中性视角'
          : '激进视角';
      return `
      <div class="metric-tile">
        <div class="m-label">${pLabel}</div>
        <div style="margin:6px 0;">${ratingBadge(ps.rating)}</div>
        <p class="muted">${esc(ps.rationale)}</p>
      </div>`;
    })
    .join('');

  const debateHtml = (debate.rounds || [])
    .map(
      (rd) => `
      <div class="two-col" style="margin-bottom:10px;">
        <div class="metric-tile">
          <div class="m-label">🟢 第 ${esc(rd.round_num)} 轮 · 看多辩护方</div>
          <p style="font-size:0.86rem;margin-top:6px;">${esc(rd.bull_argument)}</p>
        </div>
        <div class="metric-tile">
          <div class="m-label">🔴 第 ${esc(rd.round_num)} 轮 · 看空排雷方</div>
          <p style="font-size:0.86rem;margin-top:6px;">${esc(rd.bear_argument)}</p>
        </div>
      </div>`
    )
    .join('');

  const briefsHtml = briefs
    .map(
      (b) => `
      <div class="metric-tile">
        <div class="m-label">${esc(b.department_role)} · ${esc(b.focus_mode)}</div>
        <p style="font-size:0.85rem;margin:6px 0;">${esc(b.summary)}</p>
        <ul style="padding-left:16px;font-size:0.82rem;color:var(--color-text-secondary);">
          ${(b.key_risks || []).map((rk) => `<li>${esc(rk)}</li>`).join('')}
        </ul>
        <div style="margin-top:6px;">
          ${(b.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
        </div>
      </div>`
    )
    .join('');

  const claimsHtml = claims
    .map(
      (cl) => `
      <li style="margin-bottom:6px;font-size:0.86rem;">
        ${esc(cl.text)}
        ${(cl.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
      </li>`
    )
    .join('');

  const wrapper = document.createElement('div');
  wrapper.className = 'card';
  wrapper.innerHTML = `
    <div class="card-header">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <h2 style="font-size:1.35rem;">${esc(card.symbol)} · ${esc(p.name || card.symbol)}</h2>
          ${ratingBadge(card.ai_rating)}
          <span class="badge badge-tag">${esc(assetLabel(card.asset_class))}</span>
          <span class="badge badge-tag">${esc(horizonLabel(card.horizon_tag))}</span>
          ${card.llm_mode === 'LIVE' ? '<span class="badge badge-green">LIVE AI</span>' : card.llm_mode === 'PARTIAL_FALLBACK' ? '<span class="badge badge-yellow">部分规则降级</span>' : '<span class="badge badge-yellow">离线规则模式</span>'}
          ${card.provenance_passed ? '<span class="badge badge-green">✓ 溯源核验通过</span>' : '<span class="badge badge-red">⚠️ 溯源未通过</span>'}
          ${p.is_data_stale ? '<span class="badge badge-red">⚠️ 数据过期</span>' : ''}
        </div>
        <p class="muted" style="margin-top:4px;">
          体检卡 ID: <span class="mono">${esc(card.card_id)}</span> · 截止日: ${esc(card.as_of_date)} · 最新收盘: ${p.latest_close !== undefined && p.latest_close !== null ? '$' + esc(p.latest_close) : '--'}
        </p>
      </div>
    </div>

    ${vetoHtml}
    ${alertHtml}

    <div class="metric-tile" style="margin-bottom:16px;">
      <div class="m-label">第4部门综合风控结论</div>
      <p style="font-size:0.94rem;margin-top:6px;font-weight:500;">${esc(p.executive_summary)}</p>
      ${claimsHtml ? `<ul style="padding-left:18px;margin-top:8px;">${claimsHtml}</ul>` : ''}
    </div>

    <h4 style="margin-bottom:8px;">📊 第1部门 · 确定性量化核心快照</h4>
    ${
      metricTiles
        ? `<div class="metric-grid">${metricTiles}</div>`
        : '<div class="alert-box alert-yellow" style="margin-bottom:16px;">当前标的暂无有效日线量化指标（可能缺日线 CSV 或已触发数据完整性阻断），已由第1部门硬风控红线直接接管。</div>'
    }

    <h4 style="margin-bottom:8px;">🛡️ 第4部门 · 三视角独立评级</h4>
    <div class="metric-grid">${perspHtml}</div>

    <h4 style="margin-bottom:8px;">⚔️ 第3部门 · 多空对抗辩论与触发点</h4>
    ${debateHtml}
    <div class="metric-tile" style="margin-bottom:16px;">
      <div class="m-label">核心分歧与流动性/下行触发条件</div>
      <ul style="padding-left:18px;margin-top:6px;font-size:0.85rem;">
        ${(debate.core_divergences || []).map((d) => `<li>${esc(d)}</li>`).join('')}
        ${(debate.downside_liquidity_triggers || []).map((t) => `<li style="color:hsl(352,82%,72%);">${esc(t)}</li>`).join('')}
      </ul>
    </div>

    <details style="margin-bottom:16px;">
      <summary style="cursor:pointer;font-weight:600;margin-bottom:8px;">🔍 第2部门 · 4路专项情报简报（点击展开）</summary>
      <div class="two-col">${briefsHtml}</div>
    </details>

    ${
      readOnly
        ? `
        <div class="metric-tile">
          <div class="m-label">创始人终审封存记录（只读）</div>
          <p style="margin-top:6px;"><strong>裁决：</strong>${decisionLabel(card.human_decision)} · <strong>批注：</strong>${esc(card.human_notes || '无')}</p>
          ${card.sha256_hash ? `<p class="muted mono" style="margin-top:4px;font-size:0.74rem;">SHA-256: ${esc(card.sha256_hash)}</p>` : ''}
        </div>`
        : `
        <div class="metric-tile" style="border-color:var(--color-primary);">
          <div class="m-label">总控决策部 · 创始人终审签发（HITL）</div>
          <textarea id="hitl-notes" class="textarea" style="margin:8px 0 10px;" placeholder="记录你的市场直觉、放行前提或否决原因..."></textarea>
          <div class="actions">
            <button class="btn btn-approve" data-decision="APPROVE">✅ 放行关注</button>
            <button class="btn btn-watch" data-decision="WATCH">👀 谨慎观察</button>
            <button class="btn btn-reject" data-decision="REJECT">⛔ 一票否决</button>
          </div>
          <p id="hitl-msg" class="muted" style="margin-top:8px;"></p>
        </div>`
    }
  `;

  wrapper.querySelectorAll('.prov-chip').forEach((chip) => {
    chip.addEventListener('click', () => openProvenanceModal(chip.dataset.ref, catalog));
  });

  if (!readOnly) {
    wrapper.querySelectorAll('[data-decision]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const decision = btn.dataset.decision;
        const notes = wrapper.querySelector('#hitl-notes')?.value || '';
        const msgEl = wrapper.querySelector('#hitl-msg');
        wrapper.querySelectorAll('[data-decision]').forEach((b) => (b.disabled = true));
        if (msgEl) msgEl.textContent = '正在封存 SHA-256 决策留痕...';
        try {
          await RiskApi.submitDecision(card.card_id, decision, notes);
          if (onSignedOff) await onSignedOff();
        } catch (err) {
          if (msgEl) msgEl.textContent = `签发失败: ${err.message}`;
          wrapper.querySelectorAll('[data-decision]').forEach((b) => (b.disabled = false));
        }
      });
    });
  }

  return wrapper;
}

export async function renderInboxView(container, { selectedCardId = null, onBadgeUpdate = null } = {}) {
  const data = await RiskApi.getPendingCards();
  const cards = data.cards || [];
  if (onBadgeUpdate) onBadgeUpdate(cards.length);

  if (cards.length === 0) {
    container.innerHTML = `
      <div class="card">
        <h3>🎯 暂无待终审《入场风险体检卡》</h3>
        <p class="muted" style="margin-top:8px;">你可以前往「📡 观察池与雷达」查看异动标的，或在「🧪 点名深检」输入任意美股/ETF 代码发起 5 部门深度排雷。</p>
      </div>`;
    return;
  }

  let activeCard = cards.find((c) => c.card_id === selectedCardId) || cards[0];
  container.innerHTML = `
    <div class="split-layout">
      <div id="inbox-queue"></div>
      <div id="inbox-detail"></div>
    </div>`;

  const queueEl = container.querySelector('#inbox-queue');
  const detailEl = container.querySelector('#inbox-detail');

  function draw() {
    queueEl.innerHTML = cards
      .map(
        (c) => `
        <button class="queue-item ${c.card_id === activeCard.card_id ? 'active' : ''}" data-cid="${esc(c.card_id)}">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>${esc(c.symbol)}</strong>
            ${ratingBadge(c.ai_rating)}
          </div>
          <div class="muted" style="margin-top:4px;">${esc(horizonLabel(c.horizon_tag))} · ${esc(c.as_of_date)}</div>
        </button>`
      )
      .join('');

    queueEl.querySelectorAll('.queue-item').forEach((btn) => {
      btn.addEventListener('click', () => {
        activeCard = cards.find((x) => x.card_id === btn.dataset.cid) || cards[0];
        draw();
      });
    });

    detailEl.innerHTML = '';
    detailEl.appendChild(
      renderRiskCardDetail(activeCard, {
        readOnly: false,
        onSignedOff: () => renderInboxView(container, { onBadgeUpdate }),
      })
    );
  }

  draw();
}
